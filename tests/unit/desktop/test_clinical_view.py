"""Headless-safe tests for Tkinter ``ClinicalViewFrame`` and widget formatters."""

from __future__ import annotations

import gc
import tkinter as tk
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from tkinter import ttk as real_ttk
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page
from clinic_management.application.contracts.visit import (
    CommandReceipt,
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.desktop.clients.clinical import ClinicalApiClient
from clinic_management.desktop.panels._clinical_actions import (
    break_widget_cycles,
    collect_widget_nodes,
    confirm_and_finalize,
    dispatch_selection_load,
    issue_prescription_action,
    refresh_workspace,
    save_visit_draft,
)
from clinic_management.desktop.panels._clinical_helpers import SelectionLike
from clinic_management.desktop.panels._clinical_layout import ClinicalWidgets
from clinic_management.desktop.presenters.clinical import ClinicalPresenter, ClinicalViewState
from clinic_management.desktop.views import clinical as clinical_views
from clinic_management.desktop.views.clinical import (
    ClinicalViewFrame,
    format_corrections_text,
    format_prescription_line,
    format_service_line,
)
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.shared.money import Money
from tests.unit.desktop.test_clinical_desktop import _FakeTransport, _ViewSpy

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000401")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000402")
APPT_ID = UUID("00000000-0000-0000-0000-000000000403")
CONS_ID = UUID("00000000-0000-0000-0000-000000000404")
DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000405")
ENTRY_ID = UUID("00000000-0000-0000-0000-000000000406")
SVC_ID = UUID("00000000-0000-0000-0000-000000000407")
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)


class _FakeVar:
    """In-memory ``StringVar`` stand-in for headless CI environments without X11."""

    def __init__(self, value: str = "") -> None:
        """Initialize stored string value."""
        self._value = value

    def set(self, value: str) -> None:
        """Store updated string value."""
        self._value = value

    def get(self) -> str:
        """Return stored string value."""
        return self._value


class _FakeWidget:
    """In-memory widget stand-in supporting Text, Listbox, Entry, and Button calls."""

    def __init__(
        self,
        _master: object | None = None,
        *,
        command: Callable[[], None] | None = None,
        state: str = "normal",
        **_kwargs: object,
    ) -> None:
        """Initialize fake widget buffers and state."""
        self._command = command
        self.state = state
        self.text_value = ""
        self.items: list[str] = []

    def pack(self, **_kwargs: object) -> None:
        """No-op geometry placement."""

    def configure(self, **kwargs: object) -> None:
        """Update configurable widget properties."""
        if "state" in kwargs:
            self.state = str(kwargs["state"])

    def delete(self, _start: object, _end: object) -> None:
        """Clear stored buffer or listbox items."""
        self.text_value = ""
        self.items.clear()

    def insert(self, _index: object, value: str) -> None:
        """Insert string into text buffer or append item to listbox."""
        self.text_value += value
        self.items.append(value)

    def get(self, *_args: object) -> str:
        """Return stored text content."""
        return self.text_value

    def invoke(self) -> None:
        """Invoke command callback when button is enabled."""
        if self._command is not None and self.state != "disabled":
            self._command()


class _FakeRoot:
    """No-op root window stand-in when no X display server exists."""

    def withdraw(self) -> None:
        """No-op withdraw."""

    def update_idletasks(self) -> None:
        """No-op idle task flush."""

    def destroy(self) -> None:
        """No-op teardown."""


def _install_fake_tk(monkeypatch: pytest.MonkeyPatch) -> _FakeRoot:
    """Patch clinical view module widgets for display-less CI execution."""
    fake_tk = SimpleNamespace(
        StringVar=_FakeVar,
        Text=_FakeWidget,
        Listbox=_FakeWidget,
        Entry=_FakeWidget,
    )
    fake_ttk = SimpleNamespace(
        Frame=_FakeWidget,
        Label=_FakeWidget,
        Button=_FakeWidget,
        Entry=_FakeWidget,
    )
    monkeypatch.setattr(real_ttk.Frame, "__init__", lambda _self, _master=None, **_kw: None)
    monkeypatch.setattr(clinical_views, "tk", fake_tk)
    monkeypatch.setattr(clinical_views, "ttk", fake_ttk)
    return _FakeRoot()


def _exercise_clinical_view(root: object) -> None:
    """Run formatting and complete ``ClinicalViewFrame`` render and callback checks."""
    item = PrescriptionItem(
        medication=Medication(name="Amoxicillin", strength="500 mg"),
        dose="1 capsule",
        route="oral",
        frequency="tid",
        duration="7d",
    )
    assert "1. Amoxicillin 500 mg" in format_prescription_line(0, item)
    assert format_corrections_text(None) == "No entry selected."
    entry = ClinicalEntry(
        id=ENTRY_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        consultation_id=CONS_ID,
        author_id=DOCTOR_ID,
        kind="consultation_note",
        content="Original text",
        recorded_at=T0,
    )
    amendment = ClinicalAmendment(
        id=uuid4(),
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        entry_id=ENTRY_ID,
        author_id=DOCTOR_ID,
        reason="Correction reason",
        replacement_content="Updated text",
        recorded_at=T0,
    )
    formatted = format_corrections_text(EntryHistory(original=entry, amendments=(amendment,)))
    assert "ORIGINAL [consultation_note]" in formatted and "CORRECTION #1" in formatted
    svc = ServiceSnapshot(
        service_id=SVC_ID,
        description="Consult",
        unit_price=Money(amount=Decimal("1000.00"), currency="DZD"),
    )
    assert format_service_line(svc) == "Consult - 1000.00 DZD"

    recorded: list[tuple[str, object]] = []
    master = cast("tk.Misc", root)
    frame = ClinicalViewFrame(
        master,
        on_save_note=lambda text: recorded.append(("save", text)),
        on_finalize=lambda: recorded.append(("finalize", None)),
        on_reload=lambda: recorded.append(("reload", None)),
        on_issue_prescription=lambda: recorded.append(("rx", None)),
        on_amend=lambda r, rep: recorded.append(("amend", (r, rep))),
    )
    frame.render(ClinicalViewState())
    draft_view = ConsultationView(
        consultation_id=CONS_ID,
        appointment_id=APPT_ID,
        note="Draft text",
        status=ConsultationStatus.DRAFT,
        version=0,
    )
    frame.render(
        ClinicalViewState(
            consultation=draft_view,
            local_note="Draft text",
            prescription_items=(item,),
            entry_history=EntryHistory(original=entry, amendments=(amendment,)),
            services=(svc,),
            stale_conflict=False,
        )
    )
    frame.save_btn.invoke()
    frame.finalize_btn.invoke()
    frame.render(
        ClinicalViewState(
            consultation=draft_view,
            local_note="Draft text",
            prescription_items=(item,),
            entry_history=EntryHistory(original=entry, amendments=(amendment,)),
            services=(svc,),
            stale_conflict=True,
            history=Page(
                items=(
                    ClinicalEntrySummary(
                        entry_id=ENTRY_ID,
                        patient_id=PATIENT_ID,
                        kind="consultation_note",
                        author_id=DOCTOR_ID,
                        recorded_at=T0,
                        amended=True,
                    ),
                ),
                next_cursor=None,
            ),
            last_receipt=CommandReceipt(
                key=uuid4(),
                operation="ClinicalWorkflow.start",
                resource_id=CONS_ID,
                resource_version=0,
                committed_at=T0,
            ),
        )
    )
    assert "Stale version" in frame.conflict_var.get()
    frame.reload_btn.invoke()
    frame.issue_rx_btn.invoke()
    frame.reason_var.set("Dosage fix")
    frame.replacement_text.insert(0, "Replaced line")
    frame.amend_btn.invoke()
    empty_frame = ClinicalViewFrame(master)
    for btn in (
        empty_frame.save_btn,
        empty_frame.finalize_btn,
        empty_frame.reload_btn,
        empty_frame.issue_rx_btn,
        empty_frame.amend_btn,
    ):
        btn.invoke()
    assert len(recorded) == 5


def test_tkinter_clinical_view_rendering_and_callbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise ``ClinicalViewFrame`` with real Tk when available or fake Tk headlessly."""
    root: tk.Tk | _FakeRoot
    try:
        root = tk.Tk()
        root.withdraw()
    except tk.TclError:
        root = _install_fake_tk(monkeypatch)
    try:
        _exercise_clinical_view(root)
        root.update_idletasks()
    finally:
        root.destroy()
        del root
        gc.collect()


def test_clinical_view_headless_toolkit_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify the fake Tkinter harness itself passes on platforms that also have X11."""
    fake_root = _install_fake_tk(monkeypatch)
    fake_root.withdraw()
    try:
        _exercise_clinical_view(fake_root)
        fake_root.update_idletasks()
    finally:
        fake_root.destroy()
        del fake_root
        gc.collect()


def test_release_tk_variables_with_fake_interp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise ``release_tk_variables`` on headless platforms without a real Tk display."""
    deleted: list[str] = []
    unset: list[str] = []

    class _FakeVar:
        """Minimal stand-in mimicking ``tkinter.Variable`` internal layout."""

        def __init__(self, name: str, exists: str) -> None:
            """Bind fake Tcl variable attributes."""
            self._name = name
            self._tclCommands: list[str] | None = ["cmd1"]
            self._tk: object = SimpleNamespace(
                getboolean=lambda raw: raw == "1",
                call=lambda *_a: exists,
                globalunsetvar=unset.append,
                deletecommand=deleted.append,
            )

    monkeypatch.setattr(clinical_views, "tk", SimpleNamespace(Variable=_FakeVar))
    v_exists, v_missing = _FakeVar("VAR_1", "1"), _FakeVar("VAR_2", "0")
    clinical_views.release_tk_variables(v_exists, v_missing, "ignored")
    assert unset == ["VAR_1"] and deleted == ["cmd1", "cmd1"]
    assert v_exists._tk is None and v_missing._tclCommands is None
    monkeypatch.setattr(clinical_views, "tk", SimpleNamespace())
    clinical_views.release_tk_variables(v_exists)


def test_headless_actions_and_layout_guards() -> None:
    """Exercise clinical action helpers and layout branches without a display server."""
    child = SimpleNamespace(master=None, children={})
    root_node = SimpleNamespace(children={"c": child})
    child.master = root_node
    break_widget_cycles(collect_widget_nodes(root_node), root_node)
    assert child.master is None and root_node.children == {}

    draft = ConsultationView(
        consultation_id=CONS_ID,
        appointment_id=APPT_ID,
        note="saved",
        status=ConsultationStatus.DRAFT,
        version=1,
    )
    presenter = ClinicalPresenter(client=ClinicalApiClient(_FakeTransport()), view=_ViewSpy())
    note_w = SimpleNamespace(
        get=lambda *_a: "edited",
        index=lambda _m: "1.3",
        mark_set=lambda *_a: None,
        focus_set=lambda: None,
        bind=lambda *_a: None,
        after_idle=lambda _fn: "timer-1",
    )
    binds: dict[str, object] = {}
    note_w.bind = lambda seq, fn: binds.__setitem__(seq, fn)
    w_stub = SimpleNamespace(
        root=SimpleNamespace(
            focus_get=lambda: note_w,
            bind=lambda *_a: None,
            grid=lambda **_k: None,
            rowconfigure=lambda *_a, **_k: None,
        ),
        view_frame=SimpleNamespace(
            note_text=note_w,
            render=lambda _s: None,
            save_btn=SimpleNamespace(focus_set=lambda: None),
            reason_var=SimpleNamespace(set=lambda _v: None),
            replacement_text=SimpleNamespace(configure=lambda **_k: None, delete=lambda *_a: None),
        ),
        left_pane=SimpleNamespace(grid_configure=lambda **_k: None),
        side_pane=SimpleNamespace(grid_configure=lambda **_k: None),
        filter_entry=SimpleNamespace(bind=lambda *_a: None),
        rx_vars={},
        rx_error_var=SimpleNamespace(set=lambda _v: None),
        filter_var=SimpleNamespace(set=lambda _v: None),
        history_list=SimpleNamespace(delete=lambda *_a: None),
        services_list=SimpleNamespace(delete=lambda *_a: None),
        conflict_snapshot=SimpleNamespace(configure=lambda **_k: None, delete=lambda *_a: None),
        stacked=False,
        _timers=[],
        set_status=lambda *_a: None,
        clear_all=lambda _s: None,
    )
    ClinicalWidgets.set_responsive_width(cast("ClinicalWidgets", w_stub), 1200)
    ClinicalWidgets.set_responsive_width(cast("ClinicalWidgets", w_stub), 800)
    ClinicalWidgets.set_responsive_width(cast("ClinicalWidgets", w_stub), 1200)
    dirty_s = ClinicalViewState(
        patient_id=PATIENT_ID,
        appointment_id=APPT_ID,
        consultation=draft,
        local_note="edited",
        dirty=True,
    )
    ClinicalWidgets.render_preserving_cursor(cast("ClinicalWidgets", w_stub), dirty_s)
    ClinicalWidgets.bind_shortcuts(
        cast("ClinicalWidgets", w_stub),
        on_ctrl_f=lambda _e: "b",
        on_escape=lambda _e: "b",
        on_configure=lambda _e: None,
        on_note_edited=lambda: None,
    )
    cast("Callable[[], None]", binds["<<Paste>>"])()
    assert w_stub._timers == ["timer-1"]

    syncs: list[object] = []
    sel = cast(
        "SelectionLike",
        SimpleNamespace(
            patient_id=PATIENT_ID,
            appointment_id=None,
            consultation_id=CONS_ID,
            service_ids=(),
            invoice_id=None,
        ),
    )
    dispatch_selection_load(
        cast("ClinicalWidgets", w_stub),
        presenter,
        sel,
        submit_read=lambda *_a, **_k: None,
        sync_view=syncs.append,
    )
    assert syncs == [("clinical.ui.context_mismatch", "CONTEXT_MISMATCH")]
    save_visit_draft(
        cast("ClinicalWidgets", w_stub),
        presenter,
        "n",
        lambda _n: syncs.append("s"),
        lambda *_a: None,
    )
    presenter.state = dirty_s
    save_visit_draft(
        cast("ClinicalWidgets", w_stub), presenter, "  ", lambda _n: None, lambda *_a: None
    )
    confirm_and_finalize(
        cast("ClinicalWidgets", w_stub),
        presenter,
        lambda _t, _m: True,
        epoch=1,
        visit_token=1,
        is_current_context=lambda: True,
        refresh_chrome=lambda: None,
        run_write=lambda *_a: None,
    )
    presenter.state = replace(dirty_s, dirty=False)
    note_w.get = lambda *_a: "saved"
    confirm_and_finalize(
        cast("ClinicalWidgets", w_stub),
        presenter,
        lambda _t, _m: False,
        epoch=1,
        visit_token=1,
        is_current_context=lambda: True,
        refresh_chrome=lambda: None,
        run_write=lambda *_a: None,
    )
    confirm_and_finalize(
        cast("ClinicalWidgets", w_stub),
        presenter,
        lambda _t, _m: True,
        epoch=1,
        visit_token=1,
        is_current_context=lambda: False,
        refresh_chrome=lambda: None,
        run_write=lambda *_a: None,
    )
    issue_prescription_action(
        cast("ClinicalWidgets", w_stub), presenter, lambda _t, _m: True, lambda *_a: None
    )
    presenter.state = ClinicalViewState()
    refresh_workspace(
        cast("ClinicalWidgets", w_stub),
        presenter,
        None,
        lambda *_a, **_k: None,
        is_active=lambda: True,
    )
