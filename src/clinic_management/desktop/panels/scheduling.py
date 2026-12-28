"""Sprint 3 interactive scheduling panel implementing M1's ``Panel`` contract."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime
from functools import partial
from uuid import UUID
from zoneinfo import ZoneInfo

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.clients.references import ReferenceClient
from clinic_management.desktop.clients.scheduling import SchedulingClient
from clinic_management.desktop.contracts import Host, Selection
from clinic_management.desktop.panels._scheduling_helpers import (
    ConfirmCallback,
    build_selection_from_row,
    default_confirm,
    friendly_error_text,
)
from clinic_management.desktop.panels._scheduling_layout import (
    ScheduleWidgets,
    build_schedule_callbacks,
    build_schedule_layout,
    sync_appointments_table,
    sync_resource_combos,
)
from clinic_management.desktop.presenters.scheduling import (
    SchedulePresenter,
    ScheduleViewState,
)
from clinic_management.domain.access.enums import Role
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.time_slot import TimeSlot


class SchedulePanel:
    """Interactive doctor/day schedule panel with room selection, booking and check-in."""

    def __init__(
        self,
        parent: tk.Misc,
        host: Host,
        *,
        clinic_timezone: str = "Africa/Algiers",
        confirm: ConfirmCallback | None = None,
        today_fn: Callable[[], date] | None = None,
    ) -> None:
        """Construct widgets, presenter and generation-guarded job tracking."""
        self.host = host
        self.epoch = host.session.epoch
        self.clinic_id = host.session.principal.clinic_id
        self.clinic_timezone = clinic_timezone
        self.closed = False
        self._today = today_fn or (lambda: datetime.now(ZoneInfo(clinic_timezone)).date())
        self._day: date = self._today()
        self._patient_id: UUID | None = None
        self._selected_doctor_id: UUID | None = None
        self._selected_room_id: UUID | None = None
        self._selected_row: AppointmentSummary | None = None
        self._state = ScheduleViewState(selected_day=self._day)
        self._search_gen = 0
        self._initialized = False
        self._command_in_flight = False
        self._cancel: Callable[[], None] | None = None
        self._writer = Role.SECRETARY in host.session.principal.roles
        self._doctor = Role.DOCTOR in host.session.principal.roles
        self._denied = False
        self._deferred_refresh = False
        self._doctor_ids_by_label: dict[str, UUID] = {}
        self._room_ids_by_label: dict[str, UUID] = {}
        self._room_labels_by_id: dict[UUID, str] = {}
        self._rows_by_iid: dict[str, AppointmentSummary] = {}

        self._client = SchedulingClient(transport=host.session.client)
        callbacks = build_schedule_callbacks(self)
        self.widgets: ScheduleWidgets = build_schedule_layout(parent, callbacks)
        self.view_frame = self.widgets.view_frame
        self._confirm: ConfirmCallback = confirm or partial(default_confirm, self.view_frame)
        self.widgets.day_var.set(self._day.isoformat())
        self._set_busy(False)

    def _is_active(self) -> bool:
        """Return whether this panel still belongs to the live session epoch."""
        return not self.closed and self.host.session.epoch == self.epoch

    def show(self, value: Selection) -> None:
        """Present active selection context and trigger initial day load once."""
        if not self._is_active():
            return
        if value.patient_id != self._patient_id and self._command_in_flight:
            self._search_gen += 1
            self._set_busy(False)
            self._deferred_refresh = False
            self._initialized = False
        self._patient_id = value.patient_id
        self.widgets.patient_var.set(
            f"Patient: {str(value.patient_id)[:8]}"
            if value.patient_id is not None
            else "Patient: none selected"
        )
        if not self._initialized:
            self._initialized = True
            self._submit_initial_load(self._day)

    def refresh(self, hint: ChangeHint | None) -> None:
        """Refresh the current filter, postponing hints until the active command finishes."""
        if not self._is_active():
            return
        if self._command_in_flight:
            self._deferred_refresh = True
        elif hint is None or self._denied:
            self._submit_initial_load(self._day)
        else:
            self._load(lambda presenter: presenter.handle_change_hint(hint))

    def load_day(self, doctor_id: UUID, day: date) -> None:
        """Discard stale rows immediately before changing the schedule filter."""
        if not self._is_active() or self._command_in_flight:
            return
        self._day = day
        self._selected_doctor_id = doctor_id
        self.render(
            replace(
                self._state,
                selected_day=day,
                selected_doctor_id=doctor_id,
                appointments=(),
                next_cursor=None,
                busy=True,
            )
        )
        self._load(lambda presenter: presenter.refresh_schedule(doctor_id=doctor_id, day=day))

    def load_next_page(self) -> None:
        """Use only a cursor belonging to the visible schedule."""
        state = self._state
        cursor, doctor, day = state.next_cursor, self._selected_doctor_id, self._day
        if not cursor or doctor is None:
            return

        async def page() -> ScheduleViewState:
            """Preserve the resources belonging to this request."""
            result = await self._client.schedule(
                doctor_id=doctor, day=day, page=PageRequest(limit=25, cursor=cursor)
            )
            return replace(state, appointments=result.items, next_cursor=result.next_cursor)

        self._submit(page, self.render)

    def _load(
        self,
        task: Callable[[SchedulePresenter], Awaitable[ScheduleViewState]],
        *,
        message: str = "",
        check_in: AppointmentSummary | None = None,
    ) -> None:
        """Use an isolated presenter so late jobs cannot mutate the newest cached state."""
        presenter = SchedulePresenter(
            self._client, on_state=lambda _: None, initial_state=self._state
        )

        def deliver(state: ScheduleViewState) -> None:
            """Commit exactly one result to Tk and publish only a confirmed check-in."""
            self.render(state)
            if (
                check_in
                and not state.error_code
                and state.last_receipt
                and state.last_receipt.resource_id == check_in.appointment_id
            ):
                self._publish(build_selection_from_row(check_in))

        self._submit(lambda: task(presenter), deliver, message)

    def _submit[T](
        self, work: Callable[[], Awaitable[T]], done: Callable[[T], None], message: str = ""
    ) -> None:
        """Suppress stale replies, including failures, and serialize mutations."""
        if not self._is_active() or self._command_in_flight:
            return
        self._search_gen += 1
        generation = self._search_gen
        if self._cancel:
            self._cancel()
        if message:
            self._set_busy(True)
            self.widgets.status_var.set(message)

        def deliver(callback: Callable[[], None]) -> None:
            """Run callbacks only for the session and request that issued them."""
            if generation != self._search_gen or not self._is_active():
                return
            self._cancel = None
            self._set_busy(False)
            callback()
            if self._deferred_refresh and not self._denied and self._is_active():
                self._deferred_refresh = False
                self.refresh(None)

        def failed(code: str) -> None:
            """Clear the screen on a failed direct context or page lookup."""
            self.render(ScheduleViewState(error_code=code))

        self._cancel = self.host.jobs.submit(
            work,
            lambda value: deliver(lambda: done(value)),
            lambda code: deliver(lambda: failed(code)),
        )

    def _set_busy(self, busy: bool) -> None:
        """Apply role and authorization limits to all scheduling mutations."""
        self._command_in_flight = busy
        available = not busy and not self._denied and bool(self._state.doctors)
        can_write = available and self._writer
        for button in (self.widgets.book_btn, self.widgets.cancel_btn):
            button.configure(state="normal" if can_write else "disabled")
        self.widgets.check_in_btn.configure(
            state="normal" if available and (self._doctor or self._writer) else "disabled"
        )
        self.widgets.next_page_btn.configure(
            state="normal" if available and self._state.next_cursor else "disabled"
        )

    def book_selected(self, slot: TimeSlot) -> None:
        """Confirm the captured patient, resources and slot before dispatching a booking."""
        if not self._is_active() or self._command_in_flight or not self._writer or self._denied:
            return
        patient, doctor, room = self._patient_id, self._selected_doctor_id, self._selected_room_id
        if not patient or not doctor or not room:
            self.widgets.status_var.set("Select a patient, doctor and room first.")
            return
        generation = self._search_gen
        snapshot = self.host.current()
        inputs = (self._day, self.widgets.start_var.get(), self.widgets.end_var.get())
        zone = ZoneInfo(self.clinic_timezone)
        prompt = (
            f"Book patient {str(patient)[:8]} with {self.widgets.doctor_var.get()} "
            f"in {self.widgets.room_var.get()} from {slot.start.astimezone(zone)} "
            f"to {slot.end.astimezone(zone)}?"
        )
        if not self._confirm("Confirm booking", prompt):
            return
        if (
            not self._is_active()
            or self._command_in_flight
            or inputs != (self._day, self.widgets.start_var.get(), self.widgets.end_var.get())
            or self.host.current() != snapshot
            or generation != self._search_gen
            or (patient, doctor, room)
            != (self._patient_id, self._selected_doctor_id, self._selected_room_id)
        ):
            return
        self._load(
            lambda p: p.book(patient_id=patient, doctor_id=doctor, room_id=room, slot=slot),
            message="Booking appointment...",
        )

    def _publish(self, value: Selection) -> None:
        """Respect the shell guard when switching from a different patient or visit."""
        previous = self.host.current()
        if (
            previous.patient_id != value.patient_id
            or previous.appointment_id != value.appointment_id
        ):
            self.host.select(Selection(patient_id=value.patient_id))
            if self.host.current() != Selection(patient_id=value.patient_id):
                return
        self.host.select(value)

    def _valid(self, row: AppointmentSummary) -> bool:
        """Reject stale row versions, including rows from another day."""
        return (
            self._is_active()
            and not self._command_in_flight
            and not self._denied
            and self._rows_by_iid.get(str(row.appointment_id)) == row
        )

    def check_in_selected(self, row: AppointmentSummary) -> None:
        """Open an assigned visit for a doctor or perform a reception check-in."""
        if not self._valid(row):
            return
        if row.status is AppointmentStatus.CHECKED_IN and self._doctor:
            references = ReferenceClient(self.host.session.client)
            self._submit(
                lambda: references.checked_in_visit(row.patient_id, row.appointment_id),
                lambda cid: self._publish(Selection(row.patient_id, row.appointment_id, cid)),
                "Verifying appointment...",
            )
        elif row.status is AppointmentStatus.SCHEDULED and self._writer:
            self._load(
                lambda p: p.check_in(
                    appointment_id=row.appointment_id, expected_version=row.version
                ),
                message="Checking in...",
                check_in=row,
            )
        else:
            self.widgets.status_var.set("This action is unavailable for the selected visit.")

    def cancel_selected(self, row: AppointmentSummary, reason: str) -> None:
        """Cancel only the latest active row with a reason."""
        if not self._writer or not self._valid(row) or not row.status.is_active():
            return
        if not reason.strip():
            self.widgets.status_var.set("Cancellation reason is required.")
            return
        self._load(
            lambda p: p.cancel(
                appointment_id=row.appointment_id,
                reason=reason.strip(),
                expected_version=row.version,
            ),
            message="Cancelling...",
        )

    def reschedule_selected(self, row: AppointmentSummary, slot: TimeSlot) -> None:
        """Move a current scheduled appointment using optimistic concurrency."""
        if self._writer and self._valid(row) and row.status is AppointmentStatus.SCHEDULED:
            self._load(
                lambda p: p.reschedule(
                    appointment_id=row.appointment_id, slot=slot, expected_version=row.version
                ),
                message="Rescheduling...",
            )

    def complete_selected(self, row: AppointmentSummary) -> None:
        """Complete only a checked-in appointment at its observed version."""
        if self._writer and self._valid(row) and row.status is AppointmentStatus.CHECKED_IN:
            self._load(
                lambda p: p.complete(
                    appointment_id=row.appointment_id, expected_version=row.version
                ),
                message="Completing...",
            )

    def render(self, state: ScheduleViewState) -> None:
        """Render ``ScheduleViewState`` into the Tkinter selectors, table and footer."""
        if not self._is_active():
            return
        self._denied = state.error_code in {
            "UNAUTHENTICATED",
            "ACCESS_DENIED",
            "PERMISSION_DENIED",
            "FORBIDDEN",
            "NOT_FOUND",
        }
        if self._denied:
            self._patient_id = self._selected_doctor_id = self._selected_room_id = None
            self._deferred_refresh = False
            self.widgets.reason_var.set("")
            self.widgets.patient_var.set("")
            state = ScheduleViewState(error_code=state.error_code)
        self._selected_row = None
        self.widgets.details_var.set("")
        self.widgets.check_in_btn.configure(text="Open visit" if self._doctor else "Check in")
        self._state = state
        if state.selected_day is not None:
            self._day = state.selected_day
            self.widgets.day_var.set(self._day.isoformat())
        if state.selected_doctor_id is not None:
            self._selected_doctor_id = state.selected_doctor_id

        (
            self._doctor_ids_by_label,
            self._room_ids_by_label,
            self._room_labels_by_id,
            self._selected_room_id,
        ) = sync_resource_combos(
            self.widgets,
            state,
            selected_doctor_id=self._selected_doctor_id,
            selected_room_id=self._selected_room_id,
        )
        self._rows_by_iid = sync_appointments_table(
            self.widgets,
            state,
            room_labels=self._room_labels_by_id,
            timezone_name=self.clinic_timezone,
        )

        self._set_busy(False)
        if state.error_code == "UNAUTHENTICATED":
            self.host.expire()
            return
        if state.error_code is not None:
            self.widgets.status_var.set(
                friendly_error_text(state.error_code, state.error_message_key)
            )
        elif state.busy:
            self.widgets.status_var.set("Loading...")
        else:
            self.widgets.status_var.set(f"{len(state.appointments)} appointment(s) loaded.")

    def close(self) -> None:
        """Cancel pending jobs, clear sensitive state and destroy widgets idempotently."""
        if self.closed:
            return
        self.closed = True
        if self._cancel:
            self._cancel()
            self._cancel = None
        self._state = ScheduleViewState()
        self._doctor_ids_by_label.clear()
        self._room_ids_by_label.clear()
        self._room_labels_by_id.clear()
        self._rows_by_iid.clear()
        self._selected_row = None
        self._patient_id = None
        self.widgets.reason_var.set("")
        self.widgets.patient_var.set("")
        self.widgets.details_var.set("")
        self.widgets.status_var.set("")
        self.view_frame.destroy()

    def _submit_initial_load(self, day: date) -> None:
        """Reload all resources after sign-in or reconnection."""
        self.widgets.status_var.set("Loading clinic resources...")
        self._load(lambda p: p.load_initial(day=day))


def mount(parent: tk.Misc, host: Host) -> SchedulePanel:
    """Mount the schedule once inside the shell-owned container."""
    return SchedulePanel(parent, host)
