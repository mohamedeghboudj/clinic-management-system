"""PostgreSQL two-connection race and constraint tests for Sprint 2 scheduling.

Requires ``TEST_DATABASE_URL`` pointing to an isolated migrated PostgreSQL
database containing the ``clinic_app`` schema.  Skipped automatically when
no test database URL is configured.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time
from threading import Barrier
from typing import Protocol, cast
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.enums import RoomType
from clinic_management.domain.facilities.opening_hours import OpeningHours, OpeningPeriod
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ConcurrencyError, ConflictError, ValidationError
from clinic_management.domain.shared.time_slot import TimeSlot
from clinic_management.infrastructure.persistence._scheduling_sql import SqlSession
from clinic_management.infrastructure.persistence.facilities_repo import (
    PostgresClinicRepository,
    PostgresRoomRepository,
)
from clinic_management.infrastructure.persistence.scheduling_repo import (
    PostgresAppointmentRepository,
    PostgresSchedulingResources,
)

pytestmark = pytest.mark.integration


class _PgConn(SqlSession, Protocol):
    """Minimal psycopg connection protocol used by the integration test."""

    def commit(self) -> None:
        """Commit the active transaction."""
        ...

    def rollback(self) -> None:
        """Roll back the active transaction."""
        ...

    def close(self) -> None:
        """Close the database connection."""
        ...


def _require_db_url() -> str:
    """Return isolated test database URL or skip."""
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_DATABASE_URL not set; skipping PostgreSQL concurrency tests")
    return url


def _connect(url: str) -> _PgConn:
    """Open a psycopg dict_row connection without autocommit."""
    import psycopg
    from psycopg.rows import dict_row

    return cast("_PgConn", psycopg.connect(url, row_factory=dict_row))


def _seed_fixture(
    conn: _PgConn,
    *,
    clinic_id: UUID,
    room_ids: tuple[UUID, UUID],
    person_ids: tuple[UUID, UUID, UUID],
    staff_ids: tuple[UUID, UUID],
    doctor_ids: tuple[UUID, UUID],
    patient_id: UUID,
) -> None:
    """Insert clinic, rooms, persons, staff, doctors and patient in FK order."""
    hours = OpeningHours(
        timezone="UTC",
        periods=(OpeningPeriod(weekday=0, opens_at=time(8), closes_at=time(17)),),
    )
    PostgresClinicRepository(conn).add(
        Clinic(
            id=clinic_id,
            name="Race Clinic",
            contact=ContactInfo(email="race@example.invalid"),
            timezone="UTC",
            currency="DZD",
            opening_hours=hours,
        )
    )
    room_repo = PostgresRoomRepository(conn)
    for idx, room_id in enumerate(room_ids, start=1):
        room_repo.add(
            Room(
                id=room_id,
                clinic_id=clinic_id,
                number=f"R-{idx}",
                kind=RoomType.CONSULTATION,
                capacity=1,
            )
        )
    for idx, pid in enumerate(person_ids, start=1):
        conn.execute(
            "INSERT INTO clinic_app.person (id, given_name, family_name, version) "
            "VALUES (%s, %s, %s, 0)",
            (pid, f"Test{idx}", "Synthetic"),
        )
    conn.execute(
        "INSERT INTO clinic_app.patient (clinic_id, id, person_id, patient_number, version) "
        "VALUES (%s, %s, %s, %s, 0)",
        (clinic_id, patient_id, person_ids[2], f"P-{patient_id.hex[:8]}"),
    )
    for idx, (sid, pid, did) in enumerate(
        zip(staff_ids, person_ids[:2], doctor_ids, strict=True), start=1
    ):
        conn.execute(
            "INSERT INTO clinic_app.staff "
            "(clinic_id, id, person_id, staff_number, hired_on, active, version) "
            "VALUES (%s, %s, %s, %s, %s, TRUE, 0)",
            (clinic_id, sid, pid, f"S-{sid.hex[:8]}", date(2025, 1, idx)),
        )
        conn.execute(
            "INSERT INTO clinic_app.doctor "
            "(clinic_id, id, staff_id, specialty, licence_number, active, version) "
            "VALUES (%s, %s, %s, %s, %s, TRUE, 0)",
            (clinic_id, did, sid, "General", f"LIC-{did.hex[:8]}"),
        )
    conn.commit()


def _cleanup_fixture(conn: _PgConn, *, clinic_id: UUID, person_ids: Sequence[UUID]) -> None:
    """Remove seeded fixture rows in reverse foreign-key order."""
    conn.execute("DELETE FROM clinic_app.appointment WHERE clinic_id = %s", (clinic_id,))
    conn.execute("DELETE FROM clinic_app.room WHERE clinic_id = %s", (clinic_id,))
    conn.execute("DELETE FROM clinic_app.doctor WHERE clinic_id = %s", (clinic_id,))
    conn.execute("DELETE FROM clinic_app.staff WHERE clinic_id = %s", (clinic_id,))
    conn.execute("DELETE FROM clinic_app.patient WHERE clinic_id = %s", (clinic_id,))
    conn.execute("DELETE FROM clinic_app.opening_period WHERE clinic_id = %s", (clinic_id,))
    conn.execute("DELETE FROM clinic_app.clinic WHERE id = %s", (clinic_id,))
    for pid in person_ids:
        conn.execute("DELETE FROM clinic_app.person WHERE id = %s", (pid,))
    conn.commit()


def _race_two_inserts(
    url: str,
    *,
    clinic_id: UUID,
    patient_id: UUID,
    pairs: tuple[tuple[UUID, UUID], tuple[UUID, UUID]],
    slot: TimeSlot,
) -> tuple[list[str], list[UUID]]:
    """Synchronize two worker connections with a Barrier to race two inserts."""
    barrier = Barrier(2)

    def _worker(doctor_id: UUID, room_id: UUID) -> tuple[str, UUID | None]:
        """Attempt one appointment insert after synchronizing on the barrier."""
        conn = _connect(url)
        appt_id = uuid4()
        try:
            barrier.wait(timeout=5)
            appt = Appointment(
                id=appt_id,
                clinic_id=clinic_id,
                patient_id=patient_id,
                doctor_id=doctor_id,
                room_id=room_id,
                slot=slot,
                updated_at=slot.start,
            )
            PostgresAppointmentRepository(conn).add(appt)
            conn.commit()
            return ("ok", appt_id)
        except ConflictError as exc:
            conn.rollback()
            return (exc.code, None)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda p: _worker(p[0], p[1]), pairs))
    outcomes = [r[0] for r in results]
    created = [r[1] for r in results if r[1] is not None]
    return outcomes, created


def _verify_pagination(conn: SqlSession, clinic_id: UUID, doctor_id: UUID, day: date) -> None:
    """Resume each live query and reject a room cursor on the schedule endpoint."""
    first = PageRequest(limit=1)
    rooms = PostgresRoomRepository(conn)
    room_page = rooms.list_active(clinic_id, first)
    assert room_page.next_cursor
    after_room = PageRequest(cursor=room_page.next_cursor)
    assert rooms.list_active(clinic_id, after_room).items[0].id != room_page.items[0].id

    resources = PostgresSchedulingResources(conn)
    doctors = resources.list_doctors(clinic_id, first)
    assert doctors.next_cursor
    after_doctor = PageRequest(cursor=doctors.next_cursor)
    assert resources.list_doctors(clinic_id, after_doctor).items[0].id != doctors.items[0].id

    appointments = PostgresAppointmentRepository(conn)
    with pytest.raises(ValidationError) as invalid:
        appointments.list_for_doctor(clinic_id, doctor_id, day, after_room)
    assert invalid.value.message_key == "paging.cursor.invalid"
    schedule = appointments.list_for_doctor(clinic_id, doctor_id, day, first)
    assert schedule.next_cursor
    following = appointments.list_for_doctor(
        clinic_id, doctor_id, day, PageRequest(cursor=schedule.next_cursor)
    )
    assert following.items[0].appointment_id != schedule.items[0].appointment_id


def _verify_release_adjacent_and_stale(
    url: str,
    *,
    clinic_id: UUID,
    patient_id: UUID,
    doctor_id: UUID,
    room_id: UUID,
    winner_id: UUID,
    slot_1: TimeSlot,
) -> None:
    """Verify cancellation release, adjacent slot booking and stale-version rejection."""
    conn_verify = _connect(url)
    try:
        repo = PostgresAppointmentRepository(conn_verify)
        winner = repo.get(clinic_id, winner_id)
        assert winner is not None
        assert winner.version == 0

        winner.cancel("Released for rebooking", at=slot_1.start)
        repo.save(winner, expected_version=0)
        conn_verify.commit()

        rebooked = Appointment(
            id=uuid4(),
            clinic_id=clinic_id,
            patient_id=patient_id,
            doctor_id=doctor_id,
            room_id=room_id,
            slot=slot_1,
            updated_at=slot_1.start,
        )
        repo.add(rebooked)
        adj = Appointment(
            id=uuid4(),
            clinic_id=clinic_id,
            patient_id=patient_id,
            doctor_id=doctor_id,
            room_id=room_id,
            slot=TimeSlot(
                start=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
                end=datetime(2026, 11, 9, 10, 0, tzinfo=UTC),
            ),
            updated_at=slot_1.end,
        )
        repo.add(adj)
        conn_verify.commit()
        _verify_pagination(conn_verify, clinic_id, doctor_id, slot_1.start.date())

        with pytest.raises(ConcurrencyError) as stale_exc:
            repo.save(winner, expected_version=0)
        assert stale_exc.value.code == "STALE_VERSION"
        conn_verify.rollback()

        persisted = cast("Appointment", repo.get(clinic_id, winner.id))
        assert persisted.version == 1
        assert persisted.status is AppointmentStatus.CANCELLED
        assert persisted.cancellation_reason == "Released for rebooking"
    finally:
        conn_verify.close()


def test_postgres_concurrent_doctor_and_room_races() -> None:
    """Race two separate connections over same doctor, same room, adjacent and stale save."""
    url = _require_db_url()
    clinic_id = uuid4()
    room_a, room_b = uuid4(), uuid4()
    doc_a, doc_b = uuid4(), uuid4()
    staff_a, staff_b = uuid4(), uuid4()
    person_ids = (uuid4(), uuid4(), uuid4())
    patient_id = uuid4()

    conn_setup = _connect(url)
    try:
        _seed_fixture(
            conn_setup,
            clinic_id=clinic_id,
            room_ids=(room_a, room_b),
            person_ids=person_ids,
            staff_ids=(staff_a, staff_b),
            doctor_ids=(doc_a, doc_b),
            patient_id=patient_id,
        )
    finally:
        conn_setup.close()

    try:
        slot_1 = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        doc_outcomes, doc_created = _race_two_inserts(
            url,
            clinic_id=clinic_id,
            patient_id=patient_id,
            pairs=((doc_a, room_a), (doc_a, room_b)),
            slot=slot_1,
        )
        assert sorted(doc_outcomes) == ["APPOINTMENT_OVERLAP", "ok"]
        assert len(doc_created) == 1

        slot_2 = TimeSlot(
            start=datetime(2026, 11, 9, 10, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 10, 30, tzinfo=UTC),
        )
        room_outcomes, room_created = _race_two_inserts(
            url,
            clinic_id=clinic_id,
            patient_id=patient_id,
            pairs=((doc_a, room_a), (doc_b, room_a)),
            slot=slot_2,
        )
        assert sorted(room_outcomes) == ["APPOINTMENT_OVERLAP", "ok"]
        assert len(room_created) == 1

        _verify_release_adjacent_and_stale(
            url,
            clinic_id=clinic_id,
            patient_id=patient_id,
            doctor_id=doc_a,
            room_id=room_a,
            winner_id=doc_created[0],
            slot_1=slot_1,
        )
    finally:
        conn_cleanup = _connect(url)
        try:
            _cleanup_fixture(conn_cleanup, clinic_id=clinic_id, person_ids=person_ids)
        finally:
            conn_cleanup.close()
