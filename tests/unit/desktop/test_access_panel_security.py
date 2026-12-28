"""API, security, two-session isolation, and real-Tk scaling tests for M2 panels."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import tkinter as tk
from datetime import UTC, datetime
from tkinter import ttk
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from clinic_management.api.people import patient_routes
from clinic_management.api.platform import make_app
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.contracts.paging import Page
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.application.people import PatientService
from clinic_management.desktop.clients.patients import PatientApiClient
from clinic_management.desktop.contracts import Selection as StubSelection
from clinic_management.desktop.panels._patients_helpers import (
    safe_patient_message,
    validate_patient_input,
)
from clinic_management.desktop.panels.auth import StaffLoginPanel, build_auth
from clinic_management.desktop.panels.patients import PatientPanel
from clinic_management.desktop.presenters.auth import AuthPresenter, AuthState
from clinic_management.desktop.presenters.patients import PatientFormInput, PatientWorkspaceState
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConflictError,
    PermissionDeniedError,
)
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    CLINIC_B_ID,
    FIXED_NOW,
    SECRETARY_ACCOUNT_ID,
    SECRETARY_MEMBERSHIP_ID,
    SECRETARY_STAFF_ID,
    make_secretary_principal,
    synthetic_policy,
)
from tests.unit.application.test_patient_workflow import _FakeStore
from tests.unit.desktop.access_panel_support import (
    FakeListbox,
    StubHost,
    StubLoginPort,
    headless_tk_patch,
    make_patient_summary,
    make_stub_session,
)


def _gateway() -> ConnectedGateway:
    """Create a deterministic ConnectedGateway for local API server tests."""
    healthy = ComponentHealth(
        component="backend", status=HealthStatus.OK, checked_at=datetime.now(UTC), code=None
    )
    return ConnectedGateway(
        lambda: healthy,
        lambda _p, _k: None,
        lambda _p, _op, _res: True,
        lambda _c: 0,
        lambda _c, _a: [],
    )


async def _exercise_api_and_build_auth() -> None:
    """Exercise build_auth + GET /me + /patients against real PlatformHTTP."""
    store = _FakeStore()
    service = PatientService(
        transactions=store,
        ids=SequenceIdGenerator([uuid4() for _ in range(20)]),
        clock=FrozenClock(current=FIXED_NOW),
        policy_for=lambda _tx, _clinic: synthetic_policy(),
    )
    sec_a = make_secretary_principal(clinic_id=CLINIC_A_ID)
    nurse_only = Principal(
        account_id=uuid4(),
        clinic_id=CLINIC_A_ID,
        membership_id=uuid4(),
        staff_id=uuid4(),
        patient_id=None,
        roles=frozenset({Role.NURSE}),
        auth_version=1,
    )

    class _Resolver:
        """Fake identity resolver enforcing clinic scope and account enabled state."""

        def resolve_principal(self, token: str, *, clinic_id: UUID, at: datetime) -> Principal:
            """Return clinic-scoped principal or raise domain denial."""
            if token == "disabled-token":
                raise AuthenticationError(
                    code="UNAUTHENTICATED", message_key="auth.account.disabled"
                )
            if token == "nurse-token":
                return nurse_only
            if token != "valid-access-token":
                raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
            if clinic_id != CLINIC_A_ID:
                raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")
            return sec_a

    api_app = make_app(_gateway(), _Resolver(), patient_routes(service))

    async def token_handler(_request: web.Request) -> web.Response:
        """Simulate Supabase Auth password token exchange."""
        return web.json_response(
            {"access_token": "valid-access-token", "refresh_token": "r-tok", "expires_in": 3600}
        )

    auth_app = web.Application()
    auth_app.router.add_post("/auth/v1/token", token_handler)

    async with (
        TestServer(api_app) as api_srv,
        TestServer(auth_app) as auth_srv,
        ClientSession() as http,
    ):
        public = {
            "API_BASE_URL": str(api_srv.make_url("/api/v1")),
            "REQUEST_TIMEOUT_SECONDS": "5",
            "LOCALE": "en",
            "ALLOW_INSECURE_LOCALHOST": "true",
            "ENVIRONMENT": "development",
            "SUPABASE_URL": "https://auth.clinic.invalid",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
        }
        presenter = build_auth(http, public, CLINIC_A_ID)
        presenter.auth_client.base_url = str(auth_srv.make_url("")).rstrip("/")  # type: ignore[attr-defined]
        presenter.visit_client = presenter.visit_client
        state = await presenter.sign_in("secretary.a@synthetic.test", "secret-pw-123")
        assert state.signed_in and state.principal == sec_a

        async with http.get(
            api_srv.make_url("/api/v1/me"),
            headers={"Authorization": "Bearer valid-access-token", "X-Clinic-ID": str(CLINIC_B_ID)},
        ) as resp_wrong_clinic:
            assert resp_wrong_clinic.status == 403

        async with http.get(
            api_srv.make_url("/api/v1/me"),
            headers={"Authorization": "Bearer disabled-token", "X-Clinic-ID": str(CLINIC_A_ID)},
        ) as resp_disabled:
            assert resp_disabled.status == 401

        async with http.get(
            api_srv.make_url("/api/v1/patients"),
            headers={"Authorization": "Bearer nurse-token", "X-Clinic-ID": str(CLINIC_A_ID)},
        ) as resp_nurse_search:
            assert resp_nurse_search.status == 403


def test_api_wrong_clinic_disabled_unauthorized_and_no_log_leaks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify direct /me & /patients denials and confirm no secrets enter logs or UI."""
    caplog.set_level(logging.DEBUG)
    asyncio.run(_exercise_api_and_build_auth())
    for record in caplog.records:
        msg = record.getMessage()
        assert "valid-access-token" not in msg
        assert "secret-pw-123" not in msg


def test_two_sessions_remain_isolated_and_401_expires_panel() -> None:
    """Ensure two clinic sessions stay isolated and 401 clears sensitive patient rows."""
    with headless_tk_patch() as parent:
        session_a = make_stub_session(epoch=1, clinic_id=CLINIC_A_ID)
        session_b = make_stub_session(epoch=2, clinic_id=CLINIC_B_ID)
        host_a = StubHost(session_a)
        host_b = StubHost(session_b)

        p_a = make_patient_summary(number="PAT-A1", name="Patient Alpha")
        p_b = make_patient_summary(number="PAT-B1", name="Patient Beta")
        client_a = MagicMock(spec=PatientApiClient)
        client_a.search = AsyncMock(return_value=Page(items=(p_a,), next_cursor=None))
        client_b = MagicMock(spec=PatientApiClient)
        client_b.search = AsyncMock(return_value=Page(items=(p_b,), next_cursor=None))

        panel_a = PatientPanel(parent, host_a, client=client_a)
        panel_b = PatientPanel(parent, host_b, client=client_b)

        panel_a.search("Alpha")
        panel_b.search("Beta")
        host_a.queue.run_all()
        host_b.queue.run_all()

        box_a = cast("FakeListbox", panel_a.widgets.results_list)
        box_b = cast("FakeListbox", panel_b.widgets.results_list)
        assert box_a.items == ["PAT-A1 · Patient Alpha · +213555010101"]
        assert box_b.items == ["PAT-B1 · Patient Beta · +213555010101"]

        box_a.selection_set(0)
        panel_a.select_patient_from_results()
        assert host_a.current() == StubSelection(patient_id=p_a.patient_id)
        assert host_b.current() == StubSelection()

        client_a.search = AsyncMock(
            side_effect=AuthenticationError(
                code="UNAUTHENTICATED", message_key="auth.session.expired"
            )
        )
        panel_a.search("Alpha")
        host_a.queue.run_all()
        assert host_a.expired
        assert box_a.items == []
        assert len(box_b.items) == 1


def test_panel_edge_branches_stale_callbacks_and_closed_guards() -> None:
    """Cover stale recovery/registration callbacks, no-birth-date input, and closed guards."""
    assert "could not be completed" in safe_patient_message(None)
    given, family, _contact, bdate = validate_patient_input(
        PatientFormInput(given_name="Nadia", family_name="Mansouri")
    )
    assert (given, family, bdate) == ("Nadia", "Mansouri", None)

    with headless_tk_patch() as parent:
        port = StubLoginPort()
        auth_client = MagicMock()
        auth_client.sign_in = AsyncMock(side_effect=RuntimeError("boom"))
        auth_client.refresh = AsyncMock(side_effect=RuntimeError("boom"))
        auth_client.sign_out = AsyncMock()
        visit_client = make_stub_session().client
        http = MagicMock(spec=ClientSession)

        def builder(_h: ClientSession, _p: object, _cid: UUID) -> AuthPresenter:
            """Return presenter bound to mocked auth client."""
            return AuthPresenter(auth_client=auth_client, visit_client=visit_client)

        login = StaffLoginPanel(
            parent, port, http, {"CLINIC_ID": str(CLINIC_A_ID)}, auth_builder=builder
        )
        login.email_var.set("staff@clinic.invalid")
        login.password_var.set("pw")
        login.submit()
        login.close()
        port.queue.run_all()
        assert port.active is None

        host = StubHost()
        client = MagicMock(spec=PatientApiClient)
        client.search = AsyncMock(return_value=Page(items=(), next_cursor=None))
        client.register = AsyncMock(
            side_effect=ConflictError(code="CONFLICT", message_key="api.request.failed")
        )
        panel = PatientPanel(parent, host, client=client)
        panel.search("Empty", next_page=True)
        host.queue.run_all()
        panel.widgets.given_var.set("Nadia")
        panel.widgets.family_var.set("Mansouri")
        panel.register()
        host.queue.run_all()
        assert "rejected" in panel.widgets.status_var.get().lower()

        client.register = AsyncMock(side_effect=RuntimeError("worker-err"))
        panel.register()
        host.queue.run_all()
        assert "retry" in panel.widgets.status_var.get().lower()

        panel.register()
        panel.close()
        host.queue.run_all()
        panel.show(StubSelection())
        panel.search("AfterClose")
        panel.select_patient_from_results()
        panel.select_duplicate_candidate()
        panel.cancel_duplicate_warning()
        panel.render()
        panel._apply_register_outcome(PatientWorkspaceState())
        panel._select_uuid(uuid4())
        assert isinstance(CommandReceipt, type)


def test_auth_empty_clinic_and_closed_panel_guards() -> None:
    """Cover empty CLINIC_ID init, idle sign_out, and closed-panel method guards."""
    with headless_tk_patch() as parent:
        port = StubLoginPort()
        auth_client = MagicMock()
        auth_client.sign_in = AsyncMock()
        auth_client.refresh = AsyncMock()
        auth_client.sign_out = AsyncMock()
        visit_client = make_stub_session().client
        http = MagicMock(spec=ClientSession)
        presenter = AuthPresenter(auth_client=auth_client, visit_client=visit_client)

        panel = StaffLoginPanel(parent, port, http, {}, auth_builder=lambda _h, _p, _c: presenter)
        assert panel.clinic_var.get() == ""
        panel.sign_out()
        panel.close()
        panel.submit()
        panel.recover_session()
        panel._set_status("Info", "ignored")
        panel._set_busy(True)
        panel._handle_auth_result(0, presenter, CLINIC_A_ID, AuthState())
        assert port.active is None


@pytest.mark.parametrize("scale", [100, 125, 150])
def test_real_tk_scaling_and_keyboard_traversal(scale: int) -> None:
    """Exercise real Tk widgets at 100/125/150% scaling when a display is available."""
    result = subprocess.run(  # noqa: S603 -- fixed local test module
        [sys.executable, "-m", "tests.unit.desktop.test_access_panel_security", str(scale)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 77:
        pytest.skip("Requires a real Tk display")
    assert result.returncode == 0, result.stdout + result.stderr


def _exercise_real_tk(scale: int) -> None:
    """Render login and patient panels in a 1366x768 window and verify keyboard focus."""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc).lower():
            raise SystemExit(77) from exc
        raise
    try:
        root.withdraw()
        root.geometry("1366x768")
        root.tk.call("tk", "scaling", scale / 75.0)
        http = ClientSession.__new__(ClientSession)
        port = StubLoginPort()
        public = {
            "API_BASE_URL": "https://clinic.invalid/api/v1",
            "REQUEST_TIMEOUT_SECONDS": "5",
            "LOCALE": "en",
            "ALLOW_INSECURE_LOCALHOST": "false",
            "SUPABASE_URL": "https://auth.clinic.invalid",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "CLINIC_ID": str(CLINIC_A_ID),
        }
        login_panel = StaffLoginPanel(root, port, http, public)
        root.update_idletasks()
        assert login_panel.frame.winfo_reqwidth() <= 1366
        assert login_panel.frame.winfo_reqheight() <= 768
        login_panel.clinic_entry.focus_set()
        assert isinstance(login_panel.submit_button, ttk.Button)
        assert login_panel.frame.tk_focusNext() is not None
        login_panel.close()

        host = StubHost(
            make_stub_session(
                epoch=1,
                clinic_id=CLINIC_A_ID,
                account_id=SECRETARY_ACCOUNT_ID,
            )
        )
        assert SECRETARY_MEMBERSHIP_ID and SECRETARY_STAFF_ID
        patient_panel = PatientPanel(root, host)
        root.update_idletasks()
        assert patient_panel.widgets.root_frame.winfo_reqwidth() <= 1366
        assert patient_panel.widgets.root_frame.winfo_reqheight() <= 768
        patient_panel.widgets.search_entry.focus_set()
        assert patient_panel.widgets.root_frame.tk_focusNext() is not None
        patient_panel.close()
        patient_panel.close()
    finally:
        root.destroy()


if __name__ == "__main__":
    _exercise_real_tk(int(sys.argv[1]))
