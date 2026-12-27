"""Sprint 3 interactive scheduling panel implementing M1's ``Panel`` contract."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from uuid import UUID

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.clients.scheduling import SchedulingClient
from clinic_management.desktop.panels._scheduling_helpers import (
    ConfirmCallback,
    HostLike,
    SelectionLike,
    build_selection_from_row,
    default_confirm,
    friendly_error_text,
    matches_active_filter,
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
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.time_slot import TimeSlot


class SchedulePanel:
    """Interactive doctor/day schedule panel with room selection, booking and check-in."""

    def __init__(
        self,
        parent: tk.Misc,
        host: HostLike,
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
        self._confirm = confirm or default_confirm
        self._today = today_fn or (lambda: datetime.now(UTC).date())
        self._day: date = self._today()
        self._patient_id: UUID | None = None
        self._selected_doctor_id: UUID | None = None
        self._selected_room_id: UUID | None = None
        self._selected_row: AppointmentSummary | None = None
        self._state = ScheduleViewState(selected_day=self._day)
        self._search_gen = 0
        self._initialized = False
        self._command_in_flight = False
        self._cancels: list[Callable[[], None]] = []
        self._doctor_ids_by_label: dict[str, UUID] = {}
        self._room_ids_by_label: dict[str, UUID] = {}
        self._room_labels_by_id: dict[UUID, str] = {}
        self._rows_by_iid: dict[str, AppointmentSummary] = {}

        self._client = SchedulingClient(transport=host.session.client)
        self._presenter = SchedulePresenter(
            self._client,
            on_state=self._on_presenter_state,
            dispatch_ui=host.jobs.post,
        )
        callbacks = build_schedule_callbacks(self)
        self.widgets: ScheduleWidgets = build_schedule_layout(parent, callbacks)
        self.view_frame = self.widgets.view_frame
        self.widgets.day_var.set(self._day.isoformat())

    def _is_active(self) -> bool:
        """Return whether this panel still belongs to the live session epoch."""
        return not self.closed and self.host.session.epoch == self.epoch

    def show(self, value: SelectionLike) -> None:
        """Present active selection context and trigger initial day load once."""
        if not self._is_active():
            return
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
        """Reload resources on reconnect (``None``) or refetch day on scheduling hint."""
        if not self._is_active():
            return
        if hint is None:
            self._submit_initial_load(self._day)
            return
        gen = self._search_gen
        doctor_id = self._selected_doctor_id
        day = self._day

        def _on_done(state: ScheduleViewState) -> None:
            """Apply refreshed state only if generation is still current."""
            if gen == self._search_gen:
                self.render(state)

        self._submit(
            lambda: self._presenter.handle_change_hint(hint),
            done=_on_done,
            action_label="refresh",
        )
        if doctor_id is not None and self._state.selected_doctor_id is None:
            self.load_day(doctor_id, day)

    def load_day(self, doctor_id: UUID, day: date) -> None:
        """Load the first page of a doctor's clinic-local day schedule."""
        if not self._is_active():
            return
        self._search_gen += 1
        gen = self._search_gen
        self._selected_doctor_id = doctor_id
        self._day = day
        self._selected_row = None
        self.widgets.day_var.set(day.isoformat())
        self.widgets.status_var.set("Loading schedule...")
        self.widgets.next_page_btn.configure(state="disabled")

        def _on_done(state: ScheduleViewState) -> None:
            """Discard stale day results if the user changed doctor or date."""
            if gen != self._search_gen:
                return
            self.render(state)

        self._submit(
            lambda: self._presenter.refresh_schedule(doctor_id=doctor_id, day=day),
            done=_on_done,
            action_label="load_day",
        )

    def load_next_page(self) -> None:
        """Fetch the next page using the opaque cursor of the active query."""
        if not self._is_active() or self._selected_doctor_id is None:
            return
        cursor = self._state.next_cursor
        if cursor is None:
            return
        gen = self._search_gen
        doctor_id = self._selected_doctor_id
        day = self._day

        async def _fetch_page() -> ScheduleViewState:
            """Request the next bounded page via ``SchedulingClient``."""
            page = await self._client.schedule(
                doctor_id=doctor_id,
                day=day,
                page=PageRequest(limit=25, cursor=cursor),
            )
            return ScheduleViewState(
                doctors=self._state.doctors,
                rooms=self._state.rooms,
                selected_doctor_id=doctor_id,
                selected_day=day,
                appointments=page.items,
                next_cursor=page.next_cursor,
                last_receipt=self._state.last_receipt,
                busy=False,
            )

        def _on_done(state: ScheduleViewState) -> None:
            """Ignore late paginated responses after filter changes."""
            if gen != self._search_gen:
                return
            self.render(state)

        self._submit(_fetch_page, done=_on_done, action_label="next_page")

    def book_selected(self, slot: TimeSlot) -> None:
        """Book ``slot`` for the active patient, selected doctor and selected room."""
        if not self._is_active() or self._command_in_flight:
            return
        if self._patient_id is None:
            self.widgets.status_var.set("Select a patient before booking.")
            return
        if self._selected_doctor_id is None or self._selected_room_id is None:
            self.widgets.status_var.set("Select both a doctor and a room before booking.")
            return
        patient_id = self._patient_id
        doctor_id = self._selected_doctor_id
        room_id = self._selected_room_id
        prompt = (
            f"Book patient {str(patient_id)[:8]} with doctor {str(doctor_id)[:8]} "
            f"in room {str(room_id)[:8]} for {slot.start.isoformat()}..{slot.end.isoformat()}?"
        )
        if not self._confirm("Confirm Booking", prompt):
            return
        self._set_busy(True, "Booking appointment...")
        gen = self._search_gen

        def _on_done(state: ScheduleViewState) -> None:
            """Clear busy state, render updated day and verify patient link."""
            self._set_busy(False)
            if gen != self._search_gen:
                return
            self.render(state)
            if state.error_code is None and state.last_receipt is not None:
                matched = next(
                    (
                        a
                        for a in state.appointments
                        if a.appointment_id == state.last_receipt.resource_id
                    ),
                    None,
                )
                if matched is not None and matched.patient_id == patient_id:
                    self.widgets.status_var.set(
                        f"Booked appointment {str(matched.appointment_id)[:8]}."
                    )

        self._submit(
            lambda: self._presenter.book(
                patient_id=patient_id,
                doctor_id=doctor_id,
                room_id=room_id,
                slot=slot,
            ),
            done=_on_done,
            action_label="book",
        )

    def check_in_selected(self, row: AppointmentSummary) -> None:
        """Check in ``row`` using its observed version and publish updated selection."""
        if not self._is_active() or self._command_in_flight:
            return
        if row.status is not AppointmentStatus.SCHEDULED:
            self.widgets.status_var.set("Only SCHEDULED appointments can be checked in.")
            return
        self._set_busy(True, "Checking in patient...")
        gen = self._search_gen

        def _on_done(state: ScheduleViewState) -> None:
            """Publish selection on successful check-in; preserve error on conflict."""
            self._set_busy(False)
            if gen != self._search_gen:
                return
            self.render(state)
            if state.error_code is None:
                self.host.select(build_selection_from_row(row))
                self.widgets.status_var.set(
                    f"Checked in appointment {str(row.appointment_id)[:8]}."
                )

        self._submit(
            lambda: self._presenter.check_in(
                appointment_id=row.appointment_id,
                expected_version=row.version,
            ),
            done=_on_done,
            action_label="check_in",
        )

    def cancel_selected(self, row: AppointmentSummary, reason: str) -> None:
        """Cancel ``row`` with a non-empty reason using its observed version."""
        if not self._is_active() or self._command_in_flight:
            return
        if not row.status.is_active():
            self.widgets.status_var.set("Only active appointments can be cancelled.")
            return
        if not reason.strip():
            self.widgets.status_var.set("Cancellation reason is required.")
            return
        self._run_command_mutation(
            lambda: self._presenter.cancel(
                appointment_id=row.appointment_id,
                reason=reason.strip(),
                expected_version=row.version,
            ),
            busy_message="Cancelling appointment...",
            action_label="cancel",
        )

    def reschedule_selected(self, row: AppointmentSummary, slot: TimeSlot) -> None:
        """Reschedule a SCHEDULED appointment using its observed version."""
        if not self._is_active() or self._command_in_flight:
            return
        if row.status is not AppointmentStatus.SCHEDULED:
            self.widgets.status_var.set("Only SCHEDULED appointments can be rescheduled.")
            return
        self._run_command_mutation(
            lambda: self._presenter.reschedule(
                appointment_id=row.appointment_id,
                slot=slot,
                expected_version=row.version,
            ),
            busy_message="Rescheduling appointment...",
            action_label="reschedule",
        )

    def complete_selected(self, row: AppointmentSummary) -> None:
        """Complete a CHECKED_IN appointment using its observed version."""
        if not self._is_active() or self._command_in_flight:
            return
        if row.status is not AppointmentStatus.CHECKED_IN:
            self.widgets.status_var.set("Only CHECKED_IN appointments can be completed.")
            return
        self._run_command_mutation(
            lambda: self._presenter.complete(
                appointment_id=row.appointment_id,
                expected_version=row.version,
            ),
            busy_message="Completing appointment...",
            action_label="complete",
        )

    def _run_command_mutation(
        self,
        work: Callable[[], Awaitable[ScheduleViewState]],
        *,
        busy_message: str,
        action_label: str,
    ) -> None:
        """Run a presenter command off the UI thread and render if generation matches."""
        self._set_busy(True, busy_message)
        gen = self._search_gen

        def _on_done(state: ScheduleViewState) -> None:
            """Clear busy state and render updated day."""
            self._set_busy(False)
            if gen == self._search_gen:
                self.render(state)

        self._submit(work, done=_on_done, action_label=action_label)

    def _on_presenter_state(self, state: ScheduleViewState) -> None:
        """Render presenter updates only when they match the active day and doctor."""
        if not self._is_active():
            return
        if not matches_active_filter(
            state_doctor_id=state.selected_doctor_id,
            state_day=state.selected_day,
            active_doctor_id=self._selected_doctor_id,
            active_day=self._day,
        ):
            return
        self.render(state)

    def render(self, state: ScheduleViewState) -> None:
        """Render ``ScheduleViewState`` into the Tkinter selectors, table and footer."""
        if not self._is_active():
            return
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

        self.widgets.next_page_btn.configure(
            state="normal" if state.next_cursor is not None else "disabled"
        )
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
        for cancel in self._cancels:
            cancel()
        self._cancels.clear()
        self._rows_by_iid.clear()
        self._selected_row = None
        self._patient_id = None
        self.widgets.patient_var.set("Patient: none selected")
        self.widgets.details_var.set("")
        self.widgets.status_var.set("")
        self.widgets.tree.delete(*self.widgets.tree.get_children())

    def _submit_initial_load(self, day: date) -> None:
        """Load doctor/room lists and the active doctor's day schedule."""
        self._search_gen += 1
        gen = self._search_gen
        self.widgets.status_var.set("Loading clinic resources...")

        def _on_done(state: ScheduleViewState) -> None:
            """Apply initial load result only if generation matches."""
            if gen != self._search_gen:
                return
            self.render(state)

        self._submit(
            lambda: self._presenter.load_initial(day=day),
            done=_on_done,
            action_label="load_initial",
        )

    def _submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        *,
        done: Callable[[T], None],
        action_label: str,
    ) -> None:
        """Submit async work via ``host.jobs.submit`` with epoch and error guards."""

        def _wrapped_done(result: T) -> None:
            """Invoke completion callback if panel and epoch remain active."""
            if self._is_active():
                done(result)

        def _wrapped_failed(code: str) -> None:
            """Surface safe error text and trigger expiry on ``UNAUTHENTICATED``."""
            if not self._is_active():
                return
            self._set_busy(False)
            if code == "UNAUTHENTICATED":
                self.host.expire()
                return
            self.widgets.status_var.set(friendly_error_text(code, action_label))

        cancel = self.host.jobs.submit(work, _wrapped_done, _wrapped_failed)
        self._cancels.append(cancel)

    def _set_busy(self, busy: bool, message: str = "") -> None:
        """Toggle mutation button states while a command is in flight."""
        self._command_in_flight = busy
        btn_state = "disabled" if busy else "normal"
        self.widgets.book_btn.configure(state=btn_state)
        self.widgets.check_in_btn.configure(state=btn_state)
        self.widgets.cancel_btn.configure(state=btn_state)
        if message:
            self.widgets.status_var.set(message)


def mount(parent: tk.Misc, host: HostLike) -> SchedulePanel:
    """Mount ``SchedulePanel`` inside ``parent`` per M1's ``PanelFactory`` contract."""
    return SchedulePanel(parent, host)
