"""PostgreSQL repositories for Clinic and Room aggregates."""

from __future__ import annotations

from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.ports.facilities import ClinicRepository, RoomRepository
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.shared.errors import ConcurrencyError, NotFoundError
from clinic_management.infrastructure.persistence._scheduling_sql import (
    SqlSession,
    decode_keyset_cursor,
    encode_keyset_cursor,
    execute_sql,
    row_to_clinic,
    row_to_room,
)


class PostgresClinicRepository(ClinicRepository):
    """Transaction-scoped PostgreSQL repository for ``Clinic`` aggregates."""

    def __init__(self, conn: SqlSession) -> None:
        """Bind the repository to the caller's active SQL session.

        Args:
            conn: Active transaction-scoped database connection.
        """
        self._conn = conn

    def get(self, clinic_id: UUID) -> Clinic | None:
        """Retrieve a clinic and its opening periods by identifier."""
        row = execute_sql(
            self._conn,
            "SELECT id, name, timezone, currency, phone, email, "
            "address_line1, city, region, postal_code, country_code, active, version "
            "FROM clinic_app.clinic WHERE id = %s",
            (clinic_id,),
            context="clinic.get",
        ).fetchone()
        if row is None:
            return None
        periods = execute_sql(
            self._conn,
            "SELECT weekday, opens_at, closes_at "
            "FROM clinic_app.opening_period "
            "WHERE clinic_id = %s ORDER BY weekday ASC, opens_at ASC",
            (clinic_id,),
            context="clinic.get",
        ).fetchall()
        return row_to_clinic(row, periods)

    def add(self, clinic: Clinic) -> None:
        """Persist a new clinic and its opening periods."""
        addr = clinic.address
        execute_sql(
            self._conn,
            "INSERT INTO clinic_app.clinic "
            "(id, name, timezone, currency, phone, email, "
            "address_line1, city, region, postal_code, country_code, active, version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                clinic.id,
                clinic.name,
                clinic.timezone,
                clinic.currency,
                clinic.contact.phone,
                clinic.contact.email,
                None if addr is None else addr.line1,
                None if addr is None else addr.city,
                None if addr is None else addr.region,
                None if addr is None else addr.postal_code,
                None if addr is None else addr.country_code,
                clinic.active,
                clinic.version,
            ),
            context="clinic.add",
        )
        self._insert_periods(clinic, context="clinic.add")

    def save(self, clinic: Clinic, *, expected_version: int) -> None:
        """Persist clinic changes with optimistic concurrency verification."""
        addr = clinic.address
        cur = execute_sql(
            self._conn,
            "UPDATE clinic_app.clinic "
            "SET name = %s, timezone = %s, currency = %s, phone = %s, email = %s, "
            "address_line1 = %s, city = %s, region = %s, postal_code = %s, "
            "country_code = %s, active = %s, version = version + 1 "
            "WHERE id = %s AND version = %s",
            (
                clinic.name,
                clinic.timezone,
                clinic.currency,
                clinic.contact.phone,
                clinic.contact.email,
                None if addr is None else addr.line1,
                None if addr is None else addr.city,
                None if addr is None else addr.region,
                None if addr is None else addr.postal_code,
                None if addr is None else addr.country_code,
                clinic.active,
                clinic.id,
                expected_version,
            ),
            context="clinic.save",
        )
        if cur.rowcount == 0:
            exists = execute_sql(
                self._conn,
                "SELECT 1 FROM clinic_app.clinic WHERE id = %s",
                (clinic.id,),
                context="clinic.save",
            ).fetchone()
            if exists is None:
                raise NotFoundError(code="NOT_FOUND", message_key="clinic.not_found")
            raise ConcurrencyError(code="STALE_VERSION", message_key="clinic.stale_version")
        execute_sql(
            self._conn,
            "DELETE FROM clinic_app.opening_period WHERE clinic_id = %s",
            (clinic.id,),
            context="clinic.save",
        )
        self._insert_periods(clinic, context="clinic.save")

    def _insert_periods(self, clinic: Clinic, *, context: str) -> None:
        """Insert all weekly opening periods for a clinic."""
        for period in clinic.opening_hours.periods:
            execute_sql(
                self._conn,
                "INSERT INTO clinic_app.opening_period "
                "(clinic_id, weekday, opens_at, closes_at) VALUES (%s, %s, %s, %s)",
                (clinic.id, period.weekday, period.opens_at, period.closes_at),
                context=context,
            )


class PostgresRoomRepository(RoomRepository):
    """Transaction-scoped PostgreSQL repository for ``Room`` entities."""

    def __init__(self, conn: SqlSession) -> None:
        """Bind the repository to the caller's active SQL session.

        Args:
            conn: Active transaction-scoped database connection.
        """
        self._conn = conn

    def get(self, clinic_id: UUID, room_id: UUID) -> Room | None:
        """Retrieve a room scoped to ``clinic_id``."""
        row = execute_sql(
            self._conn,
            "SELECT clinic_id, id, number, kind, capacity, status, status_reason, version "
            "FROM clinic_app.room WHERE clinic_id = %s AND id = %s",
            (clinic_id, room_id),
            context="room.get",
        ).fetchone()
        return None if row is None else row_to_room(row)

    def add(self, room: Room) -> None:
        """Persist a new room within its clinic."""
        execute_sql(
            self._conn,
            "INSERT INTO clinic_app.room "
            "(clinic_id, id, number, kind, capacity, status, status_reason, version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                room.clinic_id,
                room.id,
                room.number,
                room.kind.value,
                room.capacity,
                room.status.value,
                room.status_reason,
                room.version,
            ),
            context="room.add",
        )

    def list_active(self, clinic_id: UUID, page: PageRequest) -> Page[Room]:
        """Return a stable keyset-paginated page of active rooms for ``clinic_id``."""
        limit = page.limit
        if page.cursor is None:
            rows = execute_sql(
                self._conn,
                "SELECT clinic_id, id, number, kind, capacity, status, status_reason, version "
                "FROM clinic_app.room "
                "WHERE clinic_id = %s AND status = 'ACTIVE' "
                "ORDER BY number ASC, id ASC LIMIT %s",
                (clinic_id, limit + 1),
                context="room.list_active",
            ).fetchall()
        else:
            last_number, last_id_str = decode_keyset_cursor(page.cursor, expected_parts=2)
            rows = execute_sql(
                self._conn,
                "SELECT clinic_id, id, number, kind, capacity, status, status_reason, version "
                "FROM clinic_app.room "
                "WHERE clinic_id = %s AND status = 'ACTIVE' "
                "AND (number, id) > (%s, %s::uuid) "
                "ORDER BY number ASC, id ASC LIMIT %s",
                (clinic_id, last_number, last_id_str, limit + 1),
                context="room.list_active",
            ).fetchall()
        has_more = len(rows) > limit
        items = tuple(row_to_room(r) for r in rows[:limit])
        next_cursor = (
            encode_keyset_cursor((items[-1].number, str(items[-1].id)))
            if has_more and items
            else None
        )
        return Page(items=items, next_cursor=next_cursor)

    def save(self, room: Room, *, expected_version: int) -> None:
        """Persist room updates with optimistic concurrency verification."""
        cur = execute_sql(
            self._conn,
            "UPDATE clinic_app.room "
            "SET number = %s, kind = %s, capacity = %s, status = %s, "
            "status_reason = %s, version = version + 1 "
            "WHERE clinic_id = %s AND id = %s AND version = %s",
            (
                room.number,
                room.kind.value,
                room.capacity,
                room.status.value,
                room.status_reason,
                room.clinic_id,
                room.id,
                expected_version,
            ),
            context="room.save",
        )
        if cur.rowcount == 0:
            exists = execute_sql(
                self._conn,
                "SELECT 1 FROM clinic_app.room WHERE clinic_id = %s AND id = %s",
                (room.clinic_id, room.id),
                context="room.save",
            ).fetchone()
            if exists is None:
                raise NotFoundError(code="NOT_FOUND", message_key="room.not_found")
            raise ConcurrencyError(code="STALE_VERSION", message_key="room.stale_version")
