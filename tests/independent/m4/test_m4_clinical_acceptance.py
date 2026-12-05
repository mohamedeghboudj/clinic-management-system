"""Independent acceptance tests for M4 clinical care and billing boundaries."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from clinic_management.application.clinical import ClinicalService
from clinic_management.application.clinical.codec import clinical_command_digest
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.visit import CommandContext
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.enums import ConsultationStatus, PrescriptionStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
)
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.independent.m4.clinical_fixtures import FIXED_AT
from tests.support.clinical_transaction import (
    InMemoryAppointmentRepository,
    InMemoryStaffRepository,
    MemoryVisitTransaction,
    memory_patient_assigned_staff,
)
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.store import MemoryStore

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000401")
OTHER_CLINIC_ID = UUID("00000000-0000-0000-0000-000000000499")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000402")
ROOM_ID = UUID("00000000-0000-0000-0000-000000000403")
STAFF_ID = UUID("00000000-0000-0000-0000-000000000404")
OTHER_STAFF_ID = UUID("00000000-0000-0000-0000-000000000405")
DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000406")
OTHER_DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000407")
APPOINTMENT_ID = UUID("00000000-0000-0000-0000-000000000408")
SERVICE_ID = UUID("00000000-0000-0000-0000-000000000409")


def _principal(
    role: Role,
    *,
    staff_id: UUID | None,
    clinic_id: UUID = CLINIC_ID,
) -> Principal:
    """Build a deterministic synthetic authenticated principal."""
    return Principal(
        account_id=uuid4(),
        clinic_id=clinic_id,
        membership_id=uuid4(),
        staff_id=staff_id,
        patient_id=None,
        roles=frozenset({role}),
        auth_version=1,
    )


def _context(principal: Principal, *, key: UUID | None = None) -> CommandContext:
    """Build a command context with a caller-selected idempotency key."""
    return CommandContext(
        principal=principal,
        key=key or uuid4(),
        correlation_id=uuid4(),
    )


def _item(name: str, *, dose: str = "1 tablet") -> PrescriptionItem:
    """Build one deterministic prescription item."""
    return PrescriptionItem(
        medication=Medication(name=name, strength="500 mg", form="tablet"),
        dose=dose,
        route="oral",
        frequency="daily",
        duration="5 days",
        instructions=f"Take {name} with water",
    )


def _setup_workflow(
    id_values: Sequence[int] | None = None,
) -> tuple[
    MemoryStore,
    ClinicalService,
    Principal,
    Principal,
    Principal,
    Principal,
]:
    """Seed a checked-in appointment, assigned doctors and a catalogue item."""
    store = MemoryStore()
    staff = InMemoryStaffRepository(store)
    appointments = InMemoryAppointmentRepository(store)
    appointment = Appointment(
        id=APPOINTMENT_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        room_id=ROOM_ID,
        slot=TimeSlot(start=FIXED_AT, end=FIXED_AT + timedelta(minutes=30)),
        updated_at=FIXED_AT,
    )
    appointment.check_in(at=FIXED_AT)
    appointments.add(appointment)
    staff.add_doctor(
        DoctorProfile(
            id=DOCTOR_ID,
            clinic_id=CLINIC_ID,
            staff_id=STAFF_ID,
            specialty="General practice",
            licence_number="SYN-DOCTOR-A",
        )
    )
    staff.add_doctor(
        DoctorProfile(
            id=OTHER_DOCTOR_ID,
            clinic_id=CLINIC_ID,
            staff_id=OTHER_STAFF_ID,
            specialty="Cardiology",
            licence_number="SYN-DOCTOR-B",
        )
    )
    workflow = ClinicalService(
        lambda *, clinic_id: MemoryVisitTransaction(store, clinic_id),
        clock=FrozenClock(current=FIXED_AT),
        ids=SequenceIdGenerator([UUID(int=value) for value in (id_values or range(1_000, 1_100))]),
        assigned_staff=memory_patient_assigned_staff,
    )
    assigned = _principal(Role.DOCTOR, staff_id=STAFF_ID)
    unassigned = _principal(Role.DOCTOR, staff_id=OTHER_STAFF_ID)
    secretary = _principal(Role.SECRETARY, staff_id=uuid4())
    foreign = _principal(Role.DOCTOR, staff_id=STAFF_ID, clinic_id=OTHER_CLINIC_ID)
    return store, workflow, assigned, unassigned, secretary, foreign


def test_assigned_doctor_only_can_read_and_mutate_clinical_narrative() -> None:
    """Verify assignment, permission and clinic checks protect clinical narratives."""
    store, workflow, assigned, unassigned, secretary, foreign = _setup_workflow()
    started = workflow.start(
        _context(assigned), appointment_id=APPOINTMENT_ID, note="Confidential draft note"
    )
    workflow.finalize(_context(assigned), consultation_id=started.resource_id, expected_version=0)
    entry_id = (
        workflow.history(assigned, patient_id=PATIENT_ID, page=PageRequest(limit=10))
        .items[0]
        .entry_id
    )
    denied_before = store.snapshot()

    for actor in (unassigned, secretary, foreign):
        with pytest.raises((PermissionDeniedError, NotFoundError)):
            workflow.consultation(actor, consultation_id=started.resource_id)
        with pytest.raises((PermissionDeniedError, NotFoundError)):
            workflow.history(actor, patient_id=PATIENT_ID, page=PageRequest(limit=10))
        with pytest.raises((PermissionDeniedError, NotFoundError)):
            workflow.finalize(
                _context(actor),
                consultation_id=started.resource_id,
                expected_version=0,
            )
        with pytest.raises((PermissionDeniedError, NotFoundError)):
            workflow.amend(
                _context(actor),
                entry_id=entry_id,
                reason="Unauthorized correction",
                replacement_content="Must not be written",
            )
        with pytest.raises((PermissionDeniedError, NotFoundError)):
            workflow.prescribe(
                _context(actor),
                consultation_id=started.resource_id,
                items=(_item("Unauthorized"),),
            )

    after_denials = store.snapshot()
    assert after_denials == denied_before
    with pytest.raises(InvalidTransitionError):
        workflow.finalize(
            _context(assigned), consultation_id=started.resource_id, expected_version=1
        )
    assert workflow.consultation(assigned, consultation_id=started.resource_id).note == (
        "Confidential draft note"
    )
    assert "Confidential draft note" not in repr(
        workflow.history(assigned, patient_id=PATIENT_ID, page=PageRequest(limit=10))
    )


def test_finalized_consultation_reloads_and_rejects_stale_or_invalid_writes() -> None:
    """Verify finalization persistence, stale rejection and immutable finalized state."""
    _, workflow, assigned, _, _, _ = _setup_workflow()
    started = workflow.start(_context(assigned), appointment_id=APPOINTMENT_ID, note="Initial")
    saved = workflow.save_note(
        _context(assigned),
        consultation_id=started.resource_id,
        note="Final clinical note",
        expected_version=0,
    )
    finalized = workflow.finalize(
        _context(assigned), consultation_id=started.resource_id, expected_version=1
    )

    reloaded = workflow.consultation(assigned, consultation_id=started.resource_id)
    assert reloaded.note == "Final clinical note"
    assert reloaded.status is ConsultationStatus.FINAL
    assert reloaded.version == finalized.resource_version == 2
    with pytest.raises(ConcurrencyError):
        workflow.save_note(
            _context(assigned),
            consultation_id=started.resource_id,
            note="Stale overwrite",
            expected_version=saved.resource_version,
        )
    with pytest.raises(InvalidTransitionError):
        workflow.finalize(
            _context(assigned), consultation_id=started.resource_id, expected_version=2
        )
    assert workflow.consultation(assigned, consultation_id=started.resource_id).note == (
        "Final clinical note"
    )


def test_amendments_are_append_only_and_ordered_without_rewriting_original() -> None:
    """Verify multiple amendments retain the original entry and chronological order."""
    _, workflow, assigned, _, _, _ = _setup_workflow()
    started = workflow.start(_context(assigned), appointment_id=APPOINTMENT_ID, note="Original")
    finalized = workflow.finalize(
        _context(assigned), consultation_id=started.resource_id, expected_version=0
    )
    history = workflow.history(assigned, patient_id=PATIENT_ID, page=PageRequest(limit=10))
    entry_id = history.items[0].entry_id
    first = workflow.amend(
        _context(assigned),
        entry_id=entry_id,
        reason="First correction",
        replacement_content="First corrected note",
    )
    second = workflow.amend(
        _context(assigned),
        entry_id=entry_id,
        reason="Second correction",
        replacement_content="Second corrected note",
    )
    corrections = workflow.corrections(assigned, entry_id=entry_id)
    assert finalized.resource_version == 1
    assert corrections.original.content == "Original"
    assert tuple(amendment.id for amendment in corrections.amendments) == (
        first.resource_id,
        second.resource_id,
    )
    assert tuple(amendment.replacement_content for amendment in corrections.amendments) == (
        "First corrected note",
        "Second corrected note",
    )
    assert corrections.original.content != corrections.amendments[-1].replacement_content


def test_prescription_reloads_in_order_and_rejects_unauthorized_or_ineligible_states() -> None:
    """Verify ordered prescription persistence and invalid state/authorization paths."""
    store, workflow, assigned, unassigned, secretary, _ = _setup_workflow()
    started = workflow.start(_context(assigned), appointment_id=APPOINTMENT_ID, note="Visit")
    items = (_item("First"), _item("Second", dose="2 tablets"))
    receipt = workflow.prescribe(
        _context(assigned), consultation_id=started.resource_id, items=items
    )
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        prescription = tx.clinical.get_prescription(CLINIC_ID, receipt.resource_id)
    assert prescription is not None
    assert prescription.status is PrescriptionStatus.ISSUED
    assert tuple(item.medication.name for item in prescription.items()) == ("First", "Second")
    assert prescription.items()[1].dose == "2 tablets"
    for actor in (unassigned, secretary):
        before_denied = store.snapshot()
        with pytest.raises((PermissionDeniedError, NotFoundError)):
            workflow.prescribe(_context(actor), consultation_id=started.resource_id, items=items)
        assert store.snapshot() == before_denied

    ineligible_appointment_id = UUID("00000000-0000-0000-0000-000000000410")
    ineligible_consultation_id = UUID("00000000-0000-0000-0000-000000000411")
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        tx.appointments.add(
            Appointment(
                id=ineligible_appointment_id,
                clinic_id=CLINIC_ID,
                patient_id=PATIENT_ID,
                doctor_id=DOCTOR_ID,
                room_id=UUID("00000000-0000-0000-0000-000000000412"),
                slot=TimeSlot(
                    start=FIXED_AT + timedelta(hours=1),
                    end=FIXED_AT + timedelta(hours=1, minutes=30),
                ),
                updated_at=FIXED_AT,
            )
        )
        tx.clinical.add_consultation(
            Consultation(
                id=ineligible_consultation_id,
                clinic_id=CLINIC_ID,
                patient_id=PATIENT_ID,
                appointment_id=ineligible_appointment_id,
                doctor_id=DOCTOR_ID,
                note="Scheduled appointment consultation",
                created_at=FIXED_AT,
                updated_at=FIXED_AT,
            )
        )
        tx.commit()
    before_ineligible = store.snapshot()
    with pytest.raises(InvalidTransitionError):
        workflow.prescribe(
            _context(assigned), consultation_id=ineligible_consultation_id, items=items
        )
    assert store.snapshot() == before_ineligible
    assert receipt.resource_version == 0


def test_receipt_replay_conflict_visibility_and_metadata_only_events() -> None:
    """Verify same-key replay, changed-payload conflict and event isolation."""
    store, workflow, assigned, unassigned, _, foreign = _setup_workflow()
    key = uuid4()
    first = workflow.start(_context(assigned, key=key), appointment_id=APPOINTMENT_ID, note="One")
    workflow.save_note(
        _context(assigned),
        consultation_id=first.resource_id,
        note="Advanced version",
        expected_version=0,
    )
    replay = workflow.start(_context(assigned, key=key), appointment_id=APPOINTMENT_ID, note="One")
    assert replay == first
    assert len(store.snapshot().audit_entries) == 2
    assert len(store.snapshot().outbox_events) == 0
    with pytest.raises(ConflictError) as conflict:
        workflow.start(_context(assigned, key=key), appointment_id=APPOINTMENT_ID, note="Two")
    assert conflict.value.code == "IDEMPOTENCY_KEY_REUSED"
    assert (
        workflow.start(_context(assigned, key=key), appointment_id=APPOINTMENT_ID, note="One")
        == first
    )
    finalized = workflow.finalize(
        _context(assigned), consultation_id=first.resource_id, expected_version=1
    )
    prescription = workflow.prescribe(
        _context(assigned), consultation_id=first.resource_id, items=(_item("Event Med"),)
    )
    assert workflow.is_visible(assigned, first.operation, first.resource_id)
    assert workflow.is_visible(assigned, "CONSULTATION_FINALIZED", finalized.resource_id)
    assert workflow.is_visible(assigned, "PRESCRIPTION_ISSUED", prescription.resource_id)
    assert workflow.consultation(assigned, consultation_id=first.resource_id).note == (
        "Advanced version"
    )
    assert not workflow.is_visible(unassigned, first.operation, first.resource_id)
    assert not workflow.is_visible(unassigned, "CONSULTATION_FINALIZED", finalized.resource_id)
    assert not workflow.is_visible(unassigned, "PRESCRIPTION_ISSUED", prescription.resource_id)
    assert not workflow.is_visible(foreign, "CONSULTATION_FINALIZED", finalized.resource_id)
    with pytest.raises((PermissionDeniedError, NotFoundError)):
        workflow.consultation(unassigned, consultation_id=first.resource_id)
    events = store.snapshot().outbox_events
    assert len(events) == 2
    assert {event.event_type for event in events} == {
        "CONSULTATION_FINALIZED",
        "PRESCRIPTION_ISSUED",
    }
    for event in events:
        assert "Advanced version" not in repr(event)
        assert "Event Med" not in repr(event)


def test_finalize_rollback_leaves_no_receipt_audit_or_event() -> None:
    """Verify an invalid finalize rolls back all staged state and side effects."""
    store, workflow, assigned, _, _, _ = _setup_workflow()
    started = workflow.start(_context(assigned), appointment_id=APPOINTMENT_ID, note="Rollback")
    before = store.snapshot()
    with pytest.raises(ConcurrencyError):
        workflow.finalize(
            _context(assigned), consultation_id=started.resource_id, expected_version=99
        )
    after = store.snapshot()
    assert after == before
    assert workflow.consultation(assigned, consultation_id=started.resource_id).status is (
        ConsultationStatus.DRAFT
    )

    class _FailingTransaction(MemoryVisitTransaction):
        """Raise during commit after the workflow has staged its writes."""

        def commit(self) -> None:
            """Raise a deterministic failure for rollback verification."""
            raise RuntimeError("synthetic commit failure")

    failing_workflow = ClinicalService(
        lambda *, clinic_id: _FailingTransaction(store, clinic_id),
        clock=FrozenClock(current=FIXED_AT),
        ids=SequenceIdGenerator([UUID(int=value) for value in range(2_000, 2_010)]),
        assigned_staff=memory_patient_assigned_staff,
    )
    with pytest.raises(RuntimeError, match="synthetic commit failure"):
        failing_workflow.finalize(
            _context(assigned), consultation_id=started.resource_id, expected_version=0
        )
    assert store.snapshot() == before


def test_clinical_digest_is_canonical_and_receipt_operation_is_stable() -> None:
    """Verify canonical digest stability and differentiation of command identity fields."""
    first = clinical_command_digest("Op", "target", 0, {"b": 2, "a": 1})
    second = clinical_command_digest("Op", "target", 0, {"a": 1, "b": 2})
    changed_version = clinical_command_digest("Op", "target", 1, {"a": 1, "b": 2})
    changed_target = clinical_command_digest("Op", "other", 0, {"a": 1, "b": 2})
    assert first == second
    assert first != changed_version
    assert first != changed_target
    assert len(first) == 32
