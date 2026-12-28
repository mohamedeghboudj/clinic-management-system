"""Tk/ttk layout builder for ``ClinicalPanel`` with responsive grid and accessibility."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass, field
from tkinter import ttk
from typing import Literal
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.visit import ServiceSnapshot
from clinic_management.desktop.panels._clinical_dispatch import release_widget_tree
from clinic_management.desktop.panels._clinical_helpers import (
    BASE_UNIT,
    PANEL_PADDING,
    PrescriptionFormValues,
    configure_amend_and_conflict_controls,
    configure_clinical_styles,
    configure_rx_controls,
    describe_clinical_state,
    filter_clinical_side_lists,
    status_style_name,
)
from clinic_management.desktop.presenters.clinical import ClinicalViewState
from clinic_management.desktop.views.clinical import (
    ClinicalViewFrame,
    release_tk_variables,
)
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.shared.errors import ValidationError


@dataclass(frozen=True, slots=True)
class LayoutCallbacks:
    """Widget callbacks wired by ``ClinicalPanel`` onto the UI layout."""

    on_start_visit: Callable[[], None]
    on_save_note: Callable[[str], None]
    on_finalize: Callable[[], None]
    on_reload: Callable[[], None]
    on_compare_conflict: Callable[[], None]
    on_add_rx: Callable[[], None]
    on_remove_rx: Callable[[], None]
    on_move_rx_up: Callable[[], None]
    on_move_rx_down: Callable[[], None]
    on_issue_rx: Callable[[], None]
    on_amend: Callable[[str, str], None]
    on_open_entry: Callable[[], None]
    on_filter_changed: Callable[[], None]
    on_clear_filter: Callable[[], None]
    on_confirm_services: Callable[[], None]
    on_note_edited: Callable[[], None]


@dataclass
class ClinicalWidgets:
    """Container holding all mounted widgets and variables for ``ClinicalPanel``."""

    root: ttk.Frame
    context_var: tk.StringVar
    status_var: tk.StringVar
    refreshed_var: tk.StringVar
    status_label: ttk.Label
    left_pane: ttk.Frame
    side_pane: ttk.Frame
    view_frame: ClinicalViewFrame
    start_btn: ttk.Button
    compare_btn: ttk.Button
    conflict_snapshot: tk.Text
    rx_entries: dict[str, ttk.Entry]
    rx_vars: dict[str, tk.StringVar]
    rx_error_var: tk.StringVar
    add_rx_btn: ttk.Button
    remove_rx_btn: ttk.Button
    up_rx_btn: ttk.Button
    down_rx_btn: ttk.Button
    filter_var: tk.StringVar
    filter_entry: ttk.Entry
    history_list: tk.Listbox
    open_entry_btn: ttk.Button
    services_list: tk.Listbox
    confirm_services_btn: ttk.Button
    stacked: bool = False
    _timers: list[str] = field(default_factory=list)

    def set_status(self, text: str, kind: str) -> None:
        """Update the single consolidated status banner without stacking widgets."""
        self.status_var.set(text)
        mapped = kind if kind in {"info", "success", "warning", "error"} else "info"
        style_name = status_style_name(mapped)  # type: ignore[arg-type]
        self.status_label.configure(style=style_name)

    def read_rx_form(self) -> PrescriptionFormValues:
        """Capture current prescription builder field inputs on the Tk thread."""
        return PrescriptionFormValues(**{key: var.get() for key, var in self.rx_vars.items()})

    def clear_rx_form(self) -> None:
        """Clear prescription inputs after adding a valid line item."""
        for var in self.rx_vars.values():
            var.set("")
        self.rx_error_var.set("")

    def render_preserving_cursor(self, state: ClinicalViewState) -> None:
        """Render ``ClinicalViewFrame`` while preserving active typing cursor."""
        note_widget = self.view_frame.note_text
        try:
            focused = self.root.focus_get() is note_widget
        except tk.TclError:
            focused = False
        if focused and state.dirty and state.note_editable:
            cursor_pos = note_widget.index("insert")
            self.view_frame.render(state)
            note_widget.mark_set("insert", cursor_pos)
            return
        self.view_frame.render(state)

    def apply_chrome(
        self,
        state: ClinicalViewState,
        *,
        command_in_flight: bool,
        selected_history_id: UUID | None,
    ) -> None:
        """Update context banner, status banner, conflict snapshot and button states."""
        patient_txt = str(state.patient_id) if state.patient_id else "none"
        appt_txt = str(state.appointment_id) if state.appointment_id else "none"
        cons = state.consultation
        cons_txt = f"{cons.status.value} v{cons.version}" if cons else "unstarted"
        self.context_var.set(f"Patient: {patient_txt} | Appointment: {appt_txt} | Note: {cons_txt}")
        if state.last_refreshed_at is not None:
            self.refreshed_var.set(
                f"Last confirmed: {state.last_refreshed_at.strftime('%H:%M:%S UTC')}"
            )
        else:
            self.refreshed_var.set("Last confirmed: never")
        display = describe_clinical_state(state)
        self.set_status(display.text, display.kind)

        self.conflict_snapshot.configure(state="normal")
        self.conflict_snapshot.delete("1.0", "end")
        if state.server_note_snapshot is not None:
            self.conflict_snapshot.insert("1.0", state.server_note_snapshot)
        self.conflict_snapshot.configure(state="disabled")
        self.set_write_controls(
            state, enabled=not command_in_flight, selected_history_id=selected_history_id
        )

    def set_write_controls(
        self,
        state: ClinicalViewState,
        *,
        enabled: bool,
        selected_history_id: UUID | None,
    ) -> None:
        """Enable or disable write controls per authorization, state and pending flag."""
        blocked = (bool(state.error_code) and not state.stale_conflict) or state.loading
        cons = state.consultation
        can_start = (
            enabled
            and not blocked
            and cons is None
            and state.appointment_id is not None
            and state.patient_id is not None
        )
        self.start_btn.configure(state="normal" if can_start else "disabled")
        can_edit = enabled and state.note_editable
        note_state: Literal["normal", "disabled"] = (
            "normal" if (can_start or state.note_editable) else "disabled"
        )
        self.view_frame.note_text.configure(state=note_state)
        self.view_frame.save_btn.configure(state="normal" if can_edit else "disabled")
        unsaved = state.dirty or (cons is not None and state.local_note != cons.note)
        can_finalize = enabled and state.note_editable and not unsaved
        self.view_frame.finalize_btn.configure(state="normal" if can_finalize else "disabled")
        configure_rx_controls(
            can_edit=enabled and not blocked and cons is not None,
            item_count=len(state.prescription_items),
            entries=self.rx_entries,
            add_btn=self.add_rx_btn,
            remove_btn=self.remove_rx_btn,
            up_btn=self.up_rx_btn,
            down_btn=self.down_rx_btn,
            issue_btn=self.view_frame.issue_rx_btn,
        )
        configure_amend_and_conflict_controls(
            state,
            enabled=enabled,
            blocked=blocked,
            selected_history_id=selected_history_id,
            amend_btn=self.view_frame.amend_btn,
            replacement_entry=self.view_frame.replacement_text,
            compare_btn=self.compare_btn,
        )
        is_final = cons is not None and cons.status is ConsultationStatus.FINAL
        can_handoff = enabled and not blocked and is_final
        self.confirm_services_btn.configure(state="normal" if can_handoff else "disabled")

    def filter_lists(
        self, state: ClinicalViewState
    ) -> tuple[tuple[ClinicalEntrySummary, ...], tuple[ServiceSnapshot, ...]]:
        """Filter patient history and active services without mutating clinical notes."""
        query = self.filter_var.get().strip().lower()
        return filter_clinical_side_lists(state, query, self.history_list, self.services_list)

    def clear_forms(self) -> None:
        """Clear transient correction, prescription and conflict form inputs."""
        self.view_frame.reason_var.set("")
        self.view_frame.replacement_text.configure(state="normal")
        self.view_frame.replacement_text.delete(0, "end")
        self.clear_rx_form()
        self.conflict_snapshot.configure(state="normal")
        self.conflict_snapshot.delete("1.0", "end")
        self.conflict_snapshot.configure(state="disabled")

    def clear_all(self, closed_state: ClinicalViewState) -> None:
        """Wipe all sensitive buffers and reset form controls on close or switch."""
        self.view_frame.render(closed_state)
        self.clear_forms()
        self.filter_var.set("")
        self.history_list.delete(0, "end")
        self.services_list.delete(0, "end")

    def validate_start_note(self, note: str) -> None:
        """Ensure initial consultation note is present or focus editor."""
        if not note.strip():
            self.set_status("[! Error] Enter an initial clinical note to start", "error")
            self.view_frame.note_text.focus_set()
            raise ValidationError(code="INVALID_VALUE", message_key="clinical.note.required")

    def set_responsive_width(self, width: int) -> None:
        """Stack secondary lists under the primary note editor at narrow widths."""
        narrow = width < 900
        if narrow == self.stacked:
            return
        self.stacked = narrow
        self.root.rowconfigure(2, weight=1 if narrow else 0)
        if narrow:
            self.left_pane.grid_configure(row=1, column=0, columnspan=2, padx=0)
            self.side_pane.grid_configure(
                row=2, column=0, columnspan=2, padx=0, pady=(BASE_UNIT, 0)
            )
            return
        self.left_pane.grid_configure(row=1, column=0, columnspan=1, padx=(0, BASE_UNIT))
        self.side_pane.grid_configure(row=1, column=1, columnspan=1, padx=(BASE_UNIT, 0), pady=0)

    def bind_shortcuts(
        self,
        *,
        on_ctrl_f: Callable[[object], str],
        on_escape: Callable[[object], str],
        on_configure: Callable[[tk.Event[tk.Misc]], None],
        on_note_edited: Callable[[], None],
    ) -> None:
        """Attach keyboard, clipboard and responsive listeners without Enter submits."""
        self.root.bind("<Control-f>", on_ctrl_f)
        self.root.bind("<Control-F>", on_ctrl_f)
        self.root.bind("<Escape>", on_escape)
        self.root.bind("<Configure>", on_configure)
        self.filter_entry.bind("<Escape>", on_escape)
        note_w = self.view_frame.note_text

        def _defer_sync(_event: object = None) -> None:
            """Synchronize note text after clipboard or mouse edit completes on Tk."""
            after_idle = getattr(note_w, "after_idle", None)
            if callable(after_idle):
                tid = after_idle(on_note_edited)
                if isinstance(tid, str):
                    self._timers.append(tid)
            else:
                on_note_edited()

        for seq in ("<KeyRelease>", "<ButtonRelease-1>", "<FocusOut>", "<<Modified>>"):
            note_w.bind(seq, lambda _e: on_note_edited())
        for seq in ("<<Paste>>", "<<Cut>>"):
            note_w.bind(seq, _defer_sync)
        self.root.grid(row=0, column=0, sticky="nsew")

    def release(self) -> None:
        """Unbind widget listeners, cancel timers and release variable/command cycles."""
        vf = self.view_frame
        buttons: tuple[object, ...] = (
            self.start_btn,
            self.compare_btn,
            self.add_rx_btn,
            self.remove_rx_btn,
            self.up_rx_btn,
            self.down_rx_btn,
            self.open_entry_btn,
            self.confirm_services_btn,
            vf.save_btn,
            vf.finalize_btn,
            vf.reload_btn,
            vf.issue_rx_btn,
            vf.amend_btn,
        )
        release_widget_tree(self._timers, self.root, self.filter_entry, vf.note_text, buttons, vf)
        release_tk_variables(*vars(self).values(), *self.rx_vars.values(), *vars(vf).values())
        self.rx_vars.clear()
        self.rx_entries.clear()


type _RxBuildResult = tuple[
    dict[str, ttk.Entry],
    dict[str, tk.StringVar],
    tk.StringVar,
    ttk.Button,
    ttk.Button,
    ttk.Button,
    ttk.Button,
]


def _build_rx_builder(
    parent: ttk.Frame,
    callbacks: LayoutCallbacks,
    *,
    row: int = 7,
) -> _RxBuildResult:
    """Construct persistent labeled inputs and ordering buttons for prescriptions."""
    box = ttk.LabelFrame(parent, text="Prescription Line Builder", padding=BASE_UNIT)
    box.grid(row=row, column=0, sticky="ew", pady=(BASE_UNIT, 0))
    specs = (
        ("name", "Medication *"),
        ("strength", "Strength (e.g. 500 mg)"),
        ("form", "Form (e.g. capsule)"),
        ("dose", "Dose * (e.g. 1 tab)"),
        ("route", "Route * (e.g. oral)"),
        ("frequency", "Frequency * (e.g. tid)"),
        ("duration", "Duration * (e.g. 7d)"),
        ("instructions", "Instructions"),
    )
    vars_map: dict[str, tk.StringVar] = {}
    entries_map: dict[str, ttk.Entry] = {}
    for idx, (key, label_text) in enumerate(specs):
        row_idx, col_idx = divmod(idx, 4)
        ttk.Label(box, text=label_text).grid(
            row=row_idx * 2, column=col_idx, sticky="w", padx=(0, BASE_UNIT)
        )
        var = tk.StringVar(master=box, value="")
        entry = ttk.Entry(box, textvariable=var, width=15)
        entry.grid(row=row_idx * 2 + 1, column=col_idx, sticky="ew", padx=(0, BASE_UNIT), pady=2)
        box.columnconfigure(col_idx, weight=1)
        vars_map[key], entries_map[key] = var, entry
    err_var = tk.StringVar(master=box, value="")
    ttk.Label(box, textvariable=err_var, style="ClinicalError.TLabel").grid(
        row=4, column=0, columnspan=4, sticky="w", pady=(4, 0)
    )
    btns = ttk.Frame(box)
    btns.grid(row=5, column=0, columnspan=4, sticky="w", pady=(BASE_UNIT, 0))
    add_btn = ttk.Button(btns, text="Add Item", command=callbacks.on_add_rx)
    remove_btn = ttk.Button(btns, text="Remove", command=callbacks.on_remove_rx)
    up_btn = ttk.Button(btns, text="Move Up", command=callbacks.on_move_rx_up)
    down_btn = ttk.Button(btns, text="Move Down", command=callbacks.on_move_rx_down)
    for b_idx, button in enumerate((add_btn, remove_btn, up_btn, down_btn)):
        button.grid(row=0, column=b_idx, padx=(0, BASE_UNIT))
    return entries_map, vars_map, err_var, add_btn, remove_btn, up_btn, down_btn


def _build_side_pane(
    side: ttk.Frame,
    callbacks: LayoutCallbacks,
) -> tuple[tk.StringVar, ttk.Entry, tk.Listbox, ttk.Button, tk.Listbox, ttk.Button]:
    """Construct patient history, Ctrl+F filter and billable service selector."""
    side.columnconfigure(0, weight=1)
    side.rowconfigure(2, weight=1)
    side.rowconfigure(5, weight=1)

    search_row = ttk.Frame(side)
    search_row.grid(row=0, column=0, sticky="ew", pady=(0, BASE_UNIT))
    search_row.columnconfigure(1, weight=1)
    ttk.Label(search_row, text="Filter (Ctrl+F):").grid(row=0, column=0, padx=(0, BASE_UNIT))
    filter_var = tk.StringVar(master=side, value="")
    filter_entry = ttk.Entry(search_row, textvariable=filter_var)
    filter_entry.grid(row=0, column=1, sticky="ew")
    filter_entry.bind("<KeyRelease>", lambda _e: callbacks.on_filter_changed())
    ttk.Button(search_row, text="Clear", command=callbacks.on_clear_filter).grid(
        row=0, column=2, padx=(BASE_UNIT, 0)
    )

    hist_lbl = ttk.Label(side, text="Patient History (no narrative)", style="ClinicalBody.TLabel")
    hist_lbl.grid(row=1, column=0, sticky="w")
    history_list = tk.Listbox(side, height=5, exportselection=False)
    history_list.grid(row=2, column=0, sticky="nsew", pady=(4, BASE_UNIT))
    open_btn = ttk.Button(side, text="Add / View Corrections", command=callbacks.on_open_entry)
    open_btn.grid(row=3, column=0, sticky="w", pady=(0, BASE_UNIT))
    svc_lbl = ttk.Label(
        side, text="Billable Services (distinct IDs only)", style="ClinicalBody.TLabel"
    )
    svc_lbl.grid(row=4, column=0, sticky="w")
    services_list = tk.Listbox(side, height=4, selectmode="multiple", exportselection=False)
    services_list.grid(row=5, column=0, sticky="nsew", pady=(4, BASE_UNIT))
    confirm_cmd = callbacks.on_confirm_services
    confirm_btn = ttk.Button(
        side,
        text="Confirm Services for Billing",
        command=confirm_cmd,
        style="ClinicalPrimary.TButton",
    )
    confirm_btn.grid(row=6, column=0, sticky="w")
    return filter_var, filter_entry, history_list, open_btn, services_list, confirm_btn


def build_clinical_layout(parent: tk.Misc, callbacks: LayoutCallbacks) -> ClinicalWidgets:
    """Build accessible responsive ``ClinicalPanel`` layout using Tk/ttk grid."""
    configure_clinical_styles(parent)
    root = ttk.Frame(parent, padding=PANEL_PADDING, style="Clinical.TFrame")
    root.columnconfigure(0, weight=3)
    root.columnconfigure(1, weight=2)
    root.rowconfigure(1, weight=1)
    header = ttk.Frame(root, style="ClinicalCard.TFrame", padding=BASE_UNIT)
    header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, BASE_UNIT))
    header.columnconfigure(0, weight=1)
    title = ttk.Label(header, text="Clinical Care & Records", style="ClinicalHeading.TLabel")
    title.grid(row=0, column=0, sticky="w")
    context_var = tk.StringVar(master=root, value="No patient or appointment selected")
    refreshed_var = tk.StringVar(master=root, value="Last confirmed: never")
    ctx_lbl = ttk.Label(header, textvariable=context_var, style="ClinicalBody.TLabel")
    ctx_lbl.grid(row=1, column=0, sticky="w")
    ref_lbl = ttk.Label(header, textvariable=refreshed_var, style="ClinicalSecondary.TLabel")
    ref_lbl.grid(row=1, column=1, sticky="e")

    left = ttk.Frame(root, style="ClinicalCard.TFrame", padding=BASE_UNIT)
    left.grid(row=1, column=0, sticky="nsew", padx=(0, BASE_UNIT))
    left.columnconfigure(0, weight=1)
    left.rowconfigure(1, weight=1)

    start_bar = ttk.Frame(left)
    start_bar.grid(row=0, column=0, sticky="ew", pady=(0, BASE_UNIT))
    start_btn = ttk.Button(
        start_bar,
        text="Start Consultation",
        command=callbacks.on_start_visit,
        style="ClinicalPrimary.TButton",
    )
    start_btn.grid(row=0, column=0, padx=(0, BASE_UNIT))
    compare_btn = ttk.Button(
        start_bar, text="Compare Server Note", command=callbacks.on_compare_conflict
    )
    compare_btn.grid(row=0, column=1)

    view_frame = ClinicalViewFrame(
        left,
        on_save_note=callbacks.on_save_note,
        on_finalize=callbacks.on_finalize,
        on_reload=callbacks.on_reload,
        on_issue_prescription=callbacks.on_issue_rx,
        on_amend=callbacks.on_amend,
    )
    view_frame.grid(row=1, column=0, sticky="nsew")
    view_frame.note_text.configure(height=8)
    view_frame.rx_list.configure(height=3)
    view_frame.corrections_text.configure(height=3)
    view_frame.save_btn.configure(style="ClinicalPrimary.TButton")
    view_frame.finalize_btn.configure(text="Finalize Note")
    view_frame.amend_btn.configure(text="Add Correction")

    side = ttk.Frame(root, style="ClinicalCard.TFrame", padding=BASE_UNIT)
    side.grid(row=1, column=1, sticky="nsew", padx=(BASE_UNIT, 0))
    f_var, f_entry, hist_list, open_btn, svc_list, conf_btn = _build_side_pane(side, callbacks)
    rx_entries, rx_vars, rx_err, add_rx, rem_rx, up_rx, down_rx = _build_rx_builder(
        side, callbacks, row=7
    )
    ttk.Label(side, text="Server Conflict Comparison (read-only)").grid(
        row=8, column=0, sticky="w", pady=(BASE_UNIT, 2)
    )
    conflict_snapshot = tk.Text(side, height=2, width=48, state="disabled")
    conflict_snapshot.grid(row=9, column=0, sticky="ew")

    status_var = tk.StringVar(master=root, value="[Idle] Select a patient and appointment")
    status_label = ttk.Label(root, textvariable=status_var, style="ClinicalInfo.TLabel")
    status_label.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(BASE_UNIT, 0))

    return ClinicalWidgets(
        root=root,
        context_var=context_var,
        status_var=status_var,
        refreshed_var=refreshed_var,
        status_label=status_label,
        left_pane=left,
        side_pane=side,
        view_frame=view_frame,
        start_btn=start_btn,
        compare_btn=compare_btn,
        conflict_snapshot=conflict_snapshot,
        rx_entries=rx_entries,
        rx_vars=rx_vars,
        rx_error_var=rx_err,
        add_rx_btn=add_rx,
        remove_rx_btn=rem_rx,
        up_rx_btn=up_rx,
        down_rx_btn=down_rx,
        filter_var=f_var,
        filter_entry=f_entry,
        history_list=hist_list,
        open_entry_btn=open_btn,
        services_list=svc_list,
        confirm_services_btn=conf_btn,
    )
