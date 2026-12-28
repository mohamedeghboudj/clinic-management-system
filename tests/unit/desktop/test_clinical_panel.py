"""Tests for Sprint 3 ``ClinicalPanel``, epoch safety, recovery and Tk usability."""

from __future__ import annotations

import asyncio
import gc
import tkinter as tk
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from tkinter import ttk as real_ttk
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.panels import _clinical_helpers, _clinical_layout
from clinic_management.desktop.panels._clinical_helpers import SelectionLike
from clinic_management.desktop.panels.clinical import ClinicalPanel
from clinic_management.desktop.views import clinical as clinical_views
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.enums import ConsultationStatus
from tests.unit.desktop.test_clinical_desktop import (
    APPT_ID,
    CLINIC_ID,
    CONS_ID,
    DOCTOR_ID,
    PATIENT_ID,
    SVC_ID,
    _FakeTransport,
)

T_NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


type _PendingJob = tuple[
    Callable[[], Awaitable[object]], Callable[[object], None], Callable[[str], None]
]
_SHARED_ROOT: list[tk.Tk] = []


@dataclass(frozen=True, slots=True)
class _FakeSelection:
    """In-test Selection stub matching Sprint 3 ``desktop/contracts.py``."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation_id: UUID | None = None
    service_ids: tuple[UUID, ...] = ()
    invoice_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class _FakeSession:
    """In-test ActiveSession stub matching Sprint 3 ``desktop/contracts.py``."""

    principal: Principal
    client: _FakeTransport
    epoch: int


class _FakeJobs:
    """Deterministic manual/immediate Tk-asyncio job queue for panel tests."""

    def __init__(self, *, immediate: bool = True) -> None:
        """Initialize queued callbacks and active job tracking."""
        self.immediate = immediate
        self.posted: list[Callable[[], None]] = []
        self.pending: list[_PendingJob] = []
        self.cancelled: list[int] = []
        self._next_id = 0

    def post(self, callback: Callable[[], None]) -> None:
        """Enqueue or run a Tk callback immediately."""
        if self.immediate:
            callback()
        else:
            self.posted.append(callback)

    def drain_posted(self) -> None:
        """Execute all queued Tk callbacks in FIFO order."""
        while self.posted:
            self.posted.pop(0)()

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Run coroutine immediately or defer for explicit concurrency testing."""
        self._next_id += 1
        job_id = self._next_id
        if not self.immediate:
            self.pending.append((work, lambda r: done(r), failed))  # type: ignore[arg-type]
            return lambda: self.cancelled.append(job_id)
        try:
            result = asyncio.run(work())
        except Exception as exc:  # noqa: BLE001 -- test double converts failures to codes
            failed(str(getattr(exc, "code", None) or "UNAVAILABLE"))
        else:
            done(result)
        return lambda: self.cancelled.append(job_id)

    def run_next_pending(self) -> None:
        """Execute one deferred async job synchronously for test determinism."""
        work, done, failed = self.pending.pop(0)
        try:
            result = asyncio.run(work())
        except Exception as exc:  # noqa: BLE001 -- test double converts failures to codes
            failed(str(getattr(exc, "code", None) or "UNAVAILABLE"))
        else:
            done(result)
        self.drain_posted()


class _FakeHost:
    """In-test Host stub matching Sprint 3 ``desktop/contracts.py``."""

    def __init__(self, transport: _FakeTransport, *, immediate: bool = True) -> None:
        """Build synthetic doctor session and selection container."""
        self.jobs = _FakeJobs(immediate=immediate)
        principal = Principal(
            account_id=uuid4(),
            clinic_id=CLINIC_ID,
            membership_id=uuid4(),
            staff_id=DOCTOR_ID,
            patient_id=None,
            roles=frozenset({Role.DOCTOR}),
            auth_version=1,
        )
        self.session = _FakeSession(principal=principal, client=transport, epoch=1)
        self._selection: SelectionLike = _FakeSelection()
        self.selections: list[SelectionLike] = []
        self.expired_count = 0

    def current(self) -> SelectionLike:
        """Return active desktop selection."""
        return self._selection

    def select(self, value: SelectionLike) -> None:
        """Record selection updates."""
        self._selection = value
        self.selections.append(value)

    def expire(self) -> None:
        """Count auth expiry notifications."""
        self.expired_count += 1


class _HeadlessVar:
    """In-memory StringVar for display-less CI environments."""

    def __init__(self, master: object = None, value: str = "") -> None:
        """Initialize stored string."""
        del master
        self._value = value

    def get(self) -> str:
        """Return stored string."""
        return self._value

    def set(self, value: str) -> None:
        """Update stored string."""
        self._value = value


class _HeadlessWidget:
    """In-memory widget stand-in supporting Tk/ttk calls cleanly in headless CI."""

    def __init__(self, _master: object | None = None, **kw: object) -> None:
        """Initialize widget buffers and state."""
        cmd = kw.get("command")
        self._command = cmd if callable(cmd) else None
        self.state = str(kw.get("state", "normal"))
        var = kw.get("textvariable")
        self._var = var if isinstance(var, _HeadlessVar) else None
        self.text_value = ""
        self.items: list[str] = []
        self._selected: list[int] = []

    def _noop(self, *_a: object, **_kw: object) -> None:
        """No-op layout/focus/lifecycle stub."""

    grid = pack = grid_configure = columnconfigure = rowconfigure = bind = _noop
    focus_set = mark_set = withdraw = geometry = update_idletasks = destroy = _noop

    def configure(self, **kw: object) -> None:
        """Store widget configuration changes."""
        if "state" in kw:
            self.state = str(kw["state"])

    def cget(self, key: str) -> str:
        """Read widget option."""
        return self.state if key == "state" else ""

    def delete(self, *_a: object) -> None:
        """Clear text/list buffers."""
        self.text_value = ""
        self.items.clear()
        self._selected.clear()

    def insert(self, _idx: object, value: str) -> None:
        """Append text or listbox row."""
        self.text_value += value
        self.items.append(value)

    def get(self, *_a: object) -> str:
        """Return text content."""
        return self._var.get() if self._var is not None else self.text_value

    def invoke(self) -> None:
        """Invoke callback when enabled."""
        if self._command is not None and self.state != "disabled":
            self._command()

    focus_get = lambda self: None  # noqa: E731
    index = lambda self, _m: "1.0"  # noqa: E731

    def curselection(self) -> tuple[int, ...]:
        """Return selected listbox rows."""
        return tuple(self._selected)

    def selection_set(self, index: int) -> None:
        """Mark row index selected."""
        self._selected = [index]


def _install_headless_tk(monkeypatch: pytest.MonkeyPatch) -> tk.Tk:
    """Install headless Tk/ttk replacements when no display server exists."""
    fake_tk = SimpleNamespace(
        StringVar=_HeadlessVar,
        Text=_HeadlessWidget,
        Listbox=_HeadlessWidget,
        Entry=_HeadlessWidget,
        TclError=tk.TclError,
    )
    fake_ttk = SimpleNamespace(
        Frame=_HeadlessWidget,
        Label=_HeadlessWidget,
        Button=_HeadlessWidget,
        Entry=_HeadlessWidget,
        LabelFrame=_HeadlessWidget,
        Style=lambda _w=None: SimpleNamespace(
            configure=lambda *_a, **_k: None, map=lambda *_a, **_k: None
        ),
    )
    for attr in ("__init__", "grid", "columnconfigure", "rowconfigure", "bind", "destroy"):
        monkeypatch.setattr(real_ttk.Frame, attr, lambda *_a, **_k: None)
    for mod in (_clinical_layout, clinical_views):
        monkeypatch.setattr(mod, "tk", fake_tk)
        monkeypatch.setattr(mod, "ttk", fake_ttk)
    monkeypatch.setattr(_clinical_helpers, "ttk", fake_ttk)
    return cast("tk.Tk", _HeadlessWidget())


@contextmanager
def _tk_frame(monkeypatch: pytest.MonkeyPatch) -> Iterator[tk.Misc]:
    """Yield an isolated Tk container (real Tk or headless fallback) and clean up."""
    if not _SHARED_ROOT:
        try:
            root = tk.Tk()
            root.withdraw()
            root.geometry("1366x768")
            _SHARED_ROOT.append(root)
        except tk.TclError:
            yield _install_headless_tk(monkeypatch)
            return
    frame = real_ttk.Frame(_SHARED_ROOT[0])
    frame.grid(row=0, column=0, sticky="nsew")
    try:
        yield frame
    finally:
        frame.destroy()


@pytest.fixture(scope="module", autouse=True)
def _teardown_shared_tk_root() -> Iterator[None]:
    """Destroy the module-level Tk interpreter on teardown."""
    yield
    while _SHARED_ROOT:
        _SHARED_ROOT.pop().destroy()
    gc.collect()


def _attr(obj: object, name: str) -> object:
    """Read an attribute dynamically without mypy narrowing earlier assertions."""
    return getattr(obj, name)


def _fill_rx(panel: ClinicalPanel, vals: tuple[str, ...]) -> None:
    """Populate prescription builder variables concisely."""
    keys = ("name", "strength", "form", "dose", "route", "frequency", "duration")
    for key, value in zip(keys, vals, strict=True):
        panel.widgets.rx_vars[key].set(value)


def _rx_names(panel: ClinicalPanel) -> list[str]:
    """Return ordered prescription medication names."""
    return [i.medication.name for i in panel.state.prescription_items]


def _panel(
    container: tk.Misc, *, immediate: bool = True, confirm_answers: list[bool] | None = None
) -> tuple[ClinicalPanel, _FakeHost, _FakeTransport]:
    """Create mounted ``ClinicalPanel`` with scripted confirmation responses."""
    tx = _FakeTransport()
    host = _FakeHost(tx, immediate=immediate)
    answers = list(confirm_answers) if confirm_answers is not None else [True] * 10
    panel = ClinicalPanel(
        container, host, confirm=lambda _t, _m: answers.pop(0) if answers else True
    )
    panel.show(host.current())
    return panel, host, tx


def test_mount_open_visit_double_click_and_stale_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify mount, open_visit, blank/double-click guards and stale draft recovery."""
    with _tk_frame(monkeypatch) as container:
        tx = _FakeTransport()
        host = _FakeHost(tx, immediate=True)
        host.select(_FakeSelection(patient_id=PATIENT_ID, appointment_id=APPT_ID))
        mounted = ClinicalPanel(container, host)
        mounted.show(host.current())
        assert mounted.state.consultation is None
        assert not any(m == "POST" and p == "/consultations" for m, p, *_ in tx.calls)
        mounted.close()
        mounted.close()

        panel, deferred_host, deferred_tx = _panel(container, immediate=False)
        try:
            panel.show(_FakeSelection(patient_id=PATIENT_ID, appointment_id=APPT_ID))
            deferred_host.jobs.run_next_pending()
            panel.start("   ")
            assert "[! Error]" in panel.widgets.status_var.get()

            panel.start("Initial exam findings")
            panel.start("Duplicate click ignored")
            assert len(deferred_host.jobs.pending) == 1
            deferred_host.jobs.run_next_pending()
            assert panel.state.consultation is not None and panel.state.consultation.version == 0

            deferred_tx.fail_next_conflict = True
            panel.save("Unsaved clinician edits")
            deferred_host.jobs.run_next_pending()
            assert panel.state.stale_conflict and "[! Conflict]" in panel.widgets.status_var.get()
            assert panel.state.local_note == "Unsaved clinician edits"

            deferred_tx.note = "Other clinician server text"
            panel.widgets.compare_btn.invoke()
            deferred_host.jobs.run_next_pending()
            assert "Other clinician server text" in panel.widgets.conflict_snapshot.get(
                "1.0", "end"
            )
            assert panel.state.local_note == "Unsaved clinician edits"

            panel.reload()
            deferred_host.jobs.run_next_pending()
            assert not _attr(panel.state, "stale_conflict")
            assert panel.state.local_note == "Other clinician server text"
        finally:
            panel.close()


def test_finalize_prescriptions_corrections_and_billing_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify confirmation guards, ordered Rx builder, amendments and safe billing handoff."""
    with _tk_frame(monkeypatch) as container:
        panel, host, tx = _panel(container, confirm_answers=[False, True, True, True, True])
        tx.consultation_exists = True
        try:
            panel.show(
                _FakeSelection(
                    patient_id=PATIENT_ID, appointment_id=APPT_ID, consultation_id=CONS_ID
                )
            )
            cons = panel.state.consultation
            assert cons is not None and cons.status is ConsultationStatus.DRAFT
            panel.finalize()
            assert _attr(panel.state.consultation, "status") is ConsultationStatus.DRAFT
            panel.finalize()
            assert _attr(panel.state.consultation, "status") is ConsultationStatus.FINAL
            assert str(panel.view_frame.note_text.cget("state")) == "disabled"
            panel.widgets.add_rx_btn.invoke()
            assert "required" in panel.widgets.rx_error_var.get().lower()
            for vals in (
                ("Amoxicillin", "500 mg", "capsule", "1 cap", "oral", "tid", "7d"),
                ("Paracetamol", "", "", "500 mg", "oral", "prn", "3d"),
            ):
                _fill_rx(panel, vals)
                panel.widgets.add_rx_btn.invoke()
            assert _rx_names(panel) == ["Amoxicillin", "Paracetamol"]
            panel.view_frame.rx_list.selection_set(1)
            panel.widgets.up_rx_btn.invoke()
            assert _rx_names(panel) == ["Paracetamol", "Amoxicillin"]
            panel.view_frame.rx_list.selection_set(0)
            panel.widgets.remove_rx_btn.invoke()
            assert _rx_names(panel) == ["Amoxicillin"]
            panel.view_frame.issue_rx_btn.invoke()
            assert panel.state.prescription_items == ()
            panel.widgets.history_list.selection_set(0)
            panel.widgets.open_entry_btn.invoke()
            assert panel.state.entry_history is not None
            panel.view_frame.reason_var.set("Clarify dosage")
            panel.view_frame.replacement_text.insert(0, "Amoxicillin 500 mg updated note")
            panel.view_frame.amend_btn.invoke()
            assert "CORRECTION #1" in panel.view_frame.corrections_text.get("1.0", "end")
            panel.widgets.services_list.selection_set(0)
            panel.widgets.confirm_services_btn.invoke()
            assert host.current().consultation_id == CONS_ID
            assert host.current().service_ids == (SVC_ID,) and len(tx.calls) > 0
        finally:
            panel.close()


def test_denials_context_switch_reconnect_stale_epoch_and_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify denial wipes text, reconnect keeps drafts, stale epochs drop and narrow stacks."""
    with _tk_frame(monkeypatch) as container:
        panel, host, tx = _panel(container, confirm_answers=[False, True])
        tx.consultation_exists = True
        try:
            panel.show(
                _FakeSelection(
                    patient_id=PATIENT_ID, appointment_id=APPT_ID, consultation_id=CONS_ID
                )
            )
            panel.view_frame.note_text.insert("end", " + unsaved draft")
            panel._on_note_edited()
            assert panel.state.dirty is True
            other_sel = _FakeSelection(patient_id=uuid4(), appointment_id=uuid4())
            assert panel.can_leave(other_sel) is False and panel.state.patient_id == PATIENT_ID
            assert "unsaved draft" in panel.view_frame.note_text.get("1.0", "end")
            tx.note, tx.version = "Remote server edit", 3
            panel.refresh(None)
            assert (
                panel.state.stale_conflict is True
                and "unsaved draft" in panel.view_frame.note_text.get("1.0", "end")
            )
            unrelated = ChangeHint(
                event_id=uuid4(),
                event_type="APPOINTMENT_BOOKED",
                entity_id=uuid4(),
                entity_version=1,
            )
            panel.refresh(unrelated)
            assert not any(m == "POST" and p == "/consultations" for m, p, *_ in tx.calls)
            other_patient = uuid4()
            assert panel.can_leave(_FakeSelection(patient_id=other_patient)) is True
            panel.show(_FakeSelection(patient_id=other_patient))
            assert (
                panel.state.patient_id == other_patient
                and panel.view_frame.note_text.get("1.0", "end-1c") == ""
            )
            tx.fail_denied = True
            panel.refresh(None)
            assert (
                panel.state.error_code == "ACCESS_DENIED"
                and "[Denied]" in panel.widgets.status_var.get()
            )
            assert panel.view_frame.note_text.get("1.0", "end-1c") == ""
            host.session = replace(host.session, epoch=2)
            panel.apply_state(
                replace(panel.state, local_note="Old epoch leak"),
                expected_epoch=1,
                expected_visit=panel.visit_token,
            )
            assert "Old epoch leak" not in panel.view_frame.note_text.get("1.0", "end")
            panel.set_responsive_width(800)
            assert _attr(panel.widgets, "stacked") is True
            panel.set_responsive_width(1366)
            assert _attr(panel.widgets, "stacked") is False
            panel.widgets.filter_var.set("General")
            panel._apply_filters()
            panel._on_escape()
            assert panel.widgets.filter_var.get() == ""
        finally:
            panel.close()


def test_clinical_panel_headless_ci_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify headless fake-Tk fallback passes cleanly for X11-less Linux CI."""
    root = _install_headless_tk(monkeypatch)
    panel, host, tx = _panel(root)
    tx.consultation_exists = True
    try:
        panel.show(_FakeSelection(PATIENT_ID, APPT_ID, CONS_ID))
        assert panel.state.consultation is not None and not host.selections
        assert "Initial note" in panel.view_frame.note_text.get("1.0", "end")
    finally:
        panel.close()
        root.destroy()
