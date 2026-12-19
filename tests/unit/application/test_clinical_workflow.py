"""End-to-end application workflow tests for ``ClinicalService``, fixtures and visibility."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from clinic_management.application.clinical import ClinicalService
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.visit import CommandContext, ConsultationView
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.enums import ConsultationStatus, PrescriptionStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.independent.m4.clinical_fixtures import (
    ACTIVE_SERVICE_ID,
    DRAFT_CONSULTATION_ID,
    FINAL_CONSULTATION_ID,
    INACTIVE_SERVICE_ID,
    OTHER_PATIENT_ID,
    billable_visit_fixture,
)
from tests.independent.m4.clinical_fixtures import CLINIC_ID as FIX_CLINIC
from tests.independent.m4.clinical_fixtures import PATIENT_ID as FIX_PATIENT
from tests.support.clinical_fakes import InMemoryServiceCatalogRepository
from tests.support.clinical_transaction import (
    InMemoryAppointmentRepository,
    InMemoryStaffRepository,
    MemoryVisitTransaction,
    memory_patient_assigned_staff,
)
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.store import MemoryStore

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000201")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000202")
ROOM_ID = UUID("00000000-0000-0000-0000-000000000203")
STAFF_A = UUID("00000000-0000-0000-0000-000000000204")
DOCTOR_A = UUID("00000000-0000-0000-0000-000000000205")
STAFF_B = UUID("00000000-0000-0000-0000-000000000206")
DOCTOR_B = UUID("00000000-0000-0000-0000-000000000207")
APPT_ID = UUID("00000000-0000-0000-0000-000000000208")
SERVICE_ID = UUID("00000000-0000-0000-0000-000000000209")
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _principal(role: Role, *, staff_id: UUID | None, clinic_id: UUID = CLINIC_ID) -> Principal:
    """Create a synthetic verified principal for workflow testing."""
    return Principal(
        account_id=uuid4(),
        clinic_id=clinic_id,
        membership_id=uuid4(),
        staff_id=staff_id,
        patient_id=None,
        roles=frozenset({role}),
        auth_version=1,
    )


def _ctx(principal: Principal, key: UUID | None = None) -> CommandContext:
    """Create a synthetic command context."""
    return CommandContext(principal=principal, key=key or uuid4(), correlation_id=uuid4())


def _setup_clinic() -> tuple[MemoryStore, ClinicalService, Principal, Principal, Principal]:
    """Seed checked-in appointment, two doctors, and active catalog item in MemoryStore."""
    store = MemoryStore()
    staff_repo = InMemoryStaffRepository(store)
    appt_repo = InMemoryAppointmentRepository(store)
    cat_repo = InMemoryServiceCatalogRepository(store)
    staff_repo.add_doctor(
        DoctorProfile(
            id=DOCTOR_A,
            clinic_id=CLINIC_ID,
            staff_id=STAFF_A,
            specialty="General",
            licence_number="LIC-A",
        )
    )
    staff_repo.add_doctor(
        DoctorProfile(
            id=DOCTOR_B,
            clinic_id=CLINIC_ID,
            staff_id=STAFF_B,
            specialty="Cardiology",
            licence_number="LIC-B",
        )
    )
    appt = Appointment(
        id=APPT_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_A,
        room_id=ROOM_ID,
        slot=TimeSlot(start=T0, end=T0 + timedelta(minutes=30)),
        updated_at=T0,
    )
    appt.check_in(at=T0)
    appt_repo.add(appt)
    cat_repo.add(
        ServiceCatalogItem(
            id=SERVICE_ID,
            clinic_id=CLINIC_ID,
            code="CONS-01",
            description="Consultation Fee",
            price=Money(amount=Decimal("1000.00"), currency="DZD"),
        )
    )
    ids = SequenceIdGenerator([UUID(int=idx) for idx in range(500, 560)])
    workflow = ClinicalService(
        lambda *, clinic_id: MemoryVisitTransaction(store, clinic_id),
        clock=FrozenClock(current=T0),
        ids=ids,
        assigned_staff=memory_patient_assigned_staff,
    )
    doc_a = _principal(Role.DOCTOR, staff_id=STAFF_A)
    doc_b = _principal(Role.DOCTOR, staff_id=STAFF_B)
    secretary = _principal(Role.SECRETARY, staff_id=uuid4())
    return store, workflow, doc_a, doc_b, secretary


def test_full_clinical_visit_finalize_amend_prescribe_and_snapshot() -> None:
    """Exercise start, edit, finalize, amend, ordered prescription, visibility and billing."""
    store, workflow, doc_a, doc_b, secretary = _setup_clinic()
    key_start = uuid4()
    started = workflow.start(
        _ctx(doc_a, key_start), appointment_id=APPT_ID, note="Synthetic initial note"
    )
    assert started.operation == "ClinicalWorkflow.start" and started.resource_version == 0
    assert (
        workflow.start(
            _ctx(doc_a, key_start), appointment_id=APPT_ID, note="Synthetic initial note"
        )
        == started
    )
    with pytest.raises(ConflictError):
        workflow.start(_ctx(doc_a, key_start), appointment_id=APPT_ID, note="Changed note")

    view = workflow.consultation(doc_a, consultation_id=started.resource_id)
    assert view == ConsultationView(
        consultation_id=started.resource_id,
        appointment_id=APPT_ID,
        note="Synthetic initial note",
        status=ConsultationStatus.DRAFT,
        version=0,
    )
    saved = workflow.save_note(
        _ctx(doc_a),
        consultation_id=started.resource_id,
        note="Synthetic refined note",
        expected_version=0,
    )
    assert saved.resource_version == 1
    with pytest.raises(ConcurrencyError):
        workflow.save_note(
            _ctx(doc_a), consultation_id=started.resource_id, note="Stale", expected_version=0
        )

    finalized = workflow.finalize(
        _ctx(doc_a), consultation_id=started.resource_id, expected_version=1
    )
    assert finalized.resource_version == 2
    with pytest.raises(InvalidTransitionError):
        workflow.save_note(
            _ctx(doc_a), consultation_id=started.resource_id, note="After final", expected_version=2
        )

    hist_page = workflow.history(doc_a, patient_id=PATIENT_ID, page=PageRequest(limit=10))
    assert len(hist_page.items) == 1
    summary = hist_page.items[0]
    assert summary.amended is False and summary.kind == "consultation_note"

    amend_rec = workflow.amend(
        _ctx(doc_a),
        entry_id=summary.entry_id,
        reason="Dose clarification",
        replacement_content="Synthetic corrected final text",
    )
    assert amend_rec.resource_version == 0
    corrections = workflow.corrections(doc_a, entry_id=summary.entry_id)
    assert corrections.original.content == "Synthetic refined note"
    assert len(corrections.amendments) == 1
    assert (
        workflow.history(doc_a, patient_id=PATIENT_ID, page=PageRequest(limit=10)).items[0].amended
    )

    rx_items = (
        PrescriptionItem(
            medication=Medication(name="First Med", strength="500 mg"),
            dose="1 tab",
            route="oral",
            frequency="daily",
            duration="5 days",
        ),
        PrescriptionItem(
            medication=Medication(name="Second Med", form="syrup"),
            dose="5 ml",
            route="oral",
            frequency="twice daily",
            duration="3 days",
        ),
    )
    rx_rec = workflow.prescribe(_ctx(doc_a), consultation_id=started.resource_id, items=rx_items)
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        rx = tx.clinical.get_prescription(CLINIC_ID, rx_rec.resource_id)
        assert rx is not None and rx.status is PrescriptionStatus.ISSUED
        assert tuple(item.medication.name for item in rx.items()) == ("First Med", "Second Med")
        snap = tx.billing_source.snapshot(CLINIC_ID, PATIENT_ID, started.resource_id, SERVICE_ID)
        assert snap.unit_price == Money(amount=Decimal("1000.00"), currency="DZD")
        assert not hasattr(snap, "note")

    svc_page = workflow.services(secretary, page=PageRequest(limit=10))
    assert len(svc_page.items) == 1 and svc_page.items[0].service_id == SERVICE_ID

    assert workflow.is_visible(doc_a, "CONSULTATION_FINALIZED", started.resource_id)
    assert workflow.is_visible(doc_a, "PRESCRIPTION_ISSUED", rx_rec.resource_id)
    assert workflow.is_visible(doc_a, "ClinicalWorkflow.amend", amend_rec.resource_id)
    assert not workflow.is_visible(doc_b, "CONSULTATION_FINALIZED", started.resource_id)
    assert not workflow.is_visible(secretary, "PRESCRIPTION_ISSUED", rx_rec.resource_id)

    snap_data = store.snapshot()
    assert len(snap_data.outbox_events) == 2
    for event in snap_data.outbox_events:
        assert "refined note" not in repr(event)
        assert "First Med" not in repr(event)
    for audit in snap_data.audit_entries:
        assert "refined note" not in repr(audit)


def test_denials_cross_clinic_and_appointment_eligibility() -> None:
    """Verify unassigned doctors, secretary, owner and invalid appointment states are denied."""
    store, workflow, doc_a, doc_b, secretary = _setup_clinic()
    owner = _principal(Role.OWNER, staff_id=uuid4())
    foreign_doc = _principal(Role.DOCTOR, staff_id=STAFF_A, clinic_id=uuid4())

    with pytest.raises(PermissionDeniedError):
        workflow.start(_ctx(doc_b), appointment_id=APPT_ID, note="Wrong doctor")
    with pytest.raises(PermissionDeniedError):
        workflow.start(_ctx(secretary), appointment_id=APPT_ID, note="Secretary attempt")
    with pytest.raises(PermissionDeniedError):
        workflow.start(_ctx(owner), appointment_id=APPT_ID, note="Owner without grant")
    with pytest.raises(NotFoundError):
        workflow.start(_ctx(foreign_doc), appointment_id=APPT_ID, note="Cross clinic")

    started = workflow.start(_ctx(doc_a), appointment_id=APPT_ID, note="Assigned draft")
    for denied_actor in (doc_b, secretary, owner):
        with pytest.raises(PermissionDeniedError):
            workflow.consultation(denied_actor, consultation_id=started.resource_id)
        with pytest.raises(PermissionDeniedError):
            workflow.history(denied_actor, patient_id=PATIENT_ID, page=PageRequest())
        with pytest.raises(PermissionDeniedError):
            workflow.prescribe(
                _ctx(denied_actor),
                consultation_id=started.resource_id,
                items=(
                    PrescriptionItem(
                        medication=Medication(name="X"),
                        dose="1",
                        route="oral",
                        frequency="od",
                        duration="1d",
                    ),
                ),
            )
    with pytest.raises(ValidationError):
        workflow.prescribe(_ctx(doc_a), consultation_id=started.resource_id, items=())

    sched_appt_id = uuid4()
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        tx.appointments.add(
            Appointment(
                id=sched_appt_id,
                clinic_id=CLINIC_ID,
                patient_id=PATIENT_ID,
                doctor_id=DOCTOR_A,
                room_id=uuid4(),
                slot=TimeSlot(
                    start=T0 + timedelta(hours=1),
                    end=T0 + timedelta(hours=1, minutes=30),
                ),
                updated_at=T0,
            )
        )
        tx.commit()
    with pytest.raises(InvalidTransitionError):
        workflow.start(_ctx(doc_a), appointment_id=sched_appt_id, note="Not checked in yet")


def test_clinical_not_found_and_unknown_visibility() -> None:
    """Verify unknown visibility queries return False and missing targets raise NotFoundError."""
    store, workflow, doc_a, _, _ = _setup_clinic()
    assert not workflow.is_visible(doc_a, "UNKNOWN_OP", uuid4())
    assert not workflow.is_visible(doc_a, "PRESCRIPTION_ISSUED", uuid4())
    assert not workflow.is_visible(doc_a, "ClinicalWorkflow.amend", uuid4())
    svc = ClinicalService(
        lambda *, clinic_id: MemoryVisitTransaction(store, clinic_id),
        clock=FrozenClock(current=T0),
        ids=SequenceIdGenerator([UUID(int=idx) for idx in range(700, 740)]),
        assigned_staff=memory_patient_assigned_staff,
    )
    item = PrescriptionItem(
        medication=Medication(name="X"), dose="1", route="oral", frequency="od", duration="1d"
    )
    for fn in (
        lambda: svc.save_note(_ctx(doc_a), consultation_id=uuid4(), note="M", expected_version=0),
        lambda: svc.finalize(_ctx(doc_a), consultation_id=uuid4(), expected_version=0),
        lambda: svc.amend(_ctx(doc_a), entry_id=uuid4(), reason="M", replacement_content="T"),
        lambda: svc.prescribe(_ctx(doc_a), consultation_id=uuid4(), items=(item,)),
        lambda: svc.corrections(doc_a, entry_id=uuid4()),
    ):
        with pytest.raises(NotFoundError):
            fn()


def test_clinical_standalone_pagination_and_tx_guards() -> None:
    """Exercise standalone entries, cursor pagination and unconfigured transaction guards."""
    from clinic_management.domain.clinical.record_entry import ClinicalEntry
    from tests.support.clinical_fakes import InMemoryClinicalRepository

    store, _, doc_a, _, secretary = _setup_clinic()
    svc = ClinicalService(
        lambda *, clinic_id: MemoryVisitTransaction(store, clinic_id),
        clock=FrozenClock(current=T0),
        ids=SequenceIdGenerator([UUID(int=idx) for idx in range(740, 770)]),
        assigned_staff=memory_patient_assigned_staff,
    )
    standalone_ids = [uuid4(), uuid4()]
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        for idx, eid in enumerate(standalone_ids):
            tx.clinical.append_entry(
                ClinicalEntry(
                    id=eid,
                    clinic_id=CLINIC_ID,
                    patient_id=PATIENT_ID,
                    consultation_id=None,
                    author_id=DOCTOR_A,
                    kind="lab_note",
                    content=f"Standalone content {idx}",
                    recorded_at=T0 + timedelta(minutes=idx),
                )
            )
        tx.catalog.add(
            ServiceCatalogItem(
                id=uuid4(),
                clinic_id=CLINIC_ID,
                code="CONS-02",
                description="Follow-up Consultation",
                price=Money(amount=Decimal("600.00"), currency="DZD"),
            )
        )
        tx.commit()

    page1 = svc.history(doc_a, patient_id=PATIENT_ID, page=PageRequest(limit=1))
    assert page1.next_cursor is not None
    page2 = svc.history(
        doc_a, patient_id=PATIENT_ID, page=PageRequest(limit=1, cursor=page1.next_cursor)
    )
    assert len(page2.items) == 1
    svc_p1 = svc.services(secretary, page=PageRequest(limit=1))
    assert svc_p1.next_cursor is not None
    assert (
        len(svc.services(secretary, page=PageRequest(limit=1, cursor=svc_p1.next_cursor)).items)
        == 1
    )

    amend_rec = svc.amend(
        _ctx(doc_a),
        entry_id=standalone_ids[0],
        reason="Correction",
        replacement_content="Amended standalone",
    )
    assert amend_rec.resource_version == 0
    assert len(svc.corrections(doc_a, entry_id=standalone_ids[0]).amendments) == 1
    assert isinstance(InMemoryClinicalRepository(store), object)

    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        tx.staff.get(CLINIC_ID, STAFF_A)
        tx.appointments.list_for_doctor(CLINIC_ID, DOCTOR_A, T0.date(), PageRequest())
        tx.appointments.find_overlaps(
            CLINIC_ID,
            TimeSlot(start=T0, end=T0 + timedelta(minutes=15)),
            doctor_id=DOCTOR_A,
            room_id=None,
        )
    for prop_name in ("persons", "patients", "clinics", "rooms", "invoices", "payments", "numbers"):
        with pytest.raises(NotImplementedError):
            getattr(tx, prop_name)


def test_published_billable_visit_fixture_contract() -> None:
    """Verify M5-facing fixture allows only finalized patient-matching active services."""
    _, _, source = billable_visit_fixture()
    snap = source.snapshot(FIX_CLINIC, FIX_PATIENT, FINAL_CONSULTATION_ID, ACTIVE_SERVICE_ID)
    assert snap.unit_price == Money(amount=Decimal("1000.00"), currency="DZD")
    assert snap.description == "Synthetic General Consultation"
    with pytest.raises(InvalidTransitionError):
        source.snapshot(FIX_CLINIC, FIX_PATIENT, DRAFT_CONSULTATION_ID, ACTIVE_SERVICE_ID)
    for cid, pid, sid in (
        (FIX_CLINIC, OTHER_PATIENT_ID, ACTIVE_SERVICE_ID),
        (FIX_CLINIC, FIX_PATIENT, INACTIVE_SERVICE_ID),
        (uuid4(), FIX_PATIENT, ACTIVE_SERVICE_ID),
    ):
        with pytest.raises(NotFoundError):
            source.snapshot(cid, pid, FINAL_CONSULTATION_ID, sid)


def test_first_visit_history_requires_explicit_lookup_and_denies_unrelated() -> None:
    """Allow scheduled doctor to open empty history on first visit and enforce isolation."""
    from clinic_management.domain.access.policy import AccessPolicy

    def _tx(*, clinic_id: UUID) -> MemoryVisitTransaction:
        """Create isolated MemoryVisitTransaction for clinical workflow tests."""
        return MemoryVisitTransaction(store, clinic_id)

    store = MemoryStore()
    with pytest.raises(TypeError):
        ClinicalService(_tx, clock=FrozenClock(current=T0), ids=SequenceIdGenerator([uuid4()]))  # type: ignore[call-arg]
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        for did, sid, lic in ((DOCTOR_A, STAFF_A, "A"), (DOCTOR_B, STAFF_B, "B")):
            tx.staff.add_doctor(
                DoctorProfile(
                    id=did, clinic_id=CLINIC_ID, staff_id=sid, specialty="G", licence_number=lic
                )
            )
        tx.appointments.add(
            Appointment(
                id=UUID("00000000-0000-0000-0000-000000000280"),
                clinic_id=CLINIC_ID,
                patient_id=PATIENT_ID,
                doctor_id=DOCTOR_A,
                room_id=ROOM_ID,
                slot=TimeSlot(start=T0, end=T0 + timedelta(minutes=30)),
                updated_at=T0,
            )
        )
        tx.commit()
    wf = ClinicalService(
        _tx,
        clock=FrozenClock(current=T0),
        ids=SequenceIdGenerator([uuid4()]),
        assigned_staff=memory_patient_assigned_staff,
    )
    doc_a = _principal(Role.DOCTOR, staff_id=STAFF_A, clinic_id=CLINIC_ID)
    empty = wf.history(doc_a, patient_id=PATIENT_ID, page=PageRequest())
    assert empty.items == () and empty.next_cursor is None
    for denied in (
        _principal(Role.DOCTOR, staff_id=STAFF_B, clinic_id=CLINIC_ID),
        _principal(Role.DOCTOR, staff_id=STAFF_A, clinic_id=uuid4()),
    ):
        with pytest.raises(PermissionDeniedError):
            wf.history(denied, patient_id=PATIENT_ID, page=PageRequest())
    no_perm_wf = ClinicalService(
        _tx,
        clock=FrozenClock(current=T0),
        ids=SequenceIdGenerator([uuid4()]),
        policy=AccessPolicy(grants=()),
        assigned_staff=memory_patient_assigned_staff,
    )
    with pytest.raises(PermissionDeniedError):
        no_perm_wf.history(doc_a, patient_id=PATIENT_ID, page=PageRequest())
