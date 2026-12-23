"""Unit tests for PostgreSQL facilities and scheduling repositories."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.enums import RoomStatus, RoomType
from clinic_management.domain.facilities.opening_hours import OpeningHours, OpeningPeriod
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.address import Address
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PersistenceError,
    ValidationError,
)
from clinic_management.domain.shared.time_slot import TimeSlot
from clinic_management.infrastructure.persistence.facilities_repo import (
    PostgresClinicRepository,
    PostgresRoomRepository,
)
from clinic_management.infrastructure.persistence.scheduling_repo import (
    PostgresAppointmentRepository,
    PostgresSchedulingResources,
)


class _DriverError(Exception):
    """Fake driver exception carrying a PostgreSQL SQLSTATE attribute."""

    def __init__(self, sqlstate: str) -> None:
        """Store synthetic SQLSTATE code."""
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@dataclass
class _FakeCursor:
    """In-memory cursor matching ``SqlCursor`` protocol."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    rowcount: int = 0

    def fetchone(self) -> Mapping[str, Any] | None:
        """Return first row or None."""
        return self.rows[0] if self.rows else None

    def fetchall(self) -> Sequence[Mapping[str, Any]]:
        """Return all rows."""
        return tuple(self.rows)


class _QueuedSqlSession:
    """Record executed SQL statements and return queued ``_FakeCursor`` results."""

    def __init__(self) -> None:
        """Initialize empty queue and recorded query list."""
        self.calls: list[tuple[str, Sequence[Any]]] = []
        self.responses: list[_FakeCursor | Exception] = []

    def queue(self, *, rows: list[dict[str, Any]] | None = None, rowcount: int = 1) -> None:
        """Queue a cursor response."""
        self.responses.append(_FakeCursor(rows=rows or [], rowcount=rowcount))

    def queue_error(self, exc: Exception) -> None:
        """Queue an exception to be raised on the next ``execute``."""
        self.responses.append(exc)

    def execute(self, query: str, params: Sequence[Any] = ()) -> _FakeCursor:
        """Record call and return next queued cursor or raise queued error."""
        self.calls.append((query, params))
        if query.startswith("SELECT pg_advisory_xact_lock"):
            return _FakeCursor()
        if not self.responses:
            return _FakeCursor()
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _clinic(cid: UUID) -> Clinic:
    """Build a valid Clinic aggregate."""
    return Clinic(
        id=cid,
        name="Polyclinique",
        contact=ContactInfo(phone="+213550123456"),
        timezone="Africa/Algiers",
        currency="DZD",
        opening_hours=OpeningHours(
            timezone="Africa/Algiers",
            periods=(OpeningPeriod(weekday=0, opens_at=time(8), closes_at=time(17)),),
        ),
        address=Address(line1="1 Rue Didouche", city="Algiers", country_code="DZ"),
    )


class TestPostgresFacilitiesRepositories:
    """Verify SQL queries, optimistic locking and cursor paging for Clinic/Room."""

    def test_clinic_get_add_save_and_errors(self) -> None:
        """Clinic repository loads periods, updates with version check and detects stale."""
        cid = uuid4()
        clinic = _clinic(cid)
        db = _QueuedSqlSession()
        repo = PostgresClinicRepository(db)

        db.queue(
            rows=[
                {
                    "id": cid,
                    "name": clinic.name,
                    "timezone": "Africa/Algiers",
                    "currency": "DZD",
                    "phone": "+213550123456",
                    "email": None,
                    "address_line1": "1 Rue Didouche",
                    "city": "Algiers",
                    "region": None,
                    "postal_code": None,
                    "country_code": "DZ",
                    "active": True,
                    "version": 0,
                }
            ]
        )
        db.queue(rows=[{"weekday": 0, "opens_at": time(8), "closes_at": time(17)}])
        loaded = repo.get(cid)
        assert loaded is not None
        assert loaded.id == cid
        assert len(loaded.opening_hours.periods) == 1

        repo.add(clinic)
        assert "INSERT INTO clinic_app.clinic" in db.calls[-2][0]
        assert "INSERT INTO clinic_app.opening_period" in db.calls[-1][0]

        db.queue(rowcount=0)
        db.queue(rows=[{"?column?": 1}])
        with pytest.raises(ConcurrencyError) as stale:
            repo.save(clinic, expected_version=0)
        assert stale.value.code == "STALE_VERSION"

        db.queue(rowcount=0)
        db.queue(rows=[])
        with pytest.raises(NotFoundError):
            repo.save(clinic, expected_version=0)

    def test_room_get_list_active_and_save(self) -> None:
        """Room repository handles keyset cursor pagination and stale version."""
        cid, rid1, rid2 = uuid4(), uuid4(), uuid4()
        db = _QueuedSqlSession()
        repo = PostgresRoomRepository(db)

        db.queue(
            rows=[
                {
                    "clinic_id": cid,
                    "id": rid1,
                    "number": "C-01",
                    "kind": "CONSULTATION",
                    "capacity": 1,
                    "status": "ACTIVE",
                    "status_reason": None,
                    "version": 0,
                },
                {
                    "clinic_id": cid,
                    "id": rid2,
                    "number": "C-02",
                    "kind": "CONSULTATION",
                    "capacity": 2,
                    "status": "ACTIVE",
                    "status_reason": None,
                    "version": 0,
                },
            ]
        )
        page1 = repo.list_active(cid, PageRequest(limit=1))
        assert len(page1.items) == 1
        assert page1.next_cursor is not None

        db.queue(
            rows=[
                {
                    "clinic_id": cid,
                    "id": rid2,
                    "number": "C-02",
                    "kind": "CONSULTATION",
                    "capacity": 2,
                    "status": "ACTIVE",
                    "status_reason": None,
                    "version": 0,
                }
            ]
        )
        page2 = repo.list_active(cid, PageRequest(limit=1, cursor=page1.next_cursor))
        assert len(page2.items) == 1
        assert page2.next_cursor is None

        room = Room(
            id=rid1,
            clinic_id=cid,
            number="C-01",
            kind=RoomType.CONSULTATION,
            capacity=1,
            status=RoomStatus.ACTIVE,
        )
        repo.add(room)
        db.queue(rowcount=1)
        repo.save(room, expected_version=0)


class TestPostgresSchedulingRepositories:
    """Verify SQLSTATE error translation, day bounds and resource queries."""

    def test_appointment_exclusion_violation_maps_to_overlap_and_other_sqlstates(self) -> None:
        """SQLSTATE 23P01 maps to APPOINTMENT_OVERLAP; 23505/23503/08006/other map cleanly."""
        cid, aid = uuid4(), uuid4()
        appt = Appointment(
            id=aid,
            clinic_id=cid,
            patient_id=uuid4(),
            doctor_id=uuid4(),
            room_id=uuid4(),
            slot=TimeSlot(
                start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
                end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
            ),
            updated_at=datetime(2026, 11, 9, 8, 0, tzinfo=UTC),
        )
        db = _QueuedSqlSession()
        repo = PostgresAppointmentRepository(db)

        db.queue_error(_DriverError("23P01"))
        with pytest.raises(ConflictError) as overlap:
            repo.add(appt)
        assert overlap.value.code == "APPOINTMENT_OVERLAP"

        db.queue_error(_DriverError("23505"))
        with pytest.raises(ConflictError):
            repo.add(appt)

        db.queue_error(_DriverError("23503"))
        with pytest.raises(NotFoundError):
            repo.add(appt)

        db.queue_error(_DriverError("08006"))
        with pytest.raises(DependencyUnavailableError):
            repo.add(appt)

        db.queue_error(_DriverError("XX000"))
        with pytest.raises(PersistenceError):
            repo.add(appt)

    def test_find_overlaps_list_for_doctor_and_resources_reader(self) -> None:
        """Overlap query, clinic-local day bounds, doctor list and exceptions work."""
        cid, did, rid, aid, pid = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
        slot = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        db = _QueuedSqlSession()
        repo = PostgresAppointmentRepository(db)
        resources = PostgresSchedulingResources(db)

        with pytest.raises(ValidationError):
            repo.find_overlaps(cid, slot, doctor_id=None, room_id=None)

        db.queue(
            rows=[
                {
                    "clinic_id": cid,
                    "id": aid,
                    "patient_id": pid,
                    "doctor_id": did,
                    "room_id": rid,
                    "starts_at": slot.start,
                    "ends_at": slot.end,
                    "status": AppointmentStatus.SCHEDULED.value,
                    "reason_summary": None,
                    "cancellation_reason": None,
                    "updated_at": slot.start,
                    "version": 0,
                }
            ]
        )
        overlaps = repo.find_overlaps(cid, slot, doctor_id=did, room_id=rid, exclude_id=uuid4())
        assert len(overlaps) == 1

        # Clinic-local day bounds: Africa/Algiers (UTC+1) -> 2026-11-08T23:00Z..2026-11-09T23:00Z
        db.queue(rows=[{"timezone": "Africa/Algiers"}])
        db.queue(
            rows=[
                {
                    "id": aid,
                    "patient_id": pid,
                    "doctor_id": did,
                    "room_id": rid,
                    "starts_at": slot.start,
                    "ends_at": slot.end,
                    "status": "SCHEDULED",
                    "version": 0,
                }
            ]
        )
        sched = repo.list_for_doctor(cid, did, date(2026, 11, 9), PageRequest(limit=5))
        assert len(sched.items) == 1
        assert db.calls[-1][1][2] == datetime(2026, 11, 8, 23, 0, tzinfo=UTC)

        db.queue(
            rows=[
                {
                    "id": did,
                    "given_name": "Amine",
                    "family_name": "Khelifi",
                    "specialty": "Cardiology",
                }
            ]
        )
        docs = resources.list_doctors(cid, PageRequest(limit=5))
        assert docs.items[0].label == "Dr. Amine Khelifi (Cardiology)"

        db.queue(
            rows=[
                {
                    "doctor_id": did,
                    "starts_at": slot.start,
                    "ends_at": slot.end,
                    "reason_code": "LEAVE",
                }
            ]
        )
        db.queue(rows=[])
        excs = resources.find_exceptions(cid, slot, doctor_id=did, room_id=rid)
        assert len(excs) == 1

    def test_additional_repo_and_sql_mapper_branches(self) -> None:
        """Cover get-miss, save-success, cursor branches and string/cause mappers."""
        from clinic_management.infrastructure.persistence._scheduling_sql import (
            KeysetCursor,
            as_datetime,
            as_time,
            as_uuid,
            sqlstate_of,
        )

        cid, rid = uuid4(), uuid4()
        assert as_uuid(str(cid)) == cid
        assert as_time("08:30:00") == time(8, 30)
        assert as_datetime("2026-11-09T09:00:00+00:00") == datetime(2026, 11, 9, 9, 0, tzinfo=UTC)

        wrapped = RuntimeError("outer")
        wrapped.__cause__ = _DriverError("23P01")
        assert sqlstate_of(wrapped) == "23P01"
        assert sqlstate_of(RuntimeError("plain")) is None

        with pytest.raises(ValidationError):
            KeysetCursor(("rooms",), ("number", "id")).decode("!!!")
        with pytest.raises(ValidationError):
            keyset = KeysetCursor(("rooms",), ("number", "id"))
            keyset.decode(keyset.encode(("only-one",)))

        db = _QueuedSqlSession()
        clinic_repo = PostgresClinicRepository(db)
        room_repo = PostgresRoomRepository(db)

        # Clinic miss and save success
        db.queue(rows=[])
        assert clinic_repo.get(cid) is None
        clinic = _clinic(cid)
        db.queue(rowcount=1)
        clinic_repo.save(clinic, expected_version=0)

        # Room miss, hit, save NotFound/ConcurrencyError
        db.queue(rows=[])
        assert room_repo.get(cid, rid) is None
        db.queue(
            rows=[
                {
                    "clinic_id": cid,
                    "id": rid,
                    "number": "C-01",
                    "kind": "CONSULTATION",
                    "capacity": 1,
                    "status": "ACTIVE",
                    "status_reason": None,
                    "version": 0,
                }
            ]
        )
        assert room_repo.get(cid, rid) is not None
        room = Room(id=rid, clinic_id=cid, number="C-01", kind=RoomType.CONSULTATION, capacity=1)
        db.queue(rowcount=0)
        db.queue(rows=[])
        with pytest.raises(NotFoundError):
            room_repo.save(room, expected_version=0)
        db.queue(rowcount=0)
        db.queue(rows=[{"?column?": 1}])
        with pytest.raises(ConcurrencyError):
            room_repo.save(room, expected_version=0)

    def test_appointment_repo_and_doctor_cursor_branches(self) -> None:
        """Cover appointment get/save branches and cursored doctor/schedule queries."""
        cid, rid = uuid4(), uuid4()
        aid, pid, did = uuid4(), uuid4(), uuid4()
        db = _QueuedSqlSession()
        appt_repo = PostgresAppointmentRepository(db)
        resources = PostgresSchedulingResources(db)

        db.queue(rows=[])
        assert appt_repo.get(cid, aid) is None
        slot = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        appt = Appointment(
            id=aid,
            clinic_id=cid,
            patient_id=pid,
            doctor_id=did,
            room_id=rid,
            slot=slot,
            updated_at=slot.start,
        )
        db.queue(rowcount=1)
        appt_repo.save(appt, expected_version=0)
        assert db.calls[-3][1] == (f"appointment:{cid}:doctor:{did}",)
        assert db.calls[-2][1] == (f"appointment:{cid}:room:{rid}",)
        db.queue(rowcount=0)
        db.queue(rows=[])
        with pytest.raises(NotFoundError):
            appt_repo.save(appt, expected_version=0)
        db.queue(rowcount=0)
        db.queue(rows=[{"?column?": 1}])
        with pytest.raises(ConcurrencyError):
            appt_repo.save(appt, expected_version=0)

        # list_for_doctor missing clinic & cursor branch
        db.queue(rows=[])
        with pytest.raises(NotFoundError):
            appt_repo.list_for_doctor(cid, did, date(2026, 11, 9), PageRequest())
        db.queue(rows=[{"timezone": "UTC"}])
        first = {
            "id": aid,
            "patient_id": pid,
            "doctor_id": did,
            "room_id": rid,
            "starts_at": slot.start,
            "ends_at": slot.end,
            "status": "SCHEDULED",
            "version": 0,
        }
        second = {
            **first,
            "id": uuid4(),
            "starts_at": slot.end,
            "ends_at": slot.end + (slot.end - slot.start),
        }
        db.queue(rows=[first, second])
        day = date(2026, 11, 9)
        cur = appt_repo.list_for_doctor(cid, did, day, PageRequest(limit=1)).next_cursor
        assert cur
        db.queue(rows=[{"timezone": "UTC"}])
        db.queue(rows=[second])
        following = appt_repo.list_for_doctor(cid, did, day, PageRequest(cursor=cur))
        assert following.items[0].slot.start == slot.end
        assert following.next_cursor is None

        # list_doctors cursor branch
        doctor = {"family_name": "Khelifi", "given_name": "Amine", "specialty": "General"}
        db.queue(rows=[{**doctor, "id": did}, {**doctor, "id": uuid4()}])
        doc_cur = resources.list_doctors(cid, PageRequest(limit=1)).next_cursor
        assert doc_cur
        db.queue(rows=[])
        assert resources.list_doctors(cid, PageRequest(cursor=doc_cur)).items == ()
