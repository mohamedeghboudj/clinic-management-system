"""Author regression tests for M1 Sprint 3 PR #70 review findings."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import sys
import tkinter as tk
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from tkinter import ttk as real_ttk
from typing import cast
from uuid import UUID, uuid4

import pytest

from clinic_management.api.clinical_routes import ClinicalHttpHandlers, JsonResult
from clinic_management.application.clinical.service import ClinicalService
from clinic_management.desktop.panels._clinical_helpers import SelectionLike
from clinic_management.desktop.panels.clinical import ClinicalPanel
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.errors import AuthenticationError, ClinicError, ConflictError
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.clinical_transaction import (
    InMemoryAppointmentRepository,
    memory_workflow_appointment_context,
)
from tests.unit.application import test_clinical_workflow as _cw

PATIENT_ID, APPT_ID = _cw.PATIENT_ID, _cw.APPT_ID

PATIENT_B = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
APPT_B = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
_REV_ROOT: list[tk.Tk] = []


@dataclass(frozen=True, slots=True)
class _Sel:
    """Selection double matching ``desktop.contracts.Selection``."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation_id: UUID | None = None
    service_ids: tuple[UUID, ...] = ()
    invoice_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class _Sess:
    """ActiveSession double matching ``desktop.contracts.ActiveSession``."""

    principal: Principal
    client: _ClinicalBridge
    epoch: int


class _StrJobs:
    """Manual queue matching ``desktop.contracts.Jobs`` with ``failed(str)``."""

    def __init__(self) -> None:
        """Initialize deferred work and Tk callback lists."""
        self.work: list[Callable[[], None]] = []
        self.posted: list[Callable[[], None]] = []

    def post(self, callback: Callable[[], None]) -> None:
        """Queue callback for Tk delivery."""
        self.posted.append(callback)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Defer coroutine execution and emit string failure codes matching #65."""
        cancelled = False

        def _exec() -> None:
            """Execute coroutine and enqueue UI callback."""
            if cancelled:
                return
            try:
                res = asyncio.run(work())
            except ClinicError as exc:
                code = (
                    "UNAUTHENTICATED"
                    if isinstance(exc, AuthenticationError)
                    else (exc.code or "PERMISSION_DENIED")
                )
                self.post(lambda: None if cancelled else failed(code))
            except Exception:  # noqa: BLE001 -- runtime boundary converts errors to code
                self.post(lambda: None if cancelled else failed("UNAVAILABLE"))
            else:
                self.post(lambda: None if cancelled else done(res))

        def _cancel() -> None:
            """Cancel queued work or delivery."""
            nonlocal cancelled
            cancelled = True

        self.work.append(_exec)
        return _cancel

    def complete(self, index: int = 0) -> None:
        """Finish one queued worker task synchronously."""
        self.work.pop(index)()

    def drain(self) -> None:
        """Run all pending worker tasks and deliver Tk callbacks."""
        while self.work or self.posted:
            if self.work:
                self.complete(0)
            while self.posted:
                self.posted.pop(0)()


class _ShellHost:
    """Host double simulating #75 ``NavigationGuard`` and selection commit order."""

    def __init__(self, principal: Principal, client: _ClinicalBridge) -> None:
        """Bind initial session and selection."""
        self.jobs = _StrJobs()
        self.session = _Sess(principal=principal, client=client, epoch=1)
        self._sel: SelectionLike = _Sel()
        self.panel: ClinicalPanel | None = None

    def current(self) -> SelectionLike:
        """Return active selection."""
        return self._sel

    def select(self, value: SelectionLike) -> None:
        """Invoke ``can_leave`` before committing selection change like ``DesktopShell``."""
        if self.panel is not None and not self.panel.can_leave(value):
            return
        self._sel = value
        if self.panel is not None:
            self.panel.show(value)

    def expire(self) -> None:
        """Record auth expiration call."""


@dataclass
class _Req:
    """Minimal request double for ``ClinicalHttpHandlers``."""

    headers: dict[str, str]
    match_info: dict[str, str]
    raw_body: str
    query: dict[str, str] = field(default_factory=dict)

    async def text(self) -> str:
        """Return UTF-8 request body."""
        return self.raw_body


class _ClinicalBridge:
    """Direct HTTP bridge into real ``ClinicalHttpHandlers`` supporting error injection."""

    def __init__(self, workflow: ClinicalService, principal: Principal) -> None:
        """Bind handlers to a fixed staff principal."""
        self.workflow = workflow
        self.handlers = ClinicalHttpHandlers(workflow)
        self.principal = principal
        self.calls: list[tuple[str, str]] = []
        self.forced_next_error: ClinicError | None = None
        self.forced_str_error: str | None = None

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
        """Dispatch v1 clinical endpoint or injected failure."""
        del query
        self.calls.append((method, path))
        if self.forced_str_error is not None:
            err = self.forced_str_error
            self.forced_str_error = None
            raise RuntimeError(err)
        if self.forced_next_error is not None and method != "GET":
            exc = self.forced_next_error
            self.forced_next_error = None
            raise exc
        headers: dict[str, str] = {}
        if key is not None:
            headers["Idempotency-Key"] = str(key)
        if version is not None:
            headers["If-Match"] = f'"{version}"'
        parts = [p for p in path.split("/") if p]
        keys = {
            "appointments": "appointment_id",
            "consultations": "consultation_id",
            "clinical-entries": "entry_id",
            "patients": "patient_id",
        }
        match = {keys[parts[0]]: parts[1]} if len(parts) >= 2 and parts[0] in keys else {}
        if (
            method == "GET"
            and len(parts) == 3
            and parts[0] == "appointments"
            and parts[2] == "context"
        ):
            return memory_workflow_appointment_context(
                self.workflow, self.principal, UUID(parts[1])
            )
        res = await self._call(method, parts, _Req(headers, match, json.dumps(body or {})))
        return dict(res.body)

    async def _call(self, method: str, parts: list[str], req: _Req) -> JsonResult:
        """Route method and path tokens to ``ClinicalHttpHandlers``."""
        routes: dict[tuple[str, int, str, str], tuple[str, bool]] = {
            ("POST", 1, "consultations", ""): ("start", True),
            ("PATCH", 3, "consultations", "note"): ("save_note", True),
            ("POST", 3, "consultations", "finalize"): ("finalize", True),
            ("POST", 3, "clinical-entries", "amendments"): ("amend", True),
            ("POST", 1, "prescriptions", ""): ("prescribe", True),
            ("GET", 3, "patients", "history"): ("history", False),
            ("GET", 1, "services", ""): ("services", False),
            ("GET", 2, "consultations", ""): ("consultation", False),
            ("GET", 2, "clinical-entries", ""): ("corrections", False),
        }
        name, corr = routes[(method, len(parts), parts[0], parts[2] if len(parts) == 3 else "")]
        kw = {"principal": self.principal, **({"correlation_id": uuid4()} if corr else {})}
        return cast("JsonResult", await getattr(self.handlers, name)(req, **kw))


@pytest.fixture(scope="module", autouse=True)
def _teardown_root() -> Iterator[None]:
    """Destroy Tk root on main thread when module finishes."""
    yield
    while _REV_ROOT:
        _REV_ROOT.pop().destroy()
    gc.collect()


@contextmanager
def _tk_container() -> Iterator[tk.Misc]:
    """Yield real Tk container or skip if graphical display is unavailable."""
    if not _REV_ROOT:
        lib = Path(sys.prefix) / "Library" / "lib"
        if (lib / "tcl8.6").is_dir() and (lib / "tk8.6").is_dir():
            os.environ.setdefault("TCL_LIBRARY", str(lib / "tcl8.6"))
            os.environ.setdefault("TK_LIBRARY", str(lib / "tk8.6"))
        try:
            root = tk.Tk()
            root.withdraw()
            _REV_ROOT.append(root)
        except tk.TclError:
            pytest.skip("Requires graphical Tk display")
    frame = real_ttk.Frame(_REV_ROOT[0])
    frame.grid(row=0, column=0, sticky="nsew")
    try:
        yield frame
    finally:
        frame.destroy()


def _set_version(panel: ClinicalPanel, version: int) -> bool:
    """Adjust consultation version for stale-modal regression testing."""
    cons = panel._presenter.state.consultation
    assert cons is not None
    panel._presenter.state = replace(
        panel._presenter.state, consultation=replace(cons, version=version)
    )
    return True


def _step(host: _ShellHost, fn: Callable[[], object]) -> None:
    """Execute panel/host action and drain queued async jobs and Tk callbacks."""
    fn()
    host.jobs.drain()


def _assert_finalize_blocked(panel: ClinicalPanel, host: _ShellHost, tx: _ClinicalBridge) -> None:
    """Invoke ``finalize`` and verify zero ``POST /finalize`` requests occur."""
    since = len(tx.calls)
    _step(host, panel.finalize)
    assert not any(p.endswith("/finalize") for _, p in tx.calls[since:])


def _mount_test_panel(
    frame: tk.Misc, *, confirm: Callable[[str, str], bool] | None = None
) -> tuple[
    ClinicalService, Principal, Principal, Principal, _ClinicalBridge, _ShellHost, ClinicalPanel
]:
    """Mount a ``ClinicalPanel`` wired to real ``ClinicalService`` for regressions."""
    store, workflow, doc_a, doc_b, secretary = _cw._setup_clinic()
    appt_b = Appointment(
        id=APPT_B,
        clinic_id=_cw.CLINIC_ID,
        patient_id=PATIENT_B,
        doctor_id=_cw.DOCTOR_A,
        room_id=_cw.ROOM_ID,
        slot=TimeSlot(start=_cw.T0 + timedelta(minutes=45), end=_cw.T0 + timedelta(minutes=75)),
        updated_at=_cw.T0,
    )
    appt_b.check_in(at=_cw.T0)
    InMemoryAppointmentRepository(store).add(appt_b)
    tx = _ClinicalBridge(workflow, doc_a)
    host = _ShellHost(doc_a, tx)
    panel = ClinicalPanel(frame, host, confirm=confirm or (lambda _t, _m: True))
    host.panel = panel
    return workflow, doc_a, doc_b, secretary, tx, host, panel


def test_finalize_paste_conflict_double_click_and_amendment() -> None:
    """Verify paste/cut bindings, save 409 conflict blocking, double-click and amendment."""
    with _tk_container() as frame:
        _, _, _, _, tx, host, panel = _mount_test_panel(frame)
        try:
            nt = panel.view_frame.note_text
            assert nt.bind("<<Paste>>") and nt.bind("<<Cut>>")
            _step(host, lambda: host.select(_Sel(PATIENT_ID, APPT_ID)))
            panel.set_responsive_width(1200)
            _step(host, lambda: panel.start("Draft v0"))
            nt.insert("end", " + paste")
            nt.event_generate("<<Paste>>")
            nt.update()
            tx.forced_next_error = ConflictError(code="STALE_VERSION", message_key="clinical.stale")
            _step(host, lambda: panel.save("Conflicting draft"))
            assert (
                panel.state.stale_conflict
                and str(panel.view_frame.finalize_btn.cget("state")) == "disabled"
            )
            _assert_finalize_blocked(panel, host, tx)
            _step(host, panel.reload)
            since = len(tx.calls)
            panel.finalize()
            _step(host, panel.finalize)
            assert sum(1 for _, p in tx.calls[since:] if p.endswith("/finalize")) == 1
            _step(host, lambda: panel.refresh(None))
            panel.widgets.history_list.selection_set(0)
            _step(host, panel._open_selected_history)
            _step(host, lambda: panel._amend_entry("Correction", "Amended text"))
            eh = panel.state.entry_history
            assert eh is not None and eh.original.content == "Draft v0" and len(eh.amendments) == 1
        finally:
            panel.close()


def test_finalize_rejects_unsaved_edits_and_stale_modal() -> None:
    """Prevent finalizing unsaved editor changes, stale conflicts, cancels and stale modals."""
    with _tk_container() as frame:
        _, _, _, _, tx, host, panel = _mount_test_panel(frame)
        try:
            _step(host, lambda: host.select(_Sel(PATIENT_ID, APPT_ID)))
            _step(host, lambda: panel.start("Saved draft v0"))
            assert str(panel.view_frame.finalize_btn.cget("state")) == "normal"
            panel.view_frame.note_text.insert("end", " + unsaved edit")
            panel._on_note_edited()
            assert str(panel.view_frame.finalize_btn.cget("state")) == "disabled"
            _assert_finalize_blocked(panel, host, tx)
            assert "save" in panel.widgets.status_var.get().lower()
            _step(host, lambda: panel.save("Saved draft v1"))
            assert str(panel.view_frame.finalize_btn.cget("state")) == "normal"
            panel._confirm = lambda _t, _m: False
            _assert_finalize_blocked(panel, host, tx)
            panel._confirm = lambda _t, _m: _set_version(panel, 2)
            _assert_finalize_blocked(panel, host, tx)
            _set_version(panel, 1)
            panel._confirm = lambda _t, _m: True
            panel.finalize()
            host.jobs.drain()
            cons_after = panel.state.consultation
            assert cons_after is not None and cons_after.status is ConsultationStatus.FINAL
            assert str(panel.view_frame.note_text.cget("state")) == "disabled"
        finally:
            panel.close()


def test_navigation_guard_preserves_host_selection_and_handles_reversed_replies() -> None:
    """Keep host/note synchronized via can_leave and drop out-of-order or late-denied replies."""
    confirm_log: list[bool] = [False, False, True]
    with _tk_container() as frame:
        _, _, _, _, _, host, panel = _mount_test_panel(
            frame, confirm=lambda _t, _m: confirm_log.pop(0)
        )
        try:
            host.select(_Sel(patient_id=PATIENT_ID, appointment_id=APPT_ID))
            host.jobs.drain()
            panel.start("Patient A draft note")
            host.jobs.drain()
            cons_id = panel.state.consultation.consultation_id  # type: ignore[union-attr]

            # Service-only change must NOT prompt user
            assert panel.can_leave(_Sel(PATIENT_ID, APPT_ID, cons_id, (uuid4(),))) is True
            assert len(confirm_log) == 3

            panel.view_frame.note_text.insert("end", " + dirty edit")
            panel._on_note_edited()
            panel.view_frame.reason_var.set("Old reason")
            panel.widgets.rx_vars["name"].set("Old med")

            # Decline leave -> shell keeps A selection & note intact
            host.select(_Sel(patient_id=PATIENT_B, appointment_id=APPT_B))
            assert host.current() == _Sel(patient_id=PATIENT_ID, appointment_id=APPT_ID)
            assert "dirty edit" in panel.view_frame.note_text.get("1.0", "end")

            host._sel = _Sel(PATIENT_ID, APPT_ID, cons_id)
            panel.show(host.current())
            host.jobs.drain()
            panel.view_frame.note_text.insert("end", " + same patient edit")
            panel._on_note_edited()
            host.select(_Sel(PATIENT_ID, APPT_B))
            assert host.current() == _Sel(PATIENT_ID, APPT_ID, cons_id)
            host.select(_Sel(PATIENT_B, APPT_B))
            assert host.current() == _Sel(PATIENT_B, APPT_B)
            assert panel.view_frame.reason_var.get() == ""
            assert panel.widgets.rx_vars["name"].get() == "" and not confirm_log
            panel.show(_Sel(PATIENT_ID, APPT_ID, cons_id))
            host.select(_Sel(PATIENT_B, APPT_B))
            if len(host.jobs.work) >= 2:
                host.jobs.complete(-1)
                host.jobs.drain()
            assert panel.state.patient_id == PATIENT_B and panel.state.consultation is None
            old_visit = panel.visit_token - 1
            stale_denied = replace(panel.state, error_code="PERMISSION_DENIED", local_note="")
            panel.apply_state(stale_denied, expected_epoch=1, expected_visit=old_visit)
            assert panel.state.patient_id == PATIENT_B and panel.state.error_code is None
        finally:
            panel.close()


def test_inconsistent_encounter_reference_is_rejected_without_rendering() -> None:
    """Reject a consultation belonging to appointment A when selected under patient/appt B."""
    with _tk_container() as frame:
        workflow, doc_a, doc_b, secretary, _, host, panel = _mount_test_panel(frame)
        try:
            host.select(_Sel(PATIENT_ID, APPT_ID))
            host.jobs.drain()
            panel.start("Patient A confidential note")
            host.jobs.drain()
            cons_id = panel.state.consultation.consultation_id  # type: ignore[union-attr]
        finally:
            panel.close()

        checks = (
            (doc_a, _Sel(PATIENT_B, APPT_B, cons_id), "CONTEXT_MISMATCH"),
            (doc_b, _Sel(PATIENT_ID, APPT_ID, cons_id), None),
            (secretary, _Sel(PATIENT_ID, APPT_ID, cons_id), None),
        )
        for actor, sel, exp_code in checks:
            r_host = _ShellHost(actor, _ClinicalBridge(workflow, actor))
            p_res = ClinicalPanel(frame, r_host)
            r_host.panel = p_res
            try:
                r_host.select(sel)
                r_host.jobs.drain()
                nt = p_res.view_frame.note_text
                assert p_res.state.consultation is None and p_res.state.local_note == ""
                txt = nt.get("1.0", "end")
                assert "Patient A confidential" not in txt and str(nt.cget("state")) == "disabled"
                assert exp_code is None or p_res.state.error_code == exp_code
            finally:
                p_res.close()


def test_handoff_publishes_created_consultation_id_and_handles_string_errors() -> None:
    """Publish created consultation_id, clear obsolete invoice_id and map string job errors."""
    with _tk_container() as frame:
        _, _, _, _, tx, host, panel = _mount_test_panel(frame)
        try:
            inv_id = uuid4()
            host._sel = _Sel(PATIENT_ID, APPT_ID, None, (), inv_id)
            _step(host, lambda: panel.show(host.current()))
            _step(host, lambda: panel.start("Ready for billing handoff"))
            _step(host, panel.finalize)
            cons_id = panel.state.consultation.consultation_id  # type: ignore[union-attr]
            svc_id = panel.state.services[0].service_id
            panel.widgets.services_list.selection_set(0)
            panel._confirm = lambda _t, _m: False
            panel.widgets.confirm_services_btn.invoke()
            assert host.current().invoice_id == inv_id and not host.current().service_ids
            panel._confirm = lambda _t, _m: True
            panel.widgets.confirm_services_btn.invoke()
            pub = host.current()
            assert pub == _Sel(PATIENT_ID, APPT_ID, cons_id, (svc_id,), None)
            before = len(tx.calls)
            _step(host, lambda: panel.show(pub))
            assert len(tx.calls) == before
            tx.forced_str_error = "UNAVAILABLE"
            _step(host, lambda: panel.refresh(None))
            status = panel.widgets.status_var.get().lower()
            assert "str" not in status and ("unavailable" in status or "retry" in status)
        finally:
            panel.close()
            panel.close()
