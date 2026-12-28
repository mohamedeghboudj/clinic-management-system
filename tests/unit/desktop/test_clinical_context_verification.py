"""Regression tests for patient/appointment/consultation verification and shared factory."""

from __future__ import annotations

import asyncio
import tkinter as tk
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from importlib.util import find_spec
from typing import TYPE_CHECKING, Protocol, cast
from uuid import UUID

import pytest

from clinic_management.desktop.panels._clinical_helpers import SelectionLike
from clinic_management.desktop.panels._clinical_verification import require_verified_visit
from clinic_management.desktop.panels.clinical import ClinicalPanel, mount
from clinic_management.domain.shared.errors import DependencyUnavailableError
from tests.independent.m4.s3_harness import (
    APPOINTMENT,
    PATIENT,
    SAME_PATIENT_APPOINTMENT,
    SECOND_PATIENT,
    Api,
    DelayedResponse,
    Jobs,
    Selection,
    mounted,
)
from tests.independent.m4.test_s3_by_m5 import (
    ORIGINAL,
    _assert_empty,
    _edit_note,
    _note,
    _show,
    _start,
)
from tests.independent.m4.test_s3_by_m5 import (
    api as api,
)
from tests.independent.m4.test_s3_by_m5 import (
    tk_root as tk_root,
)

if TYPE_CHECKING:
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        PanelFactory,
    )


def _assert_rejected_controls(panel: ClinicalPanel) -> None:
    """Assert editor, history, prescription builder, billing and action buttons are locked."""
    _assert_empty(panel.state)
    assert panel.state.patient_id is None
    assert panel.state.appointment_id is None
    assert panel.state.services == ()
    assert panel.state.selected_service_ids == ()
    assert _note(panel) == ""
    assert ORIGINAL not in repr(panel.state)
    assert panel.view_frame.note_text.cget("state") == "disabled"
    assert panel.widgets.history_list.size() == 0
    assert panel.widgets.services_list.size() == 0
    assert panel.view_frame.corrections_text.get("1.0", "end-1c") == "No entry selected."
    for btn in (
        panel.widgets.start_btn,
        panel.view_frame.save_btn,
        panel.view_frame.finalize_btn,
        panel.view_frame.issue_rx_btn,
        panel.view_frame.amend_btn,
        panel.widgets.add_rx_btn,
        panel.widgets.remove_rx_btn,
        panel.widgets.up_rx_btn,
        panel.widgets.down_rx_btn,
        panel.widgets.confirm_services_btn,
    ):
        assert btn.instate(("disabled",))
    for entry in panel.widgets.rx_entries.values():
        assert entry.instate(("disabled",))


def test_wrong_patient_with_valid_appointment_and_consultation_rejected(
    api: Api, tk_root: tk.Tk
) -> None:
    """Reject Selection(B, appt_A, cons_A) before fetching or rendering A's note."""
    started = _start(api)
    consultation_id = started.resource_id
    before_calls = len(api.clinic.calls)
    before_store = api.clinic.store.snapshot()

    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(SECOND_PATIENT, APPOINTMENT, consultation_id))
        panel.widgets.confirm_services_btn.invoke()
        host.jobs.drain()

        new_calls = api.clinic.calls[before_calls:]
        assert not any(
            call.path == f"/api/v1/consultations/{consultation_id}" for call in new_calls
        )
        assert all(call.method == "GET" for call in new_calls)
        assert api.clinic.store.snapshot() == before_store
        assert host.current().service_ids == ()
        _assert_rejected_controls(panel)
        status = panel.widgets.status_var.get().lower()
        assert "mismatch" in status or "reselect" in status or "refused" in status


def test_wrong_patient_with_valid_appointment_cannot_start_consultation(
    api: Api, tk_root: tk.Tk
) -> None:
    """Reject Selection(B, appt_A) before Start can post a draft for A's appointment."""
    before_calls = len(api.clinic.calls)
    before_store = api.clinic.store.snapshot()

    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(SECOND_PATIENT, APPOINTMENT))
        assert panel.view_frame.note_text.cget("state") == "disabled"
        panel.widgets.start_btn.invoke()
        panel.start("Mismatched patient draft text")
        panel.widgets.confirm_services_btn.invoke()
        host.jobs.drain()

        new_calls = api.clinic.calls[before_calls:]
        assert not any(
            call.method == "POST" and call.path == "/api/v1/consultations" for call in new_calls
        )
        assert api.clinic.store.snapshot() == before_store
        assert host.current().consultation_id is None
        assert host.current().service_ids == ()
        _assert_rejected_controls(panel)
        status = panel.widgets.status_var.get().lower()
        assert "mismatch" in status or "reselect" in status or "refused" in status


def test_unavailable_context_blocks_and_401_expires_session(
    api: Api, tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop loading if visit context endpoint is unavailable, and keep 401 expiry."""
    started = _start(api)
    consultation_id = started.resource_id

    class _UnavailableTransport:
        """Minimal transport double raising 503 on context verification."""

        async def request(
            self,
            method: str,
            path: str,
            *,
            body: dict[str, object] | None = None,
            query: dict[str, str] | None = None,
            key: UUID | None = None,
            version: int | None = None,
        ) -> dict[str, object]:
            """Fail context verification with unavailable dependency."""
            del body, query, key, version
            raise DependencyUnavailableError(code="DEPENDENCY_UNAVAILABLE", message_key="api.busy")

    with pytest.raises(DependencyUnavailableError):
        asyncio.run(
            require_verified_visit(
                _UnavailableTransport(),
                patient_id=PATIENT,
                appointment_id=APPOINTMENT,
                consultation_id=consultation_id,
            )
        )

    with mounted(tk_root, api) as (panel, host):
        monkeypatch.setattr(panel._presenter.client, "_transport", _UnavailableTransport())
        before_calls = len(api.clinic.calls)
        _show(panel, host, Selection(PATIENT, APPOINTMENT, consultation_id))
        assert len(api.clinic.calls) == before_calls
        assert panel.state.error_code == "CONTEXT_UNAVAILABLE"
        _assert_rejected_controls(panel)

    with mounted(tk_root, api) as (panel, host):
        api.clinic.identity.expired.add("first")
        _show(panel, host, Selection(PATIENT, APPOINTMENT, consultation_id))
        assert host.expirations == 1
        _assert_rejected_controls(panel)


@dataclass
class _StringJobsAdapter:
    """Adapt ``s3_harness.Jobs`` to ``contracts.Jobs`` ``failed(str)`` semantics."""

    inner: Jobs

    def post(self, callback: Callable[[], None]) -> None:
        """Forward UI post to harness jobs queue."""
        self.inner.post(callback)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Convert worker exceptions into safe string error codes for ``SessionHost``."""

        def on_err(exc: Exception) -> None:
            """Extract safe domain code from exception."""
            failed(str(getattr(exc, "code", None) or "UNAVAILABLE"))

        return self.inner.submit(work, done, on_err)


def _drain(api: Api, jobs: Jobs) -> None:
    """Run all queued worker coroutines and Tk callbacks."""
    while jobs.work or jobs.callbacks:
        if jobs.work:
            api.runner.run(jobs.run_next())
        jobs.deliver()


class _ShellHostProto[SelT: SelectionLike](Protocol):
    """Subset of `#75` ``SessionHost`` used by delayed/sign-out helper."""

    def select(self, value: SelT) -> None:
        """Update shared selection."""
        ...


class _ScopedProto(Protocol):
    """Subset of `#75` ``ScopedJobs`` used by sign-out helper."""

    def reset(self, *, close: bool = False) -> None:
        """Invalidate current token generation."""
        ...


def _verify_delayed_and_signout[SelT: SelectionLike](
    api: Api,
    host_obj: _ShellHostProto[SelT],
    scoped: _ScopedProto,
    raw_jobs: Jobs,
    panel: ClinicalPanel,
    first_cons_id: UUID,
    expired_flag: list[bool],
    shared_selection_cls: Callable[[UUID, UUID, UUID | None], SelT],
) -> None:
    """Verify delayed read discard after switch and sign-out cancellation."""
    panel._confirm = lambda _t, _m: True
    gate = DelayedResponse(f"/api/v1/consultations/{first_cons_id}")
    api.clinic.delayed = gate
    panel.reload()
    old_task = api.runner.run(raw_jobs.start_next())
    try:
        api.runner.run(asyncio.wait_for(gate.reached.wait(), timeout=5))
        host_obj.select(shared_selection_cls(PATIENT, SAME_PATIENT_APPOINTMENT, None))
    finally:
        gate.release.set()
    try:
        api.runner.run(asyncio.wait_for(old_task, timeout=5))
    except asyncio.CancelledError:
        pass
    _drain(api, raw_jobs)
    assert panel.state.appointment_id == SAME_PATIENT_APPOINTMENT
    assert panel.state.consultation is None
    assert ORIGINAL not in _note(panel)

    panel.refresh(None)
    scoped.reset(close=True)
    panel.close()
    raw_jobs.deliver()
    assert raw_jobs.cancellations >= 1
    _assert_empty(panel.state)
    assert not expired_flag[0]


def test_shared_factory_lifecycle_when_shell_contracts_present(api: Api, tk_root: tk.Tk) -> None:
    """Exercise ``PanelFactory = mount`` with real #73/#75 host contracts when available."""
    if find_spec("clinic_management.desktop.contracts") is None or (
        find_spec("clinic_management.desktop.context") is None
    ):
        pytest.skip("Requires #73 contracts.py and #75 context.py on combined/merged tree")

    from clinic_management.desktop.context import (  # type: ignore[import-not-found, unused-ignore]
        NavigationGuard,
        ScopedJobs,
        SessionHost,
    )

    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        ActiveSession,
    )
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        Selection as SharedSelection,
    )

    clinical_factory: PanelFactory = mount
    started = _start(api)
    raw_jobs = Jobs(api.runner)
    scoped = ScopedJobs(_StringJobsAdapter(raw_jobs))
    session = ActiveSession(api.clinic.identity.actors["first"], api.transport("first"), 1)
    container = tk.Frame(tk_root)
    container.grid(row=0, column=0)
    mounted_panel: list[ClinicalPanel] = []
    expired_flag: list[bool] = [False]

    def on_select(target: SharedSelection) -> None:
        """Apply #75 guarded navigation before updating selection and panel."""
        p = mounted_panel[0]
        if isinstance(p, NavigationGuard) and not p.can_leave(target):
            return
        scoped.reset()
        host_obj.value = target
        p.show(target)

    host_obj = SessionHost(session, scoped, on_select, lambda: expired_flag.__setitem__(0, True))
    host_obj.value = SharedSelection(PATIENT, APPOINTMENT, started.resource_id)
    panel = cast("ClinicalPanel", clinical_factory(container, host_obj))
    mounted_panel.append(panel)
    try:
        _drain(api, raw_jobs)
        assert _note(panel) == ORIGINAL
        _edit_note(panel, "Unsaved clinical edit")
        panel._confirm = lambda _t, _m: False
        host_obj.select(SharedSelection(PATIENT, SAME_PATIENT_APPOINTMENT))
        assert host_obj.current().appointment_id == APPOINTMENT
        assert _note(panel) == "Unsaved clinical edit"
        _verify_delayed_and_signout(
            api,
            host_obj,
            scoped,
            raw_jobs,
            panel,
            started.resource_id,
            expired_flag,
            SharedSelection,
        )
        assert replace(SharedSelection(), patient_id=PATIENT).patient_id == PATIENT
    finally:
        panel.close()
        container.destroy()


def test_revoked_visit_cannot_save_or_keep_note() -> None:
    """Revoke assignment after loading and stop the save at the reference lookup."""
    from clinic_management.desktop.clients.clinical import ClinicalApiClient
    from clinic_management.desktop.presenters.clinical import ClinicalPresenter
    from tests.unit.desktop.test_clinical_desktop import (
        APPT_ID,
        PATIENT_ID,
        _FakeTransport,
        _ViewSpy,
    )

    async def run() -> None:
        """Load the original visit then deny its next context read."""
        transport = _FakeTransport()
        presenter = ClinicalPresenter(client=ClinicalApiClient(transport), view=_ViewSpy())
        await presenter.start_consultation(APPT_ID, "Draft", patient_id=PATIENT_ID)
        assert presenter.state.consultation
        transport.fail_denied = True
        state = await presenter.save_draft("Changed")
        assert transport.calls[-1][:2] == ("GET", f"/appointments/{APPT_ID}/context")
        assert state.error_code == "ACCESS_DENIED"
        assert not state.local_note and state.consultation is None

    asyncio.run(run())
