"""Structural SQL session protocol, error translation and scheduling row mappers."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, NoReturn, Protocol
from uuid import UUID

from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.enums import RoomStatus, RoomType
from clinic_management.domain.facilities.opening_hours import OpeningHours, OpeningPeriod
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.scheduling.availability import ScheduleException
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.address import Address
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import (
    ClinicError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PersistenceError,
    ValidationError,
)
from clinic_management.domain.shared.time_slot import TimeSlot


class SqlCursor(Protocol):
    """Describe the cursor subset exposed by psycopg and compatible test doubles."""

    @property
    def rowcount(self) -> int:
        """Return affected row count for the executed statement."""
        ...

    def fetchone(self) -> Mapping[str, Any] | None:
        """Return the next row mapping, or None when exhausted."""
        ...

    def fetchall(self) -> Sequence[Mapping[str, Any]]:
        """Return all remaining row mappings."""
        ...


class SqlSession(Protocol):
    """Describe the transaction-scoped SQL connection protocol without driver coupling."""

    def execute(self, query: str, params: Sequence[Any] = ()) -> SqlCursor:
        """Execute a parameterized SQL statement on the active transaction connection.

        Args:
            query: Parameterized SQL statement using ``%s`` placeholders.
            params: Ordered SQL bind parameters.

        Returns:
            Cursor exposing affected count and dict-like row accessors.
        """
        ...


def sqlstate_of(exc: BaseException) -> str | None:
    """Return the PostgreSQL SQLSTATE code from a driver exception or its cause.

    Args:
        exc: Caught database exception.

    Returns:
        Five-character SQLSTATE code if present, else ``None``.
    """
    for candidate in (exc, exc.__cause__, exc.__context__):
        if candidate is None:
            continue
        code = getattr(candidate, "sqlstate", None)
        if isinstance(code, str) and code:
            return code
    return None


def raise_scheduling_db_error(exc: BaseException, *, context: str) -> NoReturn:
    """Translate PostgreSQL constraint/driver errors into stable domain exceptions.

    Args:
        exc: Caught persistence exception.
        context: Safe operation identifier (never contains user data).

    Raises:
        ConflictError: On exclusion overlap (``23P01``) or unique violation (``23505``).
        NotFoundError: On missing foreign key reference (``23503``).
        DependencyUnavailableError: On connection or operator intervention states.
        PersistenceError: For all other storage failures, chaining the cause.
    """
    state = sqlstate_of(exc)
    if state == "23P01":
        raise ConflictError(
            code="APPOINTMENT_OVERLAP",
            message_key="scheduling.appointment_overlap",
        ) from exc
    if state == "23505":
        raise ConflictError(
            code="CONFLICT",
            message_key=f"{context}.conflict",
        ) from exc
    if state == "23503":
        raise NotFoundError(
            code="NOT_FOUND",
            message_key=f"{context}.reference_not_found",
        ) from exc
    if state is not None and (state.startswith("08") or state.startswith("57P")):
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE",
            message_key="db.unavailable",
        ) from exc
    raise PersistenceError(
        code="PERSISTENCE_FAILURE",
        message_key=f"{context}.persistence_failure",
    ) from exc


def execute_sql(
    conn: SqlSession, query: str, params: Sequence[Any] = (), *, context: str
) -> SqlCursor:
    """Execute parameterized SQL and translate driver failures to domain errors.

    Args:
        conn: Active transaction-scoped database connection.
        query: Parameterized SQL statement.
        params: Ordered bind parameters.
        context: Safe operation identifier for error reporting.

    Returns:
        Result cursor from the active session.
    """
    try:
        return conn.execute(query, params)
    except ClinicError:
        raise
    except Exception as exc:  # noqa: BLE001 -- driver-agnostic SQLSTATE boundary
        raise_scheduling_db_error(exc, context=context)


@dataclass(frozen=True)
class KeysetCursor:
    """Bind a continuation to the listing, its filters and the ascending SQL order."""

    scope: tuple[str, ...]
    order: tuple[str, ...]

    def encode(self, values: tuple[str, ...]) -> str:
        """Encode the final row and query identity as a bounded URL-safe token."""
        raw = json.dumps(
            [self.scope, self.order, values], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    def decode(self, cursor: str) -> tuple[str, ...]:
        """Validate the query identity and keyset before passing values to SQL.

        Args:
            cursor: Opaque continuation supplied by the client.

        Returns:
            The ordered SQL keys, ending with a canonical UUID.

        Raises:
            ValidationError: If the token is malformed, obsolete or from another query.
        """
        try:
            raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, list) or len(data) != 3:
                raise ValueError
            scope, order, values = data
            if scope != list(self.scope) or order != list(self.order):
                raise ValueError
            if not isinstance(values, list) or len(values) != len(self.order):
                raise ValueError
            if not all(isinstance(v, str) and v and "\x00" not in v for v in values):
                raise ValueError
            keys = tuple(values)
            if str(UUID(keys[-1])) != keys[-1] or self.encode(keys) != cursor:
                raise ValueError
        except (ValueError, RecursionError) as exc:
            raise ValidationError(
                code="INVALID_VALUE", message_key="paging.cursor.invalid"
            ) from exc
        return keys

    def appointment_position(
        self, cursor: str, start: datetime, end: datetime
    ) -> tuple[datetime, str]:
        """Require an aware appointment timestamp within the clinic-local day."""
        timestamp, row_id = self.decode(cursor)
        try:
            position = datetime.fromisoformat(timestamp)
            if (
                position.tzinfo is None
                or position.isoformat() != timestamp
                or not start <= position < end
            ):
                raise ValueError
        except (ValueError, OverflowError) as exc:
            raise ValidationError(
                code="INVALID_VALUE", message_key="paging.cursor.invalid"
            ) from exc
        return position, row_id


def as_uuid(value: object) -> UUID:
    """Convert a database UUID or string column value to ``UUID``.

    Args:
        value: Raw column value from driver row mapping.

    Returns:
        Parsed ``UUID`` instance.
    """
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def as_time(value: object) -> time:
    """Convert a database time or ISO string column value to ``time``.

    Args:
        value: Raw column value.

    Returns:
        Parsed ``datetime.time`` instance.
    """
    if isinstance(value, time):
        return value
    return time.fromisoformat(str(value))


def as_datetime(value: object) -> datetime:
    """Convert a database timestamptz or ISO string column value to ``datetime``.

    Args:
        value: Raw column value.

    Returns:
        Timezone-aware ``datetime`` instance.
    """
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def row_to_clinic(row: Mapping[str, Any], period_rows: Sequence[Mapping[str, Any]]) -> Clinic:
    """Hydrate a ``Clinic`` aggregate root from database rows.

    Args:
        row: Clinic table row mapping.
        period_rows: Associated ``opening_period`` row mappings.

    Returns:
        Validated ``Clinic`` entity.
    """
    periods = tuple(
        OpeningPeriod(
            weekday=int(p["weekday"]),
            opens_at=as_time(p["opens_at"]),
            closes_at=as_time(p["closes_at"]),
        )
        for p in period_rows
    )
    timezone = str(row["timezone"])
    address: Address | None = None
    if row["address_line1"] is not None:
        address = Address(
            line1=str(row["address_line1"]),
            city=str(row["city"]),
            country_code=str(row["country_code"]),
            region=None if row["region"] is None else str(row["region"]),
            postal_code=None if row["postal_code"] is None else str(row["postal_code"]),
        )
    return Clinic(
        id=as_uuid(row["id"]),
        version=int(row["version"]),
        name=str(row["name"]),
        contact=ContactInfo(
            phone=None if row["phone"] is None else str(row["phone"]),
            email=None if row["email"] is None else str(row["email"]),
        ),
        timezone=timezone,
        currency=str(row["currency"]),
        opening_hours=OpeningHours(timezone=timezone, periods=periods),
        address=address,
        active=bool(row["active"]),
    )


def row_to_room(row: Mapping[str, Any]) -> Room:
    """Hydrate a ``Room`` entity from a database row.

    Args:
        row: Room table row mapping.

    Returns:
        Validated ``Room`` entity.
    """
    return Room(
        id=as_uuid(row["id"]),
        version=int(row["version"]),
        clinic_id=as_uuid(row["clinic_id"]),
        number=str(row["number"]),
        kind=RoomType(str(row["kind"])),
        capacity=int(row["capacity"]),
        status=RoomStatus(str(row["status"])),
        status_reason=None if row["status_reason"] is None else str(row["status_reason"]),
    )


def row_to_appointment(row: Mapping[str, Any]) -> Appointment:
    """Hydrate an ``Appointment`` aggregate root from a database row.

    Args:
        row: Appointment table row mapping.

    Returns:
        Validated ``Appointment`` entity.
    """
    return Appointment(
        id=as_uuid(row["id"]),
        version=int(row["version"]),
        clinic_id=as_uuid(row["clinic_id"]),
        patient_id=as_uuid(row["patient_id"]),
        doctor_id=as_uuid(row["doctor_id"]),
        room_id=as_uuid(row["room_id"]),
        slot=TimeSlot(
            start=as_datetime(row["starts_at"]),
            end=as_datetime(row["ends_at"]),
        ),
        updated_at=as_datetime(row["updated_at"]),
        status=AppointmentStatus(str(row["status"])),
        reason_summary=None if row["reason_summary"] is None else str(row["reason_summary"]),
        cancellation_reason=(
            None if row["cancellation_reason"] is None else str(row["cancellation_reason"])
        ),
    )


def row_to_appointment_summary(row: Mapping[str, Any]) -> AppointmentSummary:
    """Hydrate an ``AppointmentSummary`` read DTO from a database row.

    Args:
        row: Appointment table row mapping.

    Returns:
        Validated ``AppointmentSummary`` DTO.
    """
    return AppointmentSummary(
        appointment_id=as_uuid(row["id"]),
        patient_id=as_uuid(row["patient_id"]),
        doctor_id=as_uuid(row["doctor_id"]),
        room_id=as_uuid(row["room_id"]),
        slot=TimeSlot(
            start=as_datetime(row["starts_at"]),
            end=as_datetime(row["ends_at"]),
        ),
        status=AppointmentStatus(str(row["status"])),
        version=int(row["version"]),
    )


def row_to_schedule_exception(row: Mapping[str, Any], *, resource_field: str) -> ScheduleException:
    """Hydrate a ``ScheduleException`` from a doctor or room exception row.

    Args:
        row: Exception table row mapping.
        resource_field: Column name holding the resource UUID.

    Returns:
        Validated ``ScheduleException`` value object.
    """
    return ScheduleException(
        resource_id=as_uuid(row[resource_field]),
        slot=TimeSlot(
            start=as_datetime(row["starts_at"]),
            end=as_datetime(row["ends_at"]),
        ),
        reason_code=str(row["reason_code"]),
    )
