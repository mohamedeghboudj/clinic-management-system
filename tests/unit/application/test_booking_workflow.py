"""Unit tests for the BookingService application workflow."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.visit import CommandContext
from clinic_management.application.scheduling.auth import (
    authorize_scheduling,
    default_scheduling_policy,
)
from clinic_management.application.scheduling.service import BookingService
from clinic_management.domain.access.enums import Permission, Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.enums import RoomType
from clinic_management.domain.facilities.opening_hours import OpeningHours, OpeningPeriod
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.person import Person
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.scheduling.availability import ScheduleException
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from clinic_management.domain.shared.events import DomainEvent
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.scheduling_fakes import (
    MemorySchedulingResources,
    MemorySchedulingTransaction,
)
from tests.support.store import MemoryStore


class _RecordingPublisher:
    """Capture published events after commit."""

    def __init__(self) -> None:
        """Initialize an empty delivered list."""
        self.events: list[DomainEvent] = []

    def publish(self, events: Sequence[DomainEvent]) -> None:
        """Record committed events."""
        self.events.extend(events)


def _seed_environment() -> tuple[
    MemoryStore,
    BookingService,
    _RecordingPublisher,
    Principal,
    UUID,
    UUID,
    UUID,
    UUID,
]:
    """Seed a clinic, room, doctor, patient and BookingService for tests."""
    store = MemoryStore()
    clinic_id = UUID(int=1)
    room_id = UUID(int=2)
    doctor_id = UUID(int=3)
    patient_id = UUID(int=4)
    staff_id = UUID(int=5)
    person_doc_id = UUID(int=6)
    person_pat_id = UUID(int=7)
    account_id = UUID(int=8)
    membership_id = UUID(int=9)

    contact = ContactInfo(email="clinic@example.invalid")
    hours = OpeningHours(
        timezone="UTC",
        periods=tuple(
            OpeningPeriod(weekday=d, opens_at=time(8), closes_at=time(17)) for d in range(5)
        ),
    )
    clinic = Clinic(
        id=clinic_id,
        name="Central Clinic",
        contact=contact,
        timezone="UTC",
        currency="DZD",
        opening_hours=hours,
    )
    room = Room(
        id=room_id,
        clinic_id=clinic_id,
        number="C-01",
        kind=RoomType.CONSULTATION,
        capacity=1,
    )
    doc_person = Person(
        id=person_doc_id, given_name="Amine", family_name="Khelifi", contact=contact
    )
    pat_person = Person(
        id=person_pat_id, given_name="Sara", family_name="Mansouri", contact=contact
    )
    staff = StaffProfile(
        id=staff_id,
        clinic_id=clinic_id,
        person_id=person_doc_id,
        staff_number="S-001",
        hired_on=date(2025, 1, 10),
    )
    doctor = DoctorProfile(
        id=doctor_id,
        clinic_id=clinic_id,
        staff_id=staff_id,
        specialty="Cardiology",
        licence_number="LIC-100",
    )
    patient = Patient(
        id=patient_id,
        clinic_id=clinic_id,
        person_id=person_pat_id,
        patient_number="P-001",
    )
    store.replace_collection("clinics", {clinic_id: clinic})
    store.replace_collection("rooms", {room_id: room})
    store.replace_collection("people", {person_doc_id: doc_person, person_pat_id: pat_person})
    store.replace_collection("staff", {staff_id: staff})
    store.replace_collection("doctors", {doctor_id: doctor})
    store.replace_collection("patients", {patient_id: patient})

    clock = FrozenClock(current=datetime(2026, 11, 9, 8, 30, tzinfo=UTC))
    ids = SequenceIdGenerator([UUID(int=100 + i) for i in range(50)])
    publisher = _RecordingPublisher()
    service = BookingService(
        lambda *, clinic_id: MemorySchedulingTransaction(store, clinic_id=clinic_id),
        clock,
        ids,
        publisher=publisher,
        resources_reader=lambda tx: tx.resources,  # type: ignore[attr-defined]
    )
    principal = Principal(
        account_id=account_id,
        clinic_id=clinic_id,
        membership_id=membership_id,
        staff_id=staff_id,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    return store, service, publisher, principal, clinic_id, patient_id, doctor_id, room_id


def _ctx(principal: Principal, key_int: int = 500) -> CommandContext:
    """Create a deterministic CommandContext."""
    return CommandContext(principal=principal, key=UUID(int=key_int), correlation_id=uuid4())


def test_schedule_read_rejects_other_clinic_before_role_grants() -> None:
    """A valid in-clinic reader cannot apply that grant to another clinic."""
    _, _, _, actor, clinic, _, _, _ = _seed_environment()
    policy = default_scheduling_policy()
    authorize_scheduling(policy, actor, Permission.APPOINTMENT_READ, resource_clinic_id=clinic)
    with pytest.raises(PermissionDeniedError) as denied:
        authorize_scheduling(policy, actor, Permission.APPOINTMENT_READ, resource_clinic_id=uuid4())
    assert denied.value.code == "ACCESS_DENIED"


class TestBookingWorkflow:
    """End-to-end unit tests for BookingService."""

    def test_book_check_in_complete_and_schedule(self) -> None:
        """Booking, check-in, completion and day schedule succeed in sequence."""
        _store, service, publisher, principal, _cid, pid, did, rid = _seed_environment()
        slot = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        book_rcpt = service.book(
            _ctx(principal, 1), patient_id=pid, doctor_id=did, room_id=rid, slot=slot
        )
        assert book_rcpt.operation == "BookingWorkflow.book"
        assert book_rcpt.resource_version == 0

        checkin_rcpt = service.check_in(
            _ctx(principal, 2), appointment_id=book_rcpt.resource_id, expected_version=0
        )
        assert checkin_rcpt.resource_version == 1

        complete_rcpt = service.complete(
            _ctx(principal, 3), appointment_id=book_rcpt.resource_id, expected_version=1
        )
        assert complete_rcpt.resource_version == 2

        page = service.schedule(principal, doctor_id=did, day=date(2026, 11, 9), page=PageRequest())
        assert len(page.items) == 1
        assert page.items[0].status is AppointmentStatus.COMPLETED
        assert page.items[0].version == 2
        assert len(publisher.events) == 2

    def test_idempotent_replay_returns_same_receipt_and_mismatch_conflicts(self) -> None:
        """Replaying identical payload returns cached receipt; altered payload conflicts."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        slot = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        ctx = _ctx(principal, 10)
        first = service.book(ctx, patient_id=pid, doctor_id=did, room_id=rid, slot=slot)
        replay = service.book(ctx, patient_id=pid, doctor_id=did, room_id=rid, slot=slot)
        assert replay == first

        other_slot = TimeSlot(
            start=datetime(2026, 11, 9, 10, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 10, 30, tzinfo=UTC),
        )
        with pytest.raises(ConflictError) as exc_info:
            service.book(ctx, patient_id=pid, doctor_id=did, room_id=rid, slot=other_slot)
        assert exc_info.value.code == "IDEMPOTENCY_KEY_REUSED"

    def test_overlap_rejected_and_adjacent_allowed(self) -> None:
        """Overlapping slot raises APPOINTMENT_OVERLAP while adjacent slot succeeds."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        s1 = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        s_overlap = TimeSlot(
            start=datetime(2026, 11, 9, 9, 15, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 45, tzinfo=UTC),
        )
        s_adj = TimeSlot(
            start=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
            end=datetime(2026, 11, 9, 10, 0, tzinfo=UTC),
        )
        service.book(_ctx(principal, 20), patient_id=pid, doctor_id=did, room_id=rid, slot=s1)
        with pytest.raises(ConflictError) as exc_info:
            service.book(
                _ctx(principal, 21), patient_id=pid, doctor_id=did, room_id=rid, slot=s_overlap
            )
        assert exc_info.value.code == "APPOINTMENT_OVERLAP"

        adj_rcpt = service.book(
            _ctx(principal, 22), patient_id=pid, doctor_id=did, room_id=rid, slot=s_adj
        )
        assert adj_rcpt.resource_version == 0

    def test_cancel_releases_slot_and_reschedule_is_atomic(self) -> None:
        """Cancelling frees the slot; rescheduling moves atomically and checks version."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        s1 = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        s2 = TimeSlot(
            start=datetime(2026, 11, 9, 11, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 11, 30, tzinfo=UTC),
        )
        b1 = service.book(_ctx(principal, 30), patient_id=pid, doctor_id=did, room_id=rid, slot=s1)
        r1 = service.reschedule(
            _ctx(principal, 31), appointment_id=b1.resource_id, slot=s2, expected_version=0
        )
        assert r1.resource_version == 1

        with pytest.raises(ConcurrencyError) as stale_exc:
            service.cancel(
                _ctx(principal, 32),
                appointment_id=b1.resource_id,
                reason="late",
                expected_version=0,
            )
        assert stale_exc.value.code == "STALE_VERSION"

        c1 = service.cancel(
            _ctx(principal, 33),
            appointment_id=b1.resource_id,
            reason="Patient called",
            expected_version=1,
        )
        assert c1.resource_version == 2

        rebooked = service.book(
            _ctx(principal, 34), patient_id=pid, doctor_id=did, room_id=rid, slot=s2
        )
        assert rebooked.resource_id != b1.resource_id

    def test_resources_outside_hours_and_exceptions(self) -> None:
        """Resources list doctors/rooms; outside opening hours and exceptions are rejected."""
        store, service, _pub, principal, cid, pid, did, rid = _seed_environment()
        doctors = service.resources(principal, kind="doctor", page=PageRequest())
        rooms = service.resources(principal, kind="room", page=PageRequest())
        assert len(doctors.items) == 1
        assert len(rooms.items) == 1

        after_hours = TimeSlot(
            start=datetime(2026, 11, 9, 18, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 18, 30, tzinfo=UTC),
        )
        with pytest.raises(ValidationError):
            service.book(
                _ctx(principal, 40), patient_id=pid, doctor_id=did, room_id=rid, slot=after_hours
            )

        exc_slot = TimeSlot(
            start=datetime(2026, 11, 9, 10, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 10, 30, tzinfo=UTC),
        )
        MemorySchedulingResources.add_exception(
            store, cid, ScheduleException(resource_id=did, slot=exc_slot, reason_code="LEAVE")
        )
        with pytest.raises(ConflictError) as exc_err:
            service.book(
                _ctx(principal, 41), patient_id=pid, doctor_id=did, room_id=rid, slot=exc_slot
            )
        assert exc_err.value.code == "APPOINTMENT_OVERLAP"

    def test_out_of_service_room_archived_patient_and_denied_role(self) -> None:
        """Out-of-service room, archived patient, missing appointment and denied roles fail."""
        store, service, _pub, principal, cid, pid, did, rid = _seed_environment()
        slot = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        rooms = store.read_collection("rooms")
        room = rooms[rid]
        assert isinstance(room, Room)
        room.mark_out_of_service("Cleaning")
        store.replace_collection("rooms", {rid: room})
        with pytest.raises(ValidationError):
            service.book(_ctx(principal, 50), patient_id=pid, doctor_id=did, room_id=rid, slot=slot)

        nurse = Principal(
            account_id=uuid4(),
            clinic_id=cid,
            membership_id=uuid4(),
            staff_id=uuid4(),
            patient_id=None,
            roles=frozenset({Role.NURSE}),
            auth_version=1,
        )
        with pytest.raises(PermissionDeniedError):
            service.book(_ctx(nurse, 51), patient_id=pid, doctor_id=did, room_id=rid, slot=slot)

        with pytest.raises(NotFoundError):
            service.check_in(_ctx(principal, 52), appointment_id=uuid4(), expected_version=0)

        # Invalid transition: complete before check-in
        room.restore_service()
        store.replace_collection("rooms", {rid: room})
        booked = service.book(
            _ctx(principal, 53), patient_id=pid, doctor_id=did, room_id=rid, slot=slot
        )
        with pytest.raises(InvalidTransitionError):
            service.complete(
                _ctx(principal, 54), appointment_id=booked.resource_id, expected_version=0
            )

    def test_missing_or_inactive_clinic_doctor_patient_and_reader_branches(self) -> None:
        """Missing/inactive clinic, doctor, patient, negative version, and readerless resources."""
        store, service, _pub, principal, cid, pid, did, rid = _seed_environment()
        slot = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        # Negative expected_version
        with pytest.raises(ValidationError):
            service.check_in(_ctx(principal, 60), appointment_id=uuid4(), expected_version=-1)

        # Invalid resource kind
        with pytest.raises(ValidationError):
            service.resources(principal, kind="bed", page=PageRequest())  # type: ignore[arg-type]

        # Service without resources_reader returns empty doctor list
        no_reader_service = BookingService(
            lambda *, clinic_id: MemorySchedulingTransaction(store, clinic_id=clinic_id),
            FrozenClock(current=datetime(2026, 11, 9, 8, 30, tzinfo=UTC)),
            SequenceIdGenerator([UUID(int=900 + i) for i in range(10)]),
        )
        assert no_reader_service.resources(principal, kind="doctor", page=PageRequest()).items == ()

        # Reschedule idempotent replay
        booked = service.book(
            _ctx(principal, 61), patient_id=pid, doctor_id=did, room_id=rid, slot=slot
        )
        new_slot = TimeSlot(
            start=datetime(2026, 11, 9, 11, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 11, 30, tzinfo=UTC),
        )
        r_ctx = _ctx(principal, 62)
        first_resched = service.reschedule(
            r_ctx, appointment_id=booked.resource_id, slot=new_slot, expected_version=0
        )
        assert (
            service.reschedule(
                r_ctx, appointment_id=booked.resource_id, slot=new_slot, expected_version=0
            )
            == first_resched
        )

        # Archived patient, missing patient, inactive doctor, missing doctor, missing room
        pat = store.read_collection("patients")[pid]
        assert isinstance(pat, Patient)
        pat.archive(at=datetime(2026, 11, 9, 8, 0, tzinfo=UTC))
        store.replace_collection("patients", {pid: pat})
        with pytest.raises(ValidationError):
            service.book(_ctx(principal, 63), patient_id=pid, doctor_id=did, room_id=rid, slot=slot)
        with pytest.raises(NotFoundError):
            service.book(
                _ctx(principal, 64), patient_id=uuid4(), doctor_id=did, room_id=rid, slot=slot
            )

        doc = store.read_collection("doctors")[did]
        assert isinstance(doc, DoctorProfile)
        doc.deactivate()
        store.replace_collection("doctors", {did: doc})
        with pytest.raises(ValidationError):
            service.book(_ctx(principal, 65), patient_id=pid, doctor_id=did, room_id=rid, slot=slot)
        with pytest.raises(NotFoundError):
            service.book(
                _ctx(principal, 66), patient_id=pid, doctor_id=uuid4(), room_id=rid, slot=slot
            )
        with pytest.raises(NotFoundError):
            service.book(
                _ctx(principal, 67), patient_id=pid, doctor_id=did, room_id=uuid4(), slot=slot
            )

        # Inactive clinic and missing clinic
        clinic = store.read_collection("clinics")[cid]
        assert isinstance(clinic, Clinic)
        clinic.deactivate()
        store.replace_collection("clinics", {cid: clinic})
        with pytest.raises(ValidationError):
            service.book(_ctx(principal, 68), patient_id=pid, doctor_id=did, room_id=rid, slot=slot)
        store.replace_collection("clinics", {})
        with pytest.raises(NotFoundError):
            service.book(_ctx(principal, 69), patient_id=pid, doctor_id=did, room_id=rid, slot=slot)
