"""PostgreSQL repositories for Appointment scheduling and resource projections."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import BookingResource
from clinic_management.application.ports.scheduling import AppointmentRepository
from clinic_management.application.scheduling.service import SchedulingResourcesReader
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.scheduling.availability import ScheduleException
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.time_slot import TimeSlot
from clinic_management.infrastructure.persistence._scheduling_sql import (
    KeysetCursor,
    SqlSession,
    as_uuid,
    execute_sql,
    row_to_appointment,
    row_to_appointment_summary,
    row_to_schedule_exception,
)


def _clinic_day_bounds_utc(day: date, timezone_name: str) -> tuple[datetime, datetime]:
    """Compute half-open UTC bounds ``[start, end)`` for a clinic-local date.

    Args:
        day: Calendar date in the clinic's local timezone.
        timezone_name: IANA timezone identifier for the clinic.

    Returns:
        Tuple of ``(day_start_utc, day_end_utc)``.
    """
    tz = ZoneInfo(timezone_name)
    local_start = datetime.combine(day, time.min, tzinfo=tz)
    local_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return local_start.astimezone(UTC), local_end.astimezone(UTC)


class PostgresAppointmentRepository(AppointmentRepository):
    """Transaction-scoped PostgreSQL repository for ``Appointment`` aggregates."""

    def __init__(self, conn: SqlSession) -> None:
        """Bind the repository to the caller's active SQL session.

        Args:
            conn: Active transaction-scoped database connection.
        """
        self._conn = conn

    def get(self, clinic_id: UUID, appointment_id: UUID) -> Appointment | None:
        """Retrieve an appointment scoped to ``clinic_id``."""
        row = execute_sql(
            self._conn,
            "SELECT clinic_id, id, patient_id, doctor_id, room_id, "
            "starts_at, ends_at, status, reason_summary, cancellation_reason, "
            "updated_at, version "
            "FROM clinic_app.appointment "
            "WHERE clinic_id = %s AND id = %s",
            (clinic_id, appointment_id),
            context="appointment.get",
        ).fetchone()
        return None if row is None else row_to_appointment(row)

    def _lock_resources(self, appointment: Appointment) -> None:
        """Serialize competing writes before checking the two GiST exclusion indexes."""
        # Always take the doctor lock before the room lock, even on rescheduling.
        for resource, identifier in (
            ("doctor", appointment.doctor_id),
            ("room", appointment.room_id),
        ):
            execute_sql(
                self._conn,
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"appointment:{appointment.clinic_id}:{resource}:{identifier}",),
                context="appointment.lock",
            )

    def add(self, appointment: Appointment) -> None:
        """Persist a new appointment with database exclusion constraints as the final check."""
        self._lock_resources(appointment)
        execute_sql(
            self._conn,
            "INSERT INTO clinic_app.appointment "
            "(clinic_id, id, patient_id, doctor_id, room_id, starts_at, ends_at, "
            "status, reason_summary, cancellation_reason, updated_at, version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                appointment.clinic_id,
                appointment.id,
                appointment.patient_id,
                appointment.doctor_id,
                appointment.room_id,
                appointment.slot.start,
                appointment.slot.end,
                appointment.status.value,
                appointment.reason_summary,
                appointment.cancellation_reason,
                appointment.updated_at,
                appointment.version,
            ),
            context="appointment.add",
        )

    def save(self, appointment: Appointment, *, expected_version: int) -> None:
        """Persist appointment updates atomically with optimistic concurrency check."""
        self._lock_resources(appointment)
        cur = execute_sql(
            self._conn,
            "UPDATE clinic_app.appointment "
            "SET starts_at = %s, ends_at = %s, status = %s, "
            "reason_summary = %s, cancellation_reason = %s, "
            "updated_at = %s, version = version + 1 "
            "WHERE clinic_id = %s AND id = %s AND version = %s",
            (
                appointment.slot.start,
                appointment.slot.end,
                appointment.status.value,
                appointment.reason_summary,
                appointment.cancellation_reason,
                appointment.updated_at,
                appointment.clinic_id,
                appointment.id,
                expected_version,
            ),
            context="appointment.save",
        )
        if cur.rowcount == 0:
            exists = execute_sql(
                self._conn,
                "SELECT 1 FROM clinic_app.appointment WHERE clinic_id = %s AND id = %s",
                (appointment.clinic_id, appointment.id),
                context="appointment.save",
            ).fetchone()
            if exists is None:
                raise NotFoundError(code="NOT_FOUND", message_key="appointment.not_found")
            raise ConcurrencyError(
                code="STALE_VERSION",
                message_key="appointment.stale_version",
            )

    def find_overlaps(
        self,
        clinic_id: UUID,
        slot: TimeSlot,
        *,
        doctor_id: UUID | None,
        room_id: UUID | None,
        exclude_id: UUID | None = None,
    ) -> tuple[Appointment, ...]:
        """Return active appointments overlapping ``slot`` for doctor and/or room."""
        if doctor_id is None and room_id is None:
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="scheduling.overlap_filter_required",
            )
        rows = execute_sql(
            self._conn,
            "SELECT clinic_id, id, patient_id, doctor_id, room_id, "
            "starts_at, ends_at, status, reason_summary, cancellation_reason, "
            "updated_at, version "
            "FROM clinic_app.appointment "
            "WHERE clinic_id = %s "
            "AND status IN ('SCHEDULED', 'CHECKED_IN') "
            "AND tstzrange(starts_at, ends_at, '[)') && tstzrange(%s, %s, '[)') "
            "AND ((%s::uuid IS NOT NULL AND doctor_id = %s::uuid) "
            "OR (%s::uuid IS NOT NULL AND room_id = %s::uuid)) "
            "AND (%s::uuid IS NULL OR id <> %s::uuid) "
            "ORDER BY starts_at ASC, id ASC",
            (
                clinic_id,
                slot.start,
                slot.end,
                doctor_id,
                doctor_id,
                room_id,
                room_id,
                exclude_id,
                exclude_id,
            ),
            context="appointment.find_overlaps",
        ).fetchall()
        return tuple(row_to_appointment(r) for r in rows)

    def list_for_doctor(
        self,
        clinic_id: UUID,
        doctor_id: UUID,
        day: date,
        page: PageRequest,
    ) -> Page[AppointmentSummary]:
        """Return a keyset-paginated doctor schedule for a clinic-local day."""
        limit = page.limit
        clinic_row = execute_sql(
            self._conn,
            "SELECT timezone FROM clinic_app.clinic WHERE id = %s",
            (clinic_id,),
            context="appointment.list_for_doctor",
        ).fetchone()
        if clinic_row is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinic.not_found")
        day_start, day_end = _clinic_day_bounds_utc(day, str(clinic_row["timezone"]))
        keyset = KeysetCursor(
            (
                "appointments",
                str(clinic_id),
                str(doctor_id),
                day.isoformat(),
                str(clinic_row["timezone"]),
            ),
            ("starts_at", "id"),
        )
        if page.cursor is None:
            rows = execute_sql(
                self._conn,
                "SELECT id, patient_id, doctor_id, room_id, "
                "starts_at, ends_at, status, version "
                "FROM clinic_app.appointment "
                "WHERE clinic_id = %s AND doctor_id = %s "
                "AND starts_at >= %s AND starts_at < %s "
                "ORDER BY starts_at ASC, id ASC LIMIT %s",
                (clinic_id, doctor_id, day_start, day_end, limit + 1),
                context="appointment.list_for_doctor",
            ).fetchall()
        else:
            last_start, last_id_str = keyset.appointment_position(page.cursor, day_start, day_end)
            rows = execute_sql(
                self._conn,
                "SELECT id, patient_id, doctor_id, room_id, "
                "starts_at, ends_at, status, version "
                "FROM clinic_app.appointment "
                "WHERE clinic_id = %s AND doctor_id = %s "
                "AND starts_at >= %s AND starts_at < %s "
                "AND (starts_at, id) > (%s, %s::uuid) "
                "ORDER BY starts_at ASC, id ASC LIMIT %s",
                (clinic_id, doctor_id, day_start, day_end, last_start, last_id_str, limit + 1),
                context="appointment.list_for_doctor",
            ).fetchall()
        has_more = len(rows) > limit
        items = tuple(row_to_appointment_summary(r) for r in rows[:limit])
        next_cursor = (
            keyset.encode((items[-1].slot.start.isoformat(), str(items[-1].appointment_id)))
            if has_more and items
            else None
        )
        return Page(items=items, next_cursor=next_cursor)


class PostgresSchedulingResources(SchedulingResourcesReader):
    """Transaction-scoped PostgreSQL reader for doctor projections and exceptions."""

    def __init__(self, conn: SqlSession) -> None:
        """Bind the reader to the caller's active SQL session.

        Args:
            conn: Active transaction-scoped database connection.
        """
        self._conn = conn

    def list_doctors(
        self, clinic_id: UUID, page: PageRequest, *, staff_id: UUID | None = None
    ) -> Page[BookingResource]:
        """Return a stable keyset-paginated list of active clinic doctors."""
        keyset = KeysetCursor(
            ("active_doctors", str(clinic_id), str(staff_id)), ("family_name", "given_name", "id")
        )
        limit = page.limit
        if page.cursor is None:
            rows = execute_sql(
                self._conn,
                "SELECT d.id, p.given_name, p.family_name, d.specialty "
                "FROM clinic_app.doctor d "
                "JOIN clinic_app.staff s ON s.clinic_id = d.clinic_id AND s.id = d.staff_id "
                "JOIN clinic_app.person p ON p.id = s.person_id "
                "WHERE d.clinic_id = %s AND d.active = TRUE AND s.active = TRUE "
                "AND (%s::uuid IS NULL OR d.staff_id = %s::uuid) "
                "ORDER BY p.family_name ASC, p.given_name ASC, d.id ASC LIMIT %s",
                (clinic_id, staff_id, staff_id, limit + 1),
                context="scheduling.list_doctors",
            ).fetchall()
        else:
            last_family, last_given, last_id = keyset.decode(page.cursor)
            rows = execute_sql(
                self._conn,
                "SELECT d.id, p.given_name, p.family_name, d.specialty "
                "FROM clinic_app.doctor d "
                "JOIN clinic_app.staff s ON s.clinic_id = d.clinic_id AND s.id = d.staff_id "
                "JOIN clinic_app.person p ON p.id = s.person_id "
                "WHERE d.clinic_id = %s AND d.active = TRUE AND s.active = TRUE "
                "AND (%s::uuid IS NULL OR d.staff_id = %s::uuid) "
                "AND (p.family_name, p.given_name, d.id) > (%s, %s, %s::uuid) "
                "ORDER BY p.family_name ASC, p.given_name ASC, d.id ASC LIMIT %s",
                (clinic_id, staff_id, staff_id, last_family, last_given, last_id, limit + 1),
                context="scheduling.list_doctors",
            ).fetchall()
        has_more = len(rows) > limit
        slice_rows = rows[:limit]
        items = tuple(
            BookingResource(
                id=as_uuid(r["id"]),
                label=f"Dr. {r['given_name']} {r['family_name']} ({r['specialty']})",
            )
            for r in slice_rows
        )
        next_cursor = (
            keyset.encode(
                (
                    str(slice_rows[-1]["family_name"]),
                    str(slice_rows[-1]["given_name"]),
                    str(items[-1].id),
                )
            )
            if has_more and slice_rows
            else None
        )
        return Page(items=items, next_cursor=next_cursor)

    def find_exceptions(
        self,
        clinic_id: UUID,
        slot: TimeSlot,
        *,
        doctor_id: UUID,
        room_id: UUID,
    ) -> tuple[ScheduleException, ...]:
        """Return doctor or room exceptions overlapping ``slot``."""
        doc_rows = execute_sql(
            self._conn,
            "SELECT doctor_id, starts_at, ends_at, reason_code "
            "FROM clinic_app.doctor_exception "
            "WHERE clinic_id = %s AND doctor_id = %s "
            "AND tstzrange(starts_at, ends_at, '[)') && tstzrange(%s, %s, '[)')",
            (clinic_id, doctor_id, slot.start, slot.end),
            context="scheduling.find_exceptions",
        ).fetchall()
        room_rows = execute_sql(
            self._conn,
            "SELECT room_id, starts_at, ends_at, reason_code "
            "FROM clinic_app.room_exception "
            "WHERE clinic_id = %s AND room_id = %s "
            "AND tstzrange(starts_at, ends_at, '[)') && tstzrange(%s, %s, '[)')",
            (clinic_id, room_id, slot.start, slot.end),
            context="scheduling.find_exceptions",
        ).fetchall()
        return tuple(
            row_to_schedule_exception(r, resource_field="doctor_id") for r in doc_rows
        ) + tuple(row_to_schedule_exception(r, resource_field="room_id") for r in room_rows)
