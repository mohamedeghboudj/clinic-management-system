"""Unit tests for in-memory scheduling fakes in ``tests.support.scheduling_fakes``."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from uuid import uuid4

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.enums import RoomType
from clinic_management.domain.facilities.opening_hours import OpeningHours, OpeningPeriod
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.scheduling_fakes import MemorySchedulingTransaction
from tests.support.store import MemoryStore


def test_memory_facilities_fakes_branches() -> None:
    """Exercise conflict, stale-version and pagination branches in facility fakes."""
    store = MemoryStore()
    cid, rid1, rid2 = uuid4(), uuid4(), uuid4()
    hours = OpeningHours(
        timezone="UTC",
        periods=(OpeningPeriod(weekday=0, opens_at=time(8), closes_at=time(17)),),
    )
    clinic = Clinic(
        id=cid,
        name="C",
        contact=ContactInfo(email="c@example.invalid"),
        timezone="UTC",
        currency="DZD",
        opening_hours=hours,
    )
    room1 = Room(id=rid1, clinic_id=cid, number="R1", kind=RoomType.CONSULTATION, capacity=1)
    room2 = Room(id=rid2, clinic_id=cid, number="R2", kind=RoomType.CONSULTATION, capacity=1)

    with MemorySchedulingTransaction(store, clinic_id=cid) as tx:
        tx.clinics.add(clinic)
        with pytest.raises(ConflictError):
            tx.clinics.add(clinic)
        tx.clinics.save(clinic, expected_version=0)
        with pytest.raises(ConcurrencyError):
            tx.clinics.save(clinic, expected_version=0)

        tx.rooms.add(room1)
        tx.rooms.add(room2)
        with pytest.raises(ConflictError):
            tx.rooms.add(room1)
        page1 = tx.rooms.list_active(cid, PageRequest(limit=1))
        assert page1.next_cursor is not None
        page2 = tx.rooms.list_active(cid, PageRequest(limit=1, cursor=page1.next_cursor))
        assert page2.next_cursor is None
        tx.rooms.save(room1, expected_version=0)
        with pytest.raises(ConcurrencyError):
            tx.rooms.save(room1, expected_version=0)
        tx.rollback()

    with MemorySchedulingTransaction(store, clinic_id=cid) as tx2:
        with pytest.raises(NotFoundError):
            tx2.clinics.save(clinic, expected_version=0)
        with pytest.raises(NotFoundError):
            tx2.rooms.save(room1, expected_version=0)


def test_memory_scheduling_and_people_fakes_branches() -> None:
    """Exercise conflict, stale-version and search branches in appointment/people fakes."""
    store = MemoryStore()
    cid, rid1 = uuid4(), uuid4()
    did, sid, pid, aid = uuid4(), uuid4(), uuid4(), uuid4()
    slot = TimeSlot(
        start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
        end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
    )
    appt = Appointment(
        id=aid,
        clinic_id=cid,
        patient_id=pid,
        doctor_id=did,
        room_id=rid1,
        slot=slot,
        updated_at=slot.start,
    )
    staff = StaffProfile(
        id=sid, clinic_id=cid, person_id=uuid4(), staff_number="S1", hired_on=date(2025, 1, 1)
    )
    doctor = DoctorProfile(
        id=did, clinic_id=cid, staff_id=sid, specialty="Gen", licence_number="L1"
    )
    patient = Patient(id=pid, clinic_id=cid, person_id=uuid4(), patient_number="P1")

    with MemorySchedulingTransaction(store, clinic_id=cid) as tx:
        tx.staff.add(staff)
        tx.staff.add_doctor(doctor)
        tx.staff.save(staff, expected_version=0)
        tx.staff.save_doctor(doctor, expected_version=0)
        assert tx.staff.get(cid, sid) is not None
        tx.patients.add(patient)
        tx.patients.save(patient, expected_version=0)
        assert tx.patients.search(cid, "", PageRequest()).items == ()

        tx.appointments.add(appt)
        with pytest.raises(ConflictError):
            tx.appointments.add(appt)
        with pytest.raises(ValidationError):
            tx.appointments.find_overlaps(cid, slot, doctor_id=None, room_id=None)
        tx.appointments.save(appt, expected_version=0)
        with pytest.raises(ConcurrencyError):
            tx.appointments.save(appt, expected_version=0)
        tx.rollback()

    with MemorySchedulingTransaction(store, clinic_id=cid) as tx2:
        with pytest.raises(NotFoundError):
            tx2.appointments.save(appt, expected_version=0)
