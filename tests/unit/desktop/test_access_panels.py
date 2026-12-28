"""Unit tests for M2 StaffLoginPanel and PatientPanel lifecycle and safety."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientSession

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import ChangeHint, CommandReceipt
from clinic_management.desktop.clients.patients import PatientApiClient
from clinic_management.desktop.contracts import Selection as StubSelection
from clinic_management.desktop.panels.auth import StaffLoginPanel, mount_login, safe_auth_message
from clinic_management.desktop.panels.patients import PatientPanel, mount
from clinic_management.desktop.presenters.auth import AuthPresenter
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    DependencyUnavailableError,
    PermissionDeniedError,
)
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    CLINIC_B_ID,
    FIXED_NOW,
    SECRETARY_ACCOUNT_ID,
    SECRETARY_MEMBERSHIP_ID,
    SECRETARY_STAFF_ID,
)
from tests.unit.desktop.access_panel_support import (
    PUBLIC_TEST_SETTINGS,
    FakeListbox,
    FakeWidget,
    StubHost,
    StubLoginPort,
    active_epoch,
    headless_tk_patch,
    make_auth_presenter,
    make_patient_summary,
    make_stub_session,
    me_payload,
    mock_auth_and_visit,
)


def test_auth_sign_in_failures_and_wrong_clinic() -> None:
    """Verify successful sign-in, invalid credentials, refused/inactive/wrong clinic."""
    with headless_tk_patch() as parent:
        port = StubLoginPort()
        auth_client, visit_client = mock_auth_and_visit()
        http = MagicMock(spec=ClientSession)

        def builder(_h: ClientSession, _p: Mapping[str, str], cid: UUID) -> AuthPresenter:
            """Return presenter bound to mocked transports."""
            return make_auth_presenter(
                clinic_id=cid, auth_client=auth_client, visit_client=visit_client
            )

        panel = StaffLoginPanel(parent, port, http, PUBLIC_TEST_SETTINGS, auth_builder=builder)
        panel.email_var.set("staff@clinic.invalid")
        panel.password_var.set("pw-secret")
        panel.submit()
        assert panel.password_var.get() == ""
        port.queue.run_all()
        assert active_epoch(port) == 1
        assert port.active is not None
        assert port.active.principal.roles == frozenset({Role.SECRETARY})

        for err in (
            AuthenticationError(code="UNAUTHENTICATED", message_key="auth.credentials.invalid"),
            PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied"),
            AuthenticationError(code="UNAUTHENTICATED", message_key="auth.membership.invalid"),
            AuthenticationError(code="UNAUTHENTICATED", message_key="auth.session.expired"),
        ):
            auth_client.sign_in.side_effect = err
            panel.password_var.set("pw-secret")
            panel.submit()
            port.queue.run_all()
            assert active_epoch(port) is None
            assert "pw-secret" not in panel.status_var.get()

        auth_client.sign_in.side_effect = None
        visit_client.request = AsyncMock(return_value=me_payload(clinic_id=CLINIC_B_ID))
        panel.clinic_var.set(str(CLINIC_A_ID))
        panel.password_var.set("pw-secret")
        panel.submit()
        port.queue.run_all()
        assert active_epoch(port) is None
        assert "denied" in panel.status_var.get().lower()


def test_auth_refresh_and_duplicate_clicks() -> None:
    """Cover token refresh, failed refresh, worker failure, and duplicate click lock."""
    with headless_tk_patch() as parent:
        port = StubLoginPort()
        auth_client, visit_client = mock_auth_and_visit()
        http = MagicMock(spec=ClientSession)

        def builder(_h: ClientSession, _p: Mapping[str, str], cid: UUID) -> AuthPresenter:
            """Return presenter bound to mocked transports."""
            return make_auth_presenter(
                clinic_id=cid, auth_client=auth_client, visit_client=visit_client
            )

        panel = StaffLoginPanel(parent, port, http, PUBLIC_TEST_SETTINGS, auth_builder=builder)
        panel.recover_session()
        assert "expired" in panel.status_var.get().lower()

        panel.email_var.set("")
        panel.password_var.set("pw-1")
        panel.submit()
        assert panel.password_var.get() == ""
        assert len(port.queue.work) == 0

        panel.email_var.set("staff@clinic.invalid")
        panel.password_var.set("pw-1")
        panel.submit()
        assert panel.password_var.get() == ""
        panel.submit()
        assert len(port.queue.work) == 1

        port.queue.run_all()
        assert active_epoch(port) == 1

        panel.recover_session()
        port.queue.run_all()
        assert active_epoch(port) == 2

        auth_client.refresh.side_effect = AuthenticationError(
            code="UNAUTHENTICATED", message_key="auth.session.expired"
        )
        panel.recover_session()
        port.queue.run_all()
        assert active_epoch(port) is None
        assert "expired" in panel.status_var.get().lower()

        auth_client.refresh.side_effect = None
        panel.password_var.set("pw-1")
        panel.submit()
        port.queue.run_all()
        assert active_epoch(port) == 3

        auth_client.refresh.side_effect = RuntimeError("worker-boom")
        panel.recover_session()
        port.queue.run_all()
        assert active_epoch(port) is None


def test_auth_logout_race_remote_failure_and_delayed_callback() -> None:
    """Cover logout during in-flight sign-in, remote sign-out failure, and delayed callback."""
    with headless_tk_patch() as parent:
        port = StubLoginPort()
        auth_client, visit_client = mock_auth_and_visit()
        http = MagicMock(spec=ClientSession)

        def builder(_h: ClientSession, _p: Mapping[str, str], cid: UUID) -> AuthPresenter:
            """Return presenter bound to mocked transports."""
            return make_auth_presenter(
                clinic_id=cid, auth_client=auth_client, visit_client=visit_client
            )

        panel = StaffLoginPanel(parent, port, http, PUBLIC_TEST_SETTINGS, auth_builder=builder)
        panel.email_var.set("staff@clinic.invalid")
        panel.password_var.set("pw-1")
        panel.submit()
        assert len(port.queue.work) == 1
        panel.sign_out()
        port.queue.run_all()
        assert active_epoch(port) is None
        assert panel.password_var.get() == ""

        auth_client.sign_out.side_effect = DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE", message_key="auth.provider.unavailable"
        )
        panel.password_var.set("pw-1")
        panel.submit()
        port.queue.run_all()
        assert active_epoch(port) == 1
        panel.sign_out()
        assert active_epoch(port) is None
        port.queue.run_all()
        assert active_epoch(port) is None
        assert "pw-1" not in panel.status_var.get()

        auth_client.sign_in.side_effect = RuntimeError("unexpected")
        panel.password_var.set("pw-1")
        panel.submit()
        port.queue.run_all()
        assert active_epoch(port) is None
        panel.close()
        panel.close()


def test_auth_mount_login_rejects_missing_panel_activation_before_verification() -> None:
    """Verify mount_login factory, invalid config/clinic UUID, and unverified login rejection."""
    assert "clinic ID" in safe_auth_message(None)
    with headless_tk_patch() as parent:
        port = StubLoginPort()
        http = MagicMock(spec=ClientSession)
        bad_public = {
            **PUBLIC_TEST_SETTINGS,
            "CLINIC_ID": "not-uuid",
            "API_BASE_URL": "http://insecure.test",
        }
        login = mount_login(parent, port, http, bad_public)
        assert isinstance(login, StaffLoginPanel)
        assert login.clinic_var.get() == ""
        login.clinic_var.set(str(CLINIC_A_ID))
        login.email_var.set("staff@clinic.invalid")
        login.password_var.set("pw-secret")
        login.submit()
        assert len(port.queue.work) == 0
        assert "configuration" in login.status_var.get().lower()

        login.clinic_var.set("not-a-uuid")
        login.password_var.set("pw-secret")
        login.submit()
        assert active_epoch(port) is None
        assert login.password_var.get() == ""
        with pytest.raises(ValueError):
            port.activate(
                Principal(
                    account_id=SECRETARY_ACCOUNT_ID,
                    clinic_id=CLINIC_B_ID,
                    membership_id=SECRETARY_MEMBERSHIP_ID,
                    staff_id=SECRETARY_STAFF_ID,
                    patient_id=None,
                    roles=frozenset({Role.SECRETARY}),
                    auth_version=1,
                ),
                make_stub_session(clinic_id=CLINIC_A_ID).client,
            )
        login.close()


def test_patient_search_pagination_cursor_reset_and_stale_query() -> None:
    """Verify empty search, pagination, cursor reset on query change, and delayed results."""
    with headless_tk_patch() as parent:
        host = StubHost()
        client = MagicMock(spec=PatientApiClient)
        p1 = make_patient_summary(number="PAT-001", name="Amine Ali")
        p2 = make_patient_summary(number="PAT-002", name="Sara Bensaid", phone=None)

        client.search = AsyncMock(return_value=Page(items=(), next_cursor=None))
        panel = PatientPanel(parent, host, client=client)
        panel.search("Nobody")
        host.queue.run_all()
        results_box = cast("FakeListbox", panel.widgets.results_list)
        assert results_box.items == []
        assert "No patients" in panel.widgets.status_var.get()

        client.search = AsyncMock(
            side_effect=[
                Page(items=(p1,), next_cursor="cur-2"),
                Page(items=(p2,), next_cursor=None),
                Page(items=(p2,), next_cursor=None),
            ]
        )
        panel.search("Ali")
        host.queue.run_all()
        assert results_box.items == ["PAT-001 · Amine Ali · +213555010101"]
        assert cast("FakeWidget", panel.widgets.next_button).kwargs["state"] == "normal"

        panel.search(next_page=True)
        host.queue.run_all()
        assert client.search.call_args_list[1].kwargs["page"] == PageRequest(
            limit=25, cursor="cur-2"
        )
        assert results_box.items == ["PAT-002 · Sara Bensaid"]

        panel.widgets.query_var.set("Sara")
        panel.search(next_page=True)
        host.queue.run_all()
        assert client.search.call_args_list[2].kwargs["page"] == PageRequest(limit=25, cursor=None)

        async def _query_lookup(query: str, *, page: PageRequest) -> Page[object]:
            """Return distinct results per query regardless of completion order."""
            assert page.limit == 25
            return Page(items=(p1 if query == "FirstQuery" else p2,), next_cursor=None)

        client.search = AsyncMock(side_effect=_query_lookup)
        panel.search("FirstQuery")
        panel.search("SecondQuery")
        assert len(host.queue.work) == 2
        host.queue.complete(1)
        host.queue.drain()
        assert results_box.items == ["PAT-002 · Sara Bensaid"]
        host.queue.complete(0)
        host.queue.drain()
        assert results_box.items == ["PAT-002 · Sara Bensaid"]


def test_patient_validation_duplicates_and_cancel() -> None:
    """Cover input validation, duplicate warnings, selecting existing, and cancel preservation."""
    with headless_tk_patch() as parent:
        host = StubHost()
        existing = make_patient_summary(number="PAT-010", name="Yasmine Haddad")
        client = MagicMock(spec=PatientApiClient)
        client.search = AsyncMock(return_value=Page(items=(existing,), next_cursor=None))
        mounted = mount(parent, host)
        assert isinstance(mounted, PatientPanel)
        panel = PatientPanel(parent, host, client=client)

        for bad_phone, bad_email, bad_birth in (
            ("invalid", "a@b.com", "1995-01-01"),
            ("+213555010101", "not-an-email", "1995-01-01"),
            ("+213555010101", "a@b.com", "bad-date"),
            ("+213555010101", "a@b.com", "2099-01-01"),
        ):
            panel.widgets.given_var.set("Yasmine")
            panel.widgets.family_var.set("Haddad")
            panel.widgets.phone_var.set(bad_phone)
            panel.widgets.email_var.set(bad_email)
            panel.widgets.birth_var.set(bad_birth)
            panel.register()
            assert len(host.queue.work) == 0
            assert panel.widgets.given_var.get() == "Yasmine"

        panel.widgets.phone_var.set("+213555010101")
        panel.widgets.email_var.set("yasmine@synthetic.test")
        panel.widgets.birth_var.set("1995-01-01")
        panel.register()
        panel.register()
        assert len(host.queue.work) == 1
        host.queue.run_all()
        dup_box = cast("FakeListbox", panel.widgets.duplicate_list)
        assert len(dup_box.items) == 1

        panel.cancel_duplicate_warning()
        assert panel.widgets.given_var.get() == "Yasmine"
        assert panel.widgets.birth_var.get() == "1995-01-01"

        panel.register()
        host.queue.run_all()
        dup_box.selection_set(0)
        panel.select_duplicate_candidate()
        assert host.current() == StubSelection(patient_id=existing.patient_id)


def test_patient_confirm_new_and_idempotent_retry() -> None:
    """Verify confirming new registration and reusing idempotency key after unknown outcome."""
    with headless_tk_patch() as parent:
        host = StubHost()
        existing = make_patient_summary(number="PAT-010", name="Yasmine Haddad")
        new_id = uuid4()
        client = MagicMock(spec=PatientApiClient)
        client.search = AsyncMock(return_value=Page(items=(existing,), next_cursor=None))
        client.register = AsyncMock(
            return_value=CommandReceipt(
                key=uuid4(),
                operation="PatientWorkflow.register",
                resource_id=new_id,
                resource_version=0,
                committed_at=FIXED_NOW,
            )
        )
        panel = PatientPanel(parent, host, client=client)
        host.select(StubSelection(patient_id=existing.patient_id, appointment_id=uuid4()))
        panel.widgets.given_var.set("Yasmine")
        panel.widgets.family_var.set("Haddad")
        panel.widgets.phone_var.set("+213555010101")
        panel.widgets.email_var.set("yasmine@synthetic.test")
        panel.widgets.birth_var.set("1995-01-01")
        panel.register()
        host.queue.run_all()

        client.register.side_effect = DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE", message_key="api.disconnected"
        )
        panel.confirm_duplicate_register()
        host.queue.run_all()
        first_key = client.register.call_args_list[0].kwargs["key"]
        assert panel.widgets.given_var.get() == "Yasmine"

        client.register.side_effect = None
        panel.confirm_duplicate_register()
        host.queue.run_all()
        second_key = client.register.call_args_list[1].kwargs["key"]
        assert second_key == first_key
        assert panel.widgets.given_var.get() == ""
        assert host.current() == StubSelection(patient_id=new_id)


def test_patient_access_denial_epoch_close_refresh_and_thread_safety() -> None:
    """Verify denial clears results, old epoch/closed callbacks ignored, and Tk thread safety."""
    with headless_tk_patch() as parent:
        host = StubHost()
        client = MagicMock(spec=PatientApiClient)
        p1 = make_patient_summary(number="PAT-020", name="Karim Ziani")
        client.search = AsyncMock(return_value=Page(items=(p1,), next_cursor=None))
        panel = PatientPanel(parent, host, client=client)

        main_thread_id = threading.get_ident()
        seen_threads: list[int] = []
        orig_render = panel.render

        def guarded_render() -> None:
            """Record rendering thread ID."""
            seen_threads.append(threading.get_ident())
            orig_render()

        panel.render = guarded_render  # type: ignore[method-assign]
        panel.search("Karim")
        host.queue.run_all()
        assert seen_threads and all(tid == main_thread_id for tid in seen_threads)
        results_box = cast("FakeListbox", panel.widgets.results_list)
        assert len(results_box.items) == 1

        results_box.selection_set(0)
        panel.select_patient_from_results()
        assert host.current() == StubSelection(patient_id=p1.patient_id)
        panel.show(StubSelection(patient_id=p1.patient_id))
        assert client.register.await_count == 0 if hasattr(client.register, "await_count") else True

        client.search = AsyncMock(
            side_effect=PermissionDeniedError(
                code="ACCESS_DENIED", message_key="patient.read.denied"
            )
        )
        panel.search("Karim")
        host.queue.run_all()
        assert results_box.items == []
        panel.select_patient_from_results()
        panel.select_duplicate_candidate()

        client.search = AsyncMock(return_value=Page(items=(p1,), next_cursor=None))
        panel.refresh(
            ChangeHint(
                event_id=uuid4(),
                event_type="invoice.paid",
                entity_id=uuid4(),
                entity_version=1,
            )
        )
        assert len(host.queue.work) == 0
        panel.refresh(
            ChangeHint(
                event_id=uuid4(),
                event_type="patient.registered",
                entity_id=p1.patient_id,
                entity_version=0,
            )
        )
        assert len(host.queue.work) == 1
        host.session = replace(host.session, epoch=2)
        host.queue.run_all()
        assert results_box.items == []

        host.session = make_stub_session(epoch=2)
        panel.search("Karim")
        assert len(host.queue.work) == 1
        panel.close()
        panel.close()
        host.queue.run_all()
        assert host.queue.cancelled_count >= 1
        assert results_box.items == []
