"""Desktop presenter coordinating scheduling state, conflicts and HTTPS refresh."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import (
    BookingResource,
    ChangeHint,
    CommandReceipt,
)
from clinic_management.desktop.clients.scheduling import SchedulingClient
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ClinicError,
    ConflictError,
    PermissionDeniedError,
)
from clinic_management.domain.shared.time_slot import TimeSlot

_RELEVANT_HINTS = frozenset(
    {
        "APPOINTMENT_BOOKED",
        "APPOINTMENT_RESCHEDULED",
        "PATIENT_CHECKED_IN",
        "APPOINTMENT_CANCELLED",
    }
)


@dataclass(frozen=True)
class ScheduleViewState:
    """Immutable snapshot rendered by the scheduling desktop view."""

    doctors: tuple[BookingResource, ...] = ()
    rooms: tuple[BookingResource, ...] = ()
    selected_doctor_id: UUID | None = None
    selected_day: date | None = None
    appointments: tuple[AppointmentSummary, ...] = ()
    next_cursor: str | None = None
    last_receipt: CommandReceipt | None = None
    error_code: str | None = None
    error_message_key: str | None = None
    busy: bool = False


class SchedulePresenter:
    """Presenter keeping HTTP calls off the GUI thread and refetching on hints/conflicts."""

    def __init__(
        self,
        client: SchedulingClient,
        *,
        on_state: Callable[[ScheduleViewState], None],
        dispatch_ui: Callable[[Callable[[], None]], None] | None = None,
        new_key: Callable[[], UUID] = uuid4,
        initial_state: ScheduleViewState | None = None,
    ) -> None:
        """Initialize the presenter with client and UI-thread dispatch callbacks.

        Args:
            client: HTTPS scheduling client.
            on_state: Callback invoked on the GUI thread when state updates.
            dispatch_ui: Optional marshal callback onto the GUI thread.
            initial_state: Immutable schedule snapshot captured on the Tk thread.
            new_key: Generator for stable idempotency command keys.
        """
        self._client = client
        self._on_state = on_state
        self._dispatch_ui = dispatch_ui if dispatch_ui is not None else (lambda fn: fn())
        self._new_key = new_key
        self._state = initial_state or ScheduleViewState()

    @property
    def state(self) -> ScheduleViewState:
        """Return the latest immutable presenter state."""
        return self._state

    async def load_initial(self, *, day: date, page_limit: int = 25) -> ScheduleViewState:
        """Load doctor and room selectors and the initial doctor's day schedule."""
        self._emit(
            ScheduleViewState(
                doctors=self._state.doctors,
                rooms=self._state.rooms,
                selected_doctor_id=self._state.selected_doctor_id,
                selected_day=day,
                appointments=self._state.appointments,
                busy=True,
            )
        )
        try:
            page = PageRequest(limit=page_limit)
            doctors_page = await self._client.resources(kind="doctor", page=page)
            rooms_page = await self._client.resources(kind="room", page=page)
            doctor_id = (
                self._state.selected_doctor_id
                if self._state.selected_doctor_id in {doc.id for doc in doctors_page.items}
                else (doctors_page.items[0].id if doctors_page.items else None)
            )
            appointments: tuple[AppointmentSummary, ...] = ()
            next_cursor: str | None = None
            if doctor_id is not None:
                sched = await self._client.schedule(doctor_id=doctor_id, day=day, page=page)
                appointments = sched.items
                next_cursor = sched.next_cursor
            return self._emit(
                ScheduleViewState(
                    doctors=doctors_page.items,
                    rooms=rooms_page.items,
                    selected_doctor_id=doctor_id,
                    selected_day=day,
                    appointments=appointments,
                    next_cursor=next_cursor,
                    busy=False,
                )
            )
        except ClinicError as exc:
            return self._emit_error(exc)

    async def refresh_schedule(
        self, *, doctor_id: UUID | None = None, day: date | None = None, limit: int = 25
    ) -> ScheduleViewState:
        """Reload the visible day schedule via HTTPS."""
        target_doctor = doctor_id if doctor_id is not None else self._state.selected_doctor_id
        target_day = day if day is not None else self._state.selected_day
        if target_doctor is None or target_day is None:
            return self._state
        try:
            sched = await self._client.schedule(
                doctor_id=target_doctor, day=target_day, page=PageRequest(limit=limit)
            )
            return self._emit(
                ScheduleViewState(
                    doctors=self._state.doctors,
                    rooms=self._state.rooms,
                    selected_doctor_id=target_doctor,
                    selected_day=target_day,
                    appointments=sched.items,
                    next_cursor=sched.next_cursor,
                    last_receipt=self._state.last_receipt,
                    error_code=self._state.error_code,
                    error_message_key=self._state.error_message_key,
                    busy=False,
                )
            )
        except ClinicError as exc:
            return self._emit_error(exc)

    async def book(
        self, *, patient_id: UUID, doctor_id: UUID, room_id: UUID, slot: TimeSlot
    ) -> ScheduleViewState:
        """Submit a booking command, refetching on success or conflict."""
        return await self._run_command(
            lambda key: self._client.book(
                key=key, patient_id=patient_id, doctor_id=doctor_id, room_id=room_id, slot=slot
            )
        )

    async def check_in(self, *, appointment_id: UUID, expected_version: int) -> ScheduleViewState:
        """Submit a check-in command with expected version."""
        return await self._run_command(
            lambda key: self._client.check_in(
                key=key, appointment_id=appointment_id, expected_version=expected_version
            )
        )

    async def cancel(
        self, *, appointment_id: UUID, reason: str, expected_version: int
    ) -> ScheduleViewState:
        """Submit a cancellation command with expected version."""
        return await self._run_command(
            lambda key: self._client.cancel(
                key=key,
                appointment_id=appointment_id,
                reason=reason,
                expected_version=expected_version,
            )
        )

    async def reschedule(
        self, *, appointment_id: UUID, slot: TimeSlot, expected_version: int
    ) -> ScheduleViewState:
        """Submit a reschedule command with expected version."""
        return await self._run_command(
            lambda key: self._client.reschedule(
                key=key,
                appointment_id=appointment_id,
                slot=slot,
                expected_version=expected_version,
            )
        )

    async def complete(self, *, appointment_id: UUID, expected_version: int) -> ScheduleViewState:
        """Submit a completion command with expected version."""
        return await self._run_command(
            lambda key: self._client.complete(
                key=key, appointment_id=appointment_id, expected_version=expected_version
            )
        )

    async def handle_change_hint(self, hint: ChangeHint) -> ScheduleViewState:
        """Refetch the schedule over HTTPS when an authorized scheduling hint arrives."""
        if hint.event_type in _RELEVANT_HINTS:
            return await self.refresh_schedule()
        return self._state

    async def _run_command(
        self, invoke: Callable[[UUID], Awaitable[CommandReceipt]]
    ) -> ScheduleViewState:
        """Execute a keyed command; on conflict surface error and refetch schedule."""
        key = self._new_key()
        try:
            receipt = await invoke(key)
            self._state = ScheduleViewState(
                doctors=self._state.doctors,
                rooms=self._state.rooms,
                selected_doctor_id=self._state.selected_doctor_id,
                selected_day=self._state.selected_day,
                appointments=self._state.appointments,
                next_cursor=self._state.next_cursor,
                last_receipt=receipt,
                error_code=None,
                error_message_key=None,
                busy=False,
            )
            return await self.refresh_schedule()
        except ConflictError as exc:
            self._emit_error(exc)
            return await self.refresh_schedule()
        except ClinicError as exc:
            return self._emit_error(exc)

    def _emit_error(self, exc: ClinicError) -> ScheduleViewState:
        """Discard private data if scope or identity is lost."""
        if isinstance(exc, AuthenticationError | PermissionDeniedError):
            code = "UNAUTHENTICATED" if isinstance(exc, AuthenticationError) else "ACCESS_DENIED"
            return self._emit(ScheduleViewState(error_code=code, error_message_key=exc.message_key))
        return self._emit(
            ScheduleViewState(
                doctors=self._state.doctors,
                rooms=self._state.rooms,
                selected_doctor_id=self._state.selected_doctor_id,
                selected_day=self._state.selected_day,
                appointments=self._state.appointments,
                next_cursor=self._state.next_cursor,
                last_receipt=self._state.last_receipt,
                error_code=exc.code,
                error_message_key=exc.message_key,
                busy=False,
            )
        )

    def _emit(self, new_state: ScheduleViewState) -> ScheduleViewState:
        """Update cached state and notify the view on the GUI thread."""
        self._state = new_state
        self._dispatch_ui(lambda: self._on_state(new_state))
        return new_state
