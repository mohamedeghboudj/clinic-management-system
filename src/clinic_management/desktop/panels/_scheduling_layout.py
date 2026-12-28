"""Tkinter widget layout builder for the Sprint 3 scheduling panel."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from tkinter import ttk
from typing import Protocol
from uuid import UUID

from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.panels._scheduling_helpers import (
    format_appointment_row,
    friendly_error_text,
    parse_clinic_slot,
)
from clinic_management.desktop.presenters.scheduling import ScheduleViewState
from clinic_management.domain.shared.errors import ClinicError, ValidationError
from clinic_management.domain.shared.time_slot import TimeSlot


@dataclass(frozen=True)
class ScheduleCallbacks:
    """UI event callbacks bound by ``SchedulePanel``."""

    on_prev_day: Callable[[], None]
    on_today: Callable[[], None]
    on_next_day: Callable[[], None]
    on_doctor_selected: Callable[[], None]
    on_room_selected: Callable[[], None]
    on_refresh: Callable[[], None]
    on_next_page: Callable[[], None]
    on_row_selected: Callable[[], None]
    on_book: Callable[[], None]
    on_check_in: Callable[[], None]
    on_cancel: Callable[[], None]


@dataclass
class ScheduleWidgets:
    """References to the Tkinter widgets owned by ``SchedulePanel``."""

    view_frame: ttk.Frame
    day_var: tk.StringVar
    doctor_var: tk.StringVar
    room_var: tk.StringVar
    start_var: tk.StringVar
    end_var: tk.StringVar
    reason_var: tk.StringVar
    patient_var: tk.StringVar
    status_var: tk.StringVar
    details_var: tk.StringVar
    doctor_combo: ttk.Combobox
    room_combo: ttk.Combobox
    tree: ttk.Treeview
    book_btn: ttk.Button
    check_in_btn: ttk.Button
    cancel_btn: ttk.Button
    refresh_btn: ttk.Button
    next_page_btn: ttk.Button


def _build_filter_bar(
    frame: ttk.Frame,
    callbacks: ScheduleCallbacks,
    *,
    day_var: tk.StringVar,
    doctor_var: tk.StringVar,
    room_var: tk.StringVar,
) -> tuple[ttk.Combobox, ttk.Combobox, ttk.Button]:
    """Build the top date navigation, doctor/room filters and refresh button."""
    top = ttk.Frame(frame)
    top.grid(row=0, column=0, sticky="ew", pady=(0, 6))
    ttk.Button(top, text="Previous", command=callbacks.on_prev_day).pack(side="left", padx=(0, 4))
    ttk.Button(top, text="Today", command=callbacks.on_today).pack(side="left", padx=(0, 4))
    ttk.Button(top, text="Next", command=callbacks.on_next_day).pack(side="left", padx=(0, 8))
    ttk.Label(top, text="Date:").pack(side="left")
    ttk.Label(top, textvariable=day_var, width=12).pack(side="left", padx=(2, 10))
    ttk.Label(top, text="Doctor:").pack(side="left")
    doctor_combo = ttk.Combobox(top, textvariable=doctor_var, state="readonly", width=24)
    doctor_combo.pack(side="left", padx=(2, 10))
    doctor_combo.bind("<<ComboboxSelected>>", lambda _e: callbacks.on_doctor_selected())
    ttk.Label(top, text="Room:").pack(side="left")
    room_combo = ttk.Combobox(top, textvariable=room_var, state="readonly", width=18)
    room_combo.pack(side="left", padx=(2, 10))
    room_combo.bind("<<ComboboxSelected>>", lambda _e: callbacks.on_room_selected())
    refresh_btn = ttk.Button(top, text="Refresh availability", command=callbacks.on_refresh)
    refresh_btn.pack(side="right")
    return doctor_combo, room_combo, refresh_btn


def _build_action_bar(
    frame: ttk.Frame,
    callbacks: ScheduleCallbacks,
    *,
    patient_var: tk.StringVar,
    start_var: tk.StringVar,
    end_var: tk.StringVar,
    reason_var: tk.StringVar,
) -> tuple[ttk.Button, ttk.Button, ttk.Button]:
    """Build patient context, slot entry and booking/check-in/cancel controls."""
    bar = ttk.Frame(frame)
    bar.grid(row=1, column=0, sticky="ew", pady=(0, 6))
    ttk.Label(bar, textvariable=patient_var).pack(side="left", padx=(0, 12))
    ttk.Label(bar, text="Start (HH:MM):").pack(side="left")
    ttk.Entry(bar, textvariable=start_var, width=7).pack(side="left", padx=(2, 8))
    ttk.Label(bar, text="End (HH:MM):").pack(side="left")
    ttk.Entry(bar, textvariable=end_var, width=7).pack(side="left", padx=(2, 8))
    book_btn = ttk.Button(bar, text="Book", command=callbacks.on_book)
    book_btn.pack(side="left", padx=(4, 4))
    check_in_btn = ttk.Button(bar, text="Check in", command=callbacks.on_check_in)
    check_in_btn.pack(side="left", padx=(0, 8))
    ttk.Label(bar, text="Reason:").pack(side="left")
    ttk.Entry(bar, textvariable=reason_var, width=16).pack(side="left", padx=(2, 4))
    cancel_btn = ttk.Button(bar, text="Cancel", command=callbacks.on_cancel)
    cancel_btn.pack(side="left")
    return book_btn, check_in_btn, cancel_btn


def _build_table_and_footer(
    frame: ttk.Frame,
    callbacks: ScheduleCallbacks,
    *,
    details_var: tk.StringVar,
    status_var: tk.StringVar,
) -> tuple[ttk.Treeview, ttk.Button]:
    """Build the schedule Treeview and details/status/pagination footer."""
    columns = ("start", "end", "room", "patient", "status", "version")
    tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=10)
    for col, heading, width in (
        ("start", "Start", 70),
        ("end", "End", 70),
        ("room", "Room", 120),
        ("patient", "Patient", 140),
        ("status", "Status", 110),
        ("version", "Version", 70),
    ):
        tree.heading(col, text=heading)
        tree.column(col, width=width, anchor="w")
    tree.grid(row=2, column=0, sticky="nsew")
    tree.bind("<<TreeviewSelect>>", lambda _e: callbacks.on_row_selected())

    footer = ttk.Frame(frame)
    footer.grid(row=3, column=0, sticky="ew", pady=(6, 0))
    ttk.Label(footer, textvariable=details_var).pack(side="left")
    next_page_btn = ttk.Button(footer, text="Next page", command=callbacks.on_next_page)
    next_page_btn.pack(side="right", padx=(8, 0))
    ttk.Label(footer, textvariable=status_var).pack(side="right")
    return tree, next_page_btn


def build_schedule_layout(parent: tk.Misc, callbacks: ScheduleCallbacks) -> ScheduleWidgets:
    """Construct the accessible doctor/day scheduling layout inside ``parent``."""
    frame = ttk.Frame(parent, padding=8)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(2, weight=1)

    day_var = tk.StringVar(master=frame, value="")
    doctor_var = tk.StringVar(master=frame, value="")
    room_var = tk.StringVar(master=frame, value="")
    start_var = tk.StringVar(master=frame, value="09:00")
    end_var = tk.StringVar(master=frame, value="09:30")
    reason_var = tk.StringVar(master=frame, value="")
    patient_var = tk.StringVar(master=frame, value="Patient: none selected")
    status_var = tk.StringVar(master=frame, value="Ready")
    details_var = tk.StringVar(master=frame, value="Select an appointment row for details.")

    doctor_combo, room_combo, refresh_btn = _build_filter_bar(
        frame, callbacks, day_var=day_var, doctor_var=doctor_var, room_var=room_var
    )
    book_btn, check_in_btn, cancel_btn = _build_action_bar(
        frame,
        callbacks,
        patient_var=patient_var,
        start_var=start_var,
        end_var=end_var,
        reason_var=reason_var,
    )
    tree, next_page_btn = _build_table_and_footer(
        frame, callbacks, details_var=details_var, status_var=status_var
    )
    return ScheduleWidgets(
        view_frame=frame,
        day_var=day_var,
        doctor_var=doctor_var,
        room_var=room_var,
        start_var=start_var,
        end_var=end_var,
        reason_var=reason_var,
        patient_var=patient_var,
        status_var=status_var,
        details_var=details_var,
        doctor_combo=doctor_combo,
        room_combo=room_combo,
        tree=tree,
        book_btn=book_btn,
        check_in_btn=check_in_btn,
        cancel_btn=cancel_btn,
        refresh_btn=refresh_btn,
        next_page_btn=next_page_btn,
    )


def sync_resource_combos(
    widgets: ScheduleWidgets,
    state: ScheduleViewState,
    *,
    selected_doctor_id: UUID | None,
    selected_room_id: UUID | None,
) -> tuple[dict[str, UUID], dict[str, UUID], dict[UUID, str], UUID | None]:
    """Sync doctor/room comboboxes and return lookup maps plus active room ID."""
    widgets.doctor_var.set("")
    widgets.room_var.set("")
    doctor_ids = {f"{doc.label} [{i}]": doc.id for i, doc in enumerate(state.doctors, 1)}
    widgets.doctor_combo.configure(values=list(doctor_ids))
    for label, doctor_id in doctor_ids.items():
        if doctor_id == selected_doctor_id:
            widgets.doctor_var.set(label)
            break

    room_ids = {room.label: room.id for room in state.rooms}
    room_labels = {room.id: room.label for room in state.rooms}
    widgets.room_combo.configure(values=[room.label for room in state.rooms])
    resolved_room_id = selected_room_id
    if resolved_room_id not in room_labels:
        resolved_room_id = next(iter(room_labels), None)
    for room in state.rooms:
        if room.id == resolved_room_id:
            widgets.room_var.set(room.label)
            break
    return doctor_ids, room_ids, room_labels, resolved_room_id


def sync_appointments_table(
    widgets: ScheduleWidgets,
    state: ScheduleViewState,
    *,
    room_labels: dict[UUID, str],
    timezone_name: str,
) -> dict[str, AppointmentSummary]:
    """Replace Treeview rows with ``state.appointments`` and return row map."""
    widgets.tree.delete(*widgets.tree.get_children())
    rows_by_iid: dict[str, AppointmentSummary] = {}
    for row in state.appointments:
        iid = str(row.appointment_id)
        rows_by_iid[iid] = row
        values = format_appointment_row(
            row,
            room_labels=room_labels,
            timezone_name=timezone_name,
        )
        widgets.tree.insert("", "end", iid=iid, values=values)
    return rows_by_iid


class _PanelActions(Protocol):
    """Subset of ``SchedulePanel`` wired into UI callbacks."""

    widgets: ScheduleWidgets
    clinic_timezone: str
    _day: date
    _selected_doctor_id: UUID | None
    _selected_room_id: UUID | None
    _selected_row: AppointmentSummary | None
    _doctor_ids_by_label: dict[str, UUID]
    _room_ids_by_label: dict[str, UUID]
    _rows_by_iid: dict[str, AppointmentSummary]
    _today: Callable[[], date]

    def load_day(self, doctor_id: UUID, day: date) -> None:
        """Load the schedule for the selected doctor and day."""

    def refresh(self, hint: ChangeHint | None) -> None:
        """Refresh the schedule in response to a change hint or reconnect."""

    def load_next_page(self) -> None:
        """Load the next page of appointments for the active filter."""

    def book_selected(self, slot: TimeSlot) -> None:
        """Book an appointment for the selected patient, doctor, and room."""

    def check_in_selected(self, row: AppointmentSummary) -> None:
        """Check in the selected appointment row."""

    def cancel_selected(self, row: AppointmentSummary, reason: str) -> None:
        """Cancel the selected appointment row with a reason."""


def _cb_set_day(panel: _PanelActions, target_day: date) -> None:
    """Update active date and reload if a doctor is selected."""
    panel._selected_row = None
    if panel._selected_doctor_id is not None:
        panel.load_day(panel._selected_doctor_id, target_day)


def _cb_on_doctor(panel: _PanelActions) -> None:
    """Reload day schedule when doctor selection changes."""
    doctor_id = panel._doctor_ids_by_label.get(panel.widgets.doctor_var.get())
    if doctor_id is not None:
        panel.load_day(doctor_id, panel._day)


def _cb_on_room(panel: _PanelActions) -> None:
    """Record selected room UUID."""
    room_id = panel._room_ids_by_label.get(panel.widgets.room_var.get())
    if room_id is not None:
        panel._selected_room_id = room_id


def _cb_on_row(panel: _PanelActions) -> None:
    """Update selected row and details banner."""
    selected = panel.widgets.tree.selection()
    if not selected:
        panel._selected_row = None
        panel.widgets.details_var.set("")
        return
    row = panel._rows_by_iid.get(selected[0])
    panel._selected_row = row
    if row is not None:
        panel.widgets.check_in_btn.configure(
            text="Open visit" if row.status.value == "CHECKED_IN" else "Check in"
        )
        panel.widgets.details_var.set(
            f"Selected {str(row.appointment_id)[:8]} | {row.status.value} (v{row.version})"
        )


def _cb_on_book(panel: _PanelActions) -> None:
    """Parse clinic-local slot inputs and book."""
    try:
        slot = parse_clinic_slot(
            panel._day,
            panel.widgets.start_var.get(),
            panel.widgets.end_var.get(),
            timezone_name=panel.clinic_timezone,
        )
    except (ValidationError, ClinicError) as exc:
        panel.widgets.status_var.set(friendly_error_text(exc.code, exc.message_key))
        return
    panel.book_selected(slot)


def _cb_on_check_in(panel: _PanelActions) -> None:
    """Check in the selected appointment row."""
    if panel._selected_row is None:
        panel.widgets.status_var.set("Select an appointment row to check in.")
        return
    panel.check_in_selected(panel._selected_row)


def _cb_on_cancel(panel: _PanelActions) -> None:
    """Cancel the selected appointment row."""
    if panel._selected_row is None:
        panel.widgets.status_var.set("Select an appointment row to cancel.")
        return
    panel.cancel_selected(panel._selected_row, panel.widgets.reason_var.get())


def build_schedule_callbacks(panel: _PanelActions) -> ScheduleCallbacks:
    """Bind Tkinter widget events to ``SchedulePanel`` actions."""
    return ScheduleCallbacks(
        on_prev_day=lambda: _cb_set_day(panel, panel._day - timedelta(days=1)),
        on_today=lambda: _cb_set_day(panel, panel._today()),
        on_next_day=lambda: _cb_set_day(panel, panel._day + timedelta(days=1)),
        on_doctor_selected=lambda: _cb_on_doctor(panel),
        on_room_selected=lambda: _cb_on_room(panel),
        on_refresh=lambda: panel.refresh(None),
        on_next_page=panel.load_next_page,
        on_row_selected=lambda: _cb_on_row(panel),
        on_book=lambda: _cb_on_book(panel),
        on_check_in=lambda: _cb_on_check_in(panel),
        on_cancel=lambda: _cb_on_cancel(panel),
    )
