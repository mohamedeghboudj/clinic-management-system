"""Structural host protocols, timezone parsing and formatting helpers for SchedulePanel."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import TYPE_CHECKING, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ValidationError
from clinic_management.domain.shared.time_slot import TimeSlot

if TYPE_CHECKING:
    from clinic_management.desktop.clients.visit import VisitClient


class JobsLike(Protocol):
    """Structural subset of ``desktop.contracts.Jobs``."""

    def post(self, callback: Callable[[], None]) -> None:
        """Queue a main-thread action."""
        ...

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Run async work off the UI thread and return a cancel callback."""
        ...


class ActiveSessionLike(Protocol):
    """Structural subset of ``desktop.contracts.ActiveSession``."""

    principal: Principal
    client: VisitClient
    epoch: int


class SelectionLike(Protocol):
    """Structural subset of ``desktop.contracts.Selection``."""

    patient_id: UUID | None
    appointment_id: UUID | None
    consultation_id: UUID | None
    service_ids: tuple[UUID, ...]
    invoice_id: UUID | None


@dataclass(frozen=True, slots=True)
class SelectionUpdate:
    """Fallback selection payload matching ``desktop.contracts.Selection``."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation_id: UUID | None = None
    service_ids: tuple[UUID, ...] = ()
    invoice_id: UUID | None = None


class HostLike(Protocol):
    """Structural subset of ``desktop.contracts.Host``."""

    jobs: JobsLike
    session: ActiveSessionLike

    def current(self) -> SelectionLike:
        """Read the current workstation selection."""
        ...

    def select(self, value: SelectionUpdate) -> None:
        """Publish an updated selection on the Tk thread."""
        ...

    def expire(self) -> None:
        """Immediately hide private data and require re-authentication."""
        ...


type ConfirmCallback = Callable[[str, str], bool]


def default_confirm(title: str, message: str) -> bool:
    """Prompt the user with a modal Tk confirmation dialog."""
    from tkinter import messagebox

    return bool(messagebox.askyesno(title, message))


def parse_clinic_slot(
    day: date,
    start_hhmm: str,
    end_hhmm: str,
    *,
    timezone_name: str,
) -> TimeSlot:
    """Parse clinic-local ``HH:MM`` times into an aware UTC ``TimeSlot``.

    Args:
        day: Selected clinic-local calendar date.
        start_hhmm: Local start time in ``HH:MM`` format.
        end_hhmm: Local end time in ``HH:MM`` format.
        timezone_name: Confirmed IANA clinic timezone identifier.

    Returns:
        Half-open ``TimeSlot`` converted to UTC.

    Raises:
        ValidationError: If timezone is unknown, time strings are malformed, or
            start >= end.
    """
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="clinic.timezone.invalid") from exc
    start_t = _parse_hhmm(start_hhmm, field="start")
    end_t = _parse_hhmm(end_hhmm, field="end")
    local_start = datetime.combine(day, start_t, tzinfo=tz)
    local_end = datetime.combine(day, end_t, tzinfo=tz)
    if local_start.utcoffset() != local_start.astimezone(UTC).astimezone(tz).utcoffset():
        raise ValidationError(code="INVALID_VALUE", message_key="scheduling.time.ambiguous")
    return TimeSlot(start=local_start.astimezone(UTC), end=local_end.astimezone(UTC))


def _parse_hhmm(raw: str, *, field: str) -> time:
    """Parse a strict ``HH:MM`` 24-hour time string."""
    text = raw.strip()
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isascii() and p.isdecimal() for p in parts):
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="scheduling.time.invalid",
            safe_details={"field": field},
        )
    hour, minute = int(parts[0]), int(parts[1])
    if hour > 23 or minute > 59:
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="scheduling.time.invalid",
            safe_details={"field": field},
        )
    return time(hour=hour, minute=minute)


def format_appointment_row(
    row: AppointmentSummary,
    *,
    room_labels: dict[UUID, str],
    timezone_name: str,
) -> tuple[str, str, str, str, str, str]:
    """Format an ``AppointmentSummary`` for the accessible schedule table."""
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = UTC
    local_start = row.slot.start.astimezone(tz).strftime("%H:%M")
    local_end = row.slot.end.astimezone(tz).strftime("%H:%M")
    room_label = room_labels.get(row.room_id, str(row.room_id)[:8])
    patient_label = f"Patient {str(row.patient_id)[:8]}"
    return (
        local_start,
        local_end,
        room_label,
        patient_label,
        row.status.value,
        f"v{row.version}",
    )


def build_selection_from_row(row: AppointmentSummary) -> SelectionUpdate:
    """Build a ``SelectionUpdate`` for a checked-in or selected appointment row."""
    return SelectionUpdate(
        patient_id=row.patient_id,
        appointment_id=row.appointment_id,
    )


def friendly_error_text(code: str | None, message_key: str | None) -> str:
    """Format a safe, non-disclosing status banner message for an error."""
    if code is None:
        return ""
    if code == "APPOINTMENT_OVERLAP":
        return "Conflict: doctor or room is already reserved for that slot. Refresh availability."
    if code == "STALE_VERSION":
        return "Conflict: appointment changed elsewhere. Refresh availability before retrying."
    if code == "ACCESS_DENIED":
        return "Access denied for this scheduling action."
    key_part = f" ({message_key})" if message_key else ""
    return f"Error [{code}]{key_part}"


def matches_active_filter(
    *,
    state_doctor_id: UUID | None,
    state_day: date | None,
    active_doctor_id: UUID | None,
    active_day: date,
) -> bool:
    """Return whether a presenter state snapshot matches the panel's active filter."""
    if state_day is not None and state_day != active_day:
        return False
    if (
        state_doctor_id is not None
        and active_doctor_id is not None
        and state_doctor_id != active_doctor_id
    ):
        return False
    return True
