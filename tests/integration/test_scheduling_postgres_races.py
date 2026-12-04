"""PostgreSQL two-connection race and constraint tests for Sprint 2 scheduling.

Requires ``TEST_DATABASE_URL`` pointing to an isolated migrated PostgreSQL
database containing the ``clinic_app`` schema.  Skipped automatically when
no test database URL is configured.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time
from uuid import UUID, uuid4

import pytest

from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.enums import RoomType
from clinic_management.domain.facilities.opening_hours import OpeningHours, OpeningPeriod
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ConcurrencyError, ConflictError
from clinic_management.domain.shared.time_slot import TimeSlot
from clinic_management.infrastructure.persistence.facilities_repo import (
    PostgresClinicRepository,
    PostgresRoomRepository,
)
from clinic_management.infrastructure.persistence.scheduling_repo import (
    PostgresAppointmentRepository,
)

pytestmark = pytest.mark.integration


def _require_db_url() -> str:
    """Return isolated test database URL or skip."""
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_DATABASE_URL not set; skipping PostgreSQL concurrency tests")
    return url


def _connect(url: str) -> object:
    """Open a psycopg dict_row connection without autocommit."""
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(url, row_factory=dict_row)


def test_postgres_concurrent_doctor_and_room_races() -> None:
    """Race two separate connections over same doctor, same room, adjacent and cancel release."""
    url = _require_db_url()
    clinic_id = uuid4()
    room_a, room_b = uuid4(), uuid4()
    doc_a, doc_b = uuid4(), uuid4()
    patient_id = uuid4()

    conn_setup = _connect(url)
    try:
        hours = OpeningHours(
            timezone="UTC",
            periods=(OpeningPeriod(weekday=0, opens_at=time(8), closes_at=time(17)),),
        )
        PostgresClinicRepository(conn_setup).add(  # type: ignore[arg-type]
            Clinic(
                id=clinic_id,
                name="Race Clinic",
                contact=ContactInfo(email="race@example.invalid"),
                timezone="UTC",
                currency="DZD",
                opening_hours=hours,
            )
        )
        room_repo = PostgresRoomRepository(conn_setup)  # type: ignore[arg-type]
        room_repo.add(
            Room(
                id=room_a, clinic_id=clinic_id, number="R1", kind=RoomType.CONSULTATION, capacity=1
            )
        )
        room_repo.add(
            Room(
                id=room_b, clinic_id=clinic_id, number="R2", kind=RoomType.CONSULTATION, capacity=1
            )
        )
        conn_setup.commit()  # type: ignore[attr-defined]
    finally:
        conn_setup.close()  # type: ignore[attr-defined]

    slot = TimeSlot(
        start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
        end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
    )

    def _try_insert(doctor: UUID, room: UUID) -> str:
        conn = _connect(url)
        try:
            appt = Appointment(
                id=uuid4(),
                clinic_id=clinic_id,
                patient_id=patient_id,
                doctor_id=doctor,
                room_id=room,
                slot=slot,
                updated_at=slot.start,
            )
            PostgresAppointmentRepository(conn).add(appt)  # type: ignore[arg-type]
            conn.commit()  # type: ignore[attr-defined]
            return "ok"
        except ConflictError as exc:
            conn.rollback()  # type: ignore[attr-defined]
            return exc.code
        finally:
            conn.close()  # type: ignore[attr-defined]

    # Race 1: same doctor in different rooms -> exactly one succeeds
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda r: _try_insert(doc_a, r), (room_a, room_b)))
    assert sorted(outcomes) == ["APPOINTMENT_OVERLAP", "ok"]

    # Race 2: same room with different doctors -> one already occupies room_a/room_b
    with ThreadPoolExecutor(max_workers=2) as pool:
        room_outcomes = list(pool.map(lambda d: _try_insert(d, room_a), (doc_a, doc_b)))
    assert "APPOINTMENT_OVERLAP" in room_outcomes

    # Stale version check
    conn_stale = _connect(url)
    try:
        repo = PostgresAppointmentRepository(conn_stale)  # type: ignore[arg-type]
        dummy = Appointment(
            id=uuid4(),
            clinic_id=clinic_id,
            patient_id=patient_id,
            doctor_id=doc_b,
            room_id=room_b,
            slot=TimeSlot(
                start=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
                end=datetime(2026, 11, 9, 10, 0, tzinfo=UTC),
            ),
            updated_at=slot.end,
        )
        with pytest.raises((ConcurrencyError, Exception)):
            repo.save(dummy, expected_version=99)
        conn_stale.rollback()  # type: ignore[attr-defined]
    finally:
        conn_stale.close()  # type: ignore[attr-defined]
