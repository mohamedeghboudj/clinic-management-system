"""Tkinter layout view for assigned clinical consultations, prescriptions and amendments."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from contextlib import suppress
from decimal import Decimal
from tkinter import ttk

from clinic_management.application.contracts.visit import EntryHistory, ServiceSnapshot
from clinic_management.desktop.presenters.clinical import ClinicalViewState
from clinic_management.domain.clinical.prescription import PrescriptionItem


def _unset_tk_var(var: object) -> None:
    """Safely unset one Tcl variable and clear its interpreter link on the Tk thread."""
    state = vars(var)
    interp, name = state.get("_tk"), state.get("_name")
    if interp is not None and isinstance(name, str):
        with suppress(Exception):
            if interp.getboolean(interp.call("info", "exists", name)):
                interp.globalunsetvar(name)
            for cmd in state.get("_tclCommands") or ():
                interp.deletecommand(cmd)
    state["_tclCommands"] = None
    state["_tk"] = None


def release_tk_variables(*variables: object) -> None:
    """Unset owned Tcl variables on the Tk thread so worker-thread GC never touches Tcl."""
    var_cls = getattr(tk, "Variable", None)
    if not isinstance(var_cls, type):
        return
    for var in variables:
        if isinstance(var, var_cls):
            _unset_tk_var(var)


def format_prescription_line(index: int, item: PrescriptionItem) -> str:
    """Format an ordered prescription item safely for display in the listbox."""
    strength = f" {item.medication.strength}" if item.medication.strength else ""
    return (
        f"{index + 1}. {item.medication.name}{strength} | "
        f"{item.dose} {item.route} {item.frequency} ({item.duration})"
    )


def format_corrections_text(entry_history: EntryHistory | None) -> str:
    """Format the original entry alongside its append-only corrections in chronological order."""
    if entry_history is None:
        return "No entry selected."
    ts = entry_history.original.recorded_at.isoformat()
    lines = [
        f"ORIGINAL [{entry_history.original.kind}] @ {ts}:",
        entry_history.original.content,
    ]
    for idx, amendment in enumerate(entry_history.amendments, start=1):
        lines.extend(
            [
                "",
                f"CORRECTION #{idx} @ {amendment.recorded_at.isoformat()}",
                f"Reason: {amendment.reason}",
                f"Replacement: {amendment.replacement_content}",
            ]
        )
    return "\n".join(lines)


def format_service_line(service: ServiceSnapshot) -> str:
    """Format a billing-safe service description and DZD price for read-only reference."""
    amount = service.unit_price.amount.quantize(Decimal("0.01"))
    return f"{service.description} - {amount} {service.unit_price.currency}"


class ClinicalViewFrame(ttk.Frame):
    """Layout widget implementing ``ClinicalViewPort`` with zero business logic."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_save_note: Callable[[str], None] | None = None,
        on_finalize: Callable[[], None] | None = None,
        on_reload: Callable[[], None] | None = None,
        on_issue_prescription: Callable[[], None] | None = None,
        on_amend: Callable[[str, str], None] | None = None,
    ) -> None:
        """Construct clinical editor, prescription list, corrections and service widgets."""
        super().__init__(master, padding=8)
        self._on_save_note = on_save_note
        self._on_finalize = on_finalize
        self._on_reload = on_reload
        self._on_issue_prescription = on_issue_prescription
        self._on_amend = on_amend

        self.status_var = tk.StringVar(value="Idle")
        self.conflict_var = tk.StringVar(value="")
        self.meta_var = tk.StringVar(value="No consultation loaded")
        self.reason_var = tk.StringVar(value="")

        ttk.Label(self, textvariable=self.meta_var).pack(anchor="w")
        ttk.Label(self, textvariable=self.status_var).pack(anchor="w")
        ttk.Label(self, textvariable=self.conflict_var).pack(anchor="w")

        self.note_text = tk.Text(self, height=6, width=64)
        self.note_text.pack(fill="x", pady=4)

        btn_row = ttk.Frame(self)
        btn_row.pack(fill="x", pady=2)
        self.save_btn = ttk.Button(btn_row, text="Save Draft", command=self._handle_save)
        self.save_btn.pack(side="left", padx=2)
        self.finalize_btn = ttk.Button(btn_row, text="Finalize", command=self._handle_finalize)
        self.finalize_btn.pack(side="left", padx=2)
        self.reload_btn = ttk.Button(btn_row, text="Reload", command=self._handle_reload)
        self.reload_btn.pack(side="left", padx=2)

        ttk.Label(self, text="Ordered Prescription Items").pack(anchor="w", pady=(6, 0))
        self.rx_list = tk.Listbox(self, height=4, width=64)
        self.rx_list.pack(fill="x")
        self.issue_rx_btn = ttk.Button(
            self, text="Issue Prescription", command=self._handle_issue_rx
        )
        self.issue_rx_btn.pack(anchor="w", pady=2)

        ttk.Label(self, text="Entry Corrections & Amendments").pack(anchor="w", pady=(6, 0))
        self.corrections_text = tk.Text(self, height=5, width=64, state="disabled")
        self.corrections_text.pack(fill="x")

        amend_row = ttk.Frame(self)
        amend_row.pack(fill="x", pady=2)
        ttk.Entry(amend_row, textvariable=self.reason_var, width=28).pack(side="left", padx=2)
        self.replacement_text = tk.Entry(amend_row, width=32)
        self.replacement_text.pack(side="left", padx=2)
        self.amend_btn = ttk.Button(amend_row, text="Append Amendment", command=self._handle_amend)
        self.amend_btn.pack(side="left", padx=2)

        ttk.Label(self, text="Active Clinical Services").pack(anchor="w", pady=(6, 0))
        self.services_list = tk.Listbox(self, height=3, width=64)
        self.services_list.pack(fill="x")

    def _handle_save(self) -> None:
        """Forward edited note content to the presenter callback."""
        if self._on_save_note is not None:
            self._on_save_note(self.note_text.get("1.0", "end-1c"))

    def _handle_finalize(self) -> None:
        """Trigger finalization callback."""
        if self._on_finalize is not None:
            self._on_finalize()

    def _handle_reload(self) -> None:
        """Trigger authoritative server reload callback."""
        if self._on_reload is not None:
            self._on_reload()

    def _handle_issue_rx(self) -> None:
        """Trigger prescription issuance callback."""
        if self._on_issue_prescription is not None:
            self._on_issue_prescription()

    def _handle_amend(self) -> None:
        """Forward amendment reason and replacement text to the presenter callback."""
        if self._on_amend is not None:
            self._on_amend(self.reason_var.get(), self.replacement_text.get())

    def destroy(self) -> None:
        """Detach callbacks and Tcl variables on the Tk thread before destroying widgets."""
        self._on_save_note = None
        self._on_finalize = None
        self._on_reload = None
        self._on_issue_prescription = None
        self._on_amend = None
        release_tk_variables(self.status_var, self.conflict_var, self.meta_var, self.reason_var)
        super().destroy()

    def render(self, state: ClinicalViewState) -> None:
        """Update all visible desktop widgets from an immutable ``ClinicalViewState``."""
        cons = state.consultation
        if cons is None:
            self.meta_var.set("No consultation loaded")
        else:
            self.meta_var.set(f"Consultation {cons.status.value} (v{cons.version})")
        self.status_var.set(state.status_key or state.error_code or "Ready")
        self.conflict_var.set(
            "Stale version detected: reload before saving." if state.stale_conflict else ""
        )
        self.note_text.configure(state="normal")
        self.note_text.delete("1.0", "end")
        self.note_text.insert("1.0", state.local_note)
        if not state.note_editable:
            self.note_text.configure(state="disabled")
        edit_state = "normal" if state.note_editable else "disabled"
        self.save_btn.configure(state=edit_state)
        self.finalize_btn.configure(state=edit_state)

        self.rx_list.delete(0, "end")
        for idx, item in enumerate(state.prescription_items):
            self.rx_list.insert("end", format_prescription_line(idx, item))

        self.corrections_text.configure(state="normal")
        self.corrections_text.delete("1.0", "end")
        self.corrections_text.insert("1.0", format_corrections_text(state.entry_history))
        self.corrections_text.configure(state="disabled")

        self.services_list.delete(0, "end")
        for service in state.services:
            self.services_list.insert("end", format_service_line(service))
