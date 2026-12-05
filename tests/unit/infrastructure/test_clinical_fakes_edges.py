"""Edge and guard tests for deterministic in-memory clinical/transaction fakes."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

import pytest

from clinic_management.application.clinical import ClinicalService
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.visit_transaction import VisitTransaction
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import Prescription, PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
)
from clinic_management.domain.shared.money import Money
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.clinical_fakes import (
    InMemoryClinicalRepository,
    InMemoryServiceCatalogRepository,
)
from tests.support.clinical_transaction import (
    InMemoryAppointmentRepository,
    InMemoryReceiptRepository,
    InMemoryStaffRepository,
    MemoryVisitTransaction,
    memory_patient_assigned_staff,
)
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.store import MemoryStore
from tests.unit.infrastructure.test_clinical_postgres_repos import (
    AMEND_ID,
    APPT_ID,
    CLINIC_ID,
    CONS_ID,
    DOCTOR_ID,
    ENTRY_ID,
    PATIENT_ID,
    RX_ID,
    SVC_ID,
    T0,
)


def test_in_memory_clinical_and_catalog_fake_guards() -> None:
    """Exercise duplicate, missing and stale-version guards on clinical and catalog fakes."""
    store = MemoryStore()
    clin = InMemoryClinicalRepository(store)
    cat = InMemoryServiceCatalogRepository(store)
    assert clin.get_consultation(CLINIC_ID, CONS_ID) is None
    assert clin.get_entry(CLINIC_ID, ENTRY_ID) is None
    assert clin.get_prescription(CLINIC_ID, RX_ID) is None
    assert cat.get(CLINIC_ID, SVC_ID) is None

    draft = Consultation(
        id=CONS_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        appointment_id=APPT_ID,
        doctor_id=DOCTOR_ID,
        note="Note",
        created_at=T0,
        updated_at=T0,
    )
    clin.add_consultation(draft)
    with pytest.raises(ConflictError):
        clin.add_consultation(draft)
    with pytest.raises(ConcurrencyError):
        clin.save_consultation(draft, expected_version=1)
    with pytest.raises(NotFoundError):
        clin.save_consultation(
            Consultation(
                id=uuid4(),
                clinic_id=CLINIC_ID,
                patient_id=PATIENT_ID,
                appointment_id=APPT_ID,
                doctor_id=DOCTOR_ID,
                note="Missing",
                created_at=T0,
                updated_at=T0,
            ),
            expected_version=0,
        )

    entry = ClinicalEntry(
        id=ENTRY_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        consultation_id=None,
        author_id=DOCTOR_ID,
        kind="note",
        content="Text",
        recorded_at=T0,
    )
    clin.append_entry(entry)
    with pytest.raises(ConflictError):
        clin.append_entry(entry)
    amend = ClinicalAmendment(
        id=AMEND_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        entry_id=ENTRY_ID,
        author_id=DOCTOR_ID,
        reason="Why",
        replacement_content="Fixed",
        recorded_at=T0,
    )
    clin.append_amendment(amend)
    with pytest.raises(ConflictError):
        clin.append_amendment(amend)

    rx = Prescription(
        id=RX_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        consultation_id=CONS_ID,
    )
    clin.add_prescription(rx)
    with pytest.raises(ConflictError):
        clin.add_prescription(rx)
    clin.save_prescription(rx, expected_version=0)
    with pytest.raises(ConcurrencyError):
        clin.save_prescription(rx, expected_version=0)

    svc = ServiceCatalogItem(
        id=SVC_ID,
        clinic_id=CLINIC_ID,
        code="SVC-01",
        description="Consult",
        price=Money(amount=Decimal("100.00"), currency="DZD"),
    )
    cat.add(svc)
    with pytest.raises(ConflictError):
        cat.add(svc)
    cat.save(svc, expected_version=0)
    with pytest.raises(ConcurrencyError):
        cat.save(svc, expected_version=0)


def test_appointment_and_staff_fakes_edges() -> None:
    """Exercise fake staff/doctor save, cancelled appointment, overlap query, and duplicate add."""
    from clinic_management.domain.people.staff_profile import StaffProfile

    store = MemoryStore()
    staff_repo = InMemoryStaffRepository(store)
    staff_prof = StaffProfile(
        id=UUID("00000000-0000-0000-0000-000000000304"),
        clinic_id=CLINIC_ID,
        person_id=uuid4(),
        staff_number="ST-1",
        hired_on=T0.date(),
    )
    staff_repo.add(staff_prof)
    staff_repo.save(staff_prof, expected_version=0)
    doc = DoctorProfile(
        id=DOCTOR_ID,
        clinic_id=CLINIC_ID,
        staff_id=staff_prof.id,
        specialty="Gen",
        licence_number="LIC-1",
    )
    staff_repo.add_doctor(doc)
    doc.deactivate()
    staff_repo.save_doctor(doc, expected_version=0)

    appt_repo = InMemoryAppointmentRepository(store)
    room_a = uuid4()
    appt = Appointment(
        id=APPT_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        room_id=room_a,
        slot=TimeSlot(start=T0, end=T0 + timedelta(minutes=30)),
        updated_at=T0,
    )
    appt_other = Appointment(
        id=uuid4(),
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        room_id=uuid4(),
        slot=TimeSlot(start=T0, end=T0 + timedelta(minutes=30)),
        updated_at=T0,
    )
    appt_foreign = Appointment(
        id=uuid4(),
        clinic_id=uuid4(),
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        room_id=room_a,
        slot=TimeSlot(start=T0, end=T0 + timedelta(minutes=30)),
        updated_at=T0,
    )
    appt.check_in(at=T0)
    appt.cancel("Cancelled after note", at=T0)
    appt_repo.add(appt)
    appt_repo.add(appt_other)
    appt_repo.add(appt_foreign)
    overlaps = appt_repo.find_overlaps(
        CLINIC_ID,
        TimeSlot(start=T0, end=T0 + timedelta(minutes=30)),
        doctor_id=DOCTOR_ID,
        room_id=appt_other.room_id,
        exclude_id=appt.id,
    )
    assert overlaps == (appt_other,)
    assert (
        appt_repo.find_overlaps(
            CLINIC_ID,
            TimeSlot(start=T0 + timedelta(hours=2), end=T0 + timedelta(hours=3)),
            doctor_id=DOCTOR_ID,
            room_id=None,
        )
        == ()
    )
    appt_other.check_in(at=T0)
    appt_repo.save(appt_other, expected_version=0)
    assert staff_repo.get(CLINIC_ID, staff_prof.id) == staff_prof
    assert staff_repo.get(CLINIC_ID, uuid4()) is None
    assert staff_repo.get_doctor(CLINIC_ID, uuid4()) is None
    with pytest.raises(ConflictError):
        appt_repo.add(appt)
    assert (
        memory_patient_assigned_staff(cast("VisitTransaction", object()), CLINIC_ID, PATIENT_ID)
        == frozenset()
    )


def test_memory_patient_assigned_staff_filters_edges() -> None:
    """Verify assigned-staff lookup across foreign clinics, patients, entries, and doctors."""
    from clinic_management.domain.clinical.record_entry import ClinicalEntry

    store = MemoryStore()
    clin = InMemoryClinicalRepository(store)
    staff_repo = InMemoryStaffRepository(store)
    doc = DoctorProfile(
        id=DOCTOR_ID,
        clinic_id=CLINIC_ID,
        staff_id=UUID("00000000-0000-0000-0000-000000000304"),
        specialty="Gen",
        licence_number="LIC-1",
    )
    staff_repo.add_doctor(doc)
    appt_repo = InMemoryAppointmentRepository(store)
    for hour, cid, did in (
        (0, CLINIC_ID, DOCTOR_ID),
        (1, CLINIC_ID, uuid4()),
        (3, uuid4(), DOCTOR_ID),
    ):
        appt_repo.add(
            Appointment(
                id=uuid4(),
                clinic_id=cid,
                patient_id=PATIENT_ID,
                doctor_id=did,
                room_id=uuid4(),
                slot=TimeSlot(start=T0 + timedelta(hours=hour), end=T0 + timedelta(hours=hour + 1)),
                updated_at=T0,
            )
        )
    for cid, pid, aid, txt in (
        (CLINIC_ID, PATIENT_ID, uuid4(), "Missing doc"),
        (CLINIC_ID, uuid4(), DOCTOR_ID, "Other patient"),
        (uuid4(), PATIENT_ID, DOCTOR_ID, "Foreign clinic"),
    ):
        clin.append_entry(
            ClinicalEntry(
                id=uuid4(),
                clinic_id=cid,
                consultation_id=None,
                patient_id=pid,
                author_id=aid,
                kind="NOTE",
                content=txt,
                recorded_at=T0,
            )
        )
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        assert memory_patient_assigned_staff(tx, CLINIC_ID, PATIENT_ID) == frozenset({doc.staff_id})


def test_receipt_fakes_and_policy_edges() -> None:
    """Exercise fake receipt lookup/conflict and field-scoped clinical read/prescribe denials."""
    from clinic_management.application.clinical.auth import (
        ensure_clinical_read,
        ensure_services_read,
        resolve_doctor_staff_id,
    )
    from clinic_management.domain.clinical.enums import ConsultationStatus
    from clinic_management.domain.shared.errors import ValidationError

    store = MemoryStore()
    clin = InMemoryClinicalRepository(store)
    clin.add_consultation(
        Consultation(
            id=CONS_ID,
            clinic_id=CLINIC_ID,
            patient_id=PATIENT_ID,
            appointment_id=APPT_ID,
            doctor_id=DOCTOR_ID,
            note="Note",
            created_at=T0,
            updated_at=T0,
        )
    )
    doc = DoctorProfile(
        id=DOCTOR_ID,
        clinic_id=CLINIC_ID,
        staff_id=UUID("00000000-0000-0000-0000-000000000304"),
        specialty="Gen",
        licence_number="LIC-1",
    )
    InMemoryStaffRepository(store).add_doctor(doc)
    cancelled_appt = Appointment(
        id=APPT_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        room_id=uuid4(),
        slot=TimeSlot(start=T0, end=T0 + timedelta(minutes=30)),
        updated_at=T0,
    )
    cancelled_appt.cancel("No show", at=T0)
    InMemoryAppointmentRepository(store).add(cancelled_appt)
    receipts = InMemoryReceiptRepository(store, CLINIC_ID)
    principal = Principal(
        account_id=uuid4(),
        clinic_id=CLINIC_ID,
        membership_id=uuid4(),
        staff_id=doc.staff_id,
        patient_id=None,
        roles=frozenset({Role.DOCTOR}),
        auth_version=1,
    )
    ctx = CommandContext(principal=principal, key=uuid4(), correlation_id=uuid4())
    with pytest.raises(ValueError):
        receipts.lock_and_find(ctx, operation="Op", digest=b"short")
    assert receipts.lookup(CLINIC_ID, principal.account_id, ctx.key) is None
    assert receipts.lock_and_find(ctx, operation="Op", digest=bytes(32)) is None
    saved_rec = CommandReceipt(
        key=ctx.key,
        operation="Op",
        resource_id=CONS_ID,
        resource_version=0,
        committed_at=T0,
    )
    with pytest.raises(ValueError):
        receipts.save(ctx, saved_rec, digest=b"z" * 32)
    receipts.save(ctx, saved_rec, digest=bytes(32))
    assert receipts.lookup(CLINIC_ID, principal.account_id, ctx.key) == saved_rec

    no_field_policy = AccessPolicy(
        grants=(
            RoleGrant(
                role=Role.DOCTOR,
                permission=Permission.CLINICAL_READ,
                scope=AccessScope.CLINIC,
                fields=frozenset(),
            ),
            RoleGrant(
                role=Role.DOCTOR,
                permission=Permission.PRESCRIBE,
                scope=AccessScope.ASSIGNED,
                fields=frozenset(),
            ),
        )
    )
    with pytest.raises(PermissionDeniedError):
        ensure_clinical_read(
            no_field_policy,
            principal,
            clinic_id=uuid4(),
            patient_id=PATIENT_ID,
            assigned_staff_ids=frozenset(),
        )
    with pytest.raises(PermissionDeniedError):
        ensure_services_read(no_field_policy, principal, clinic_id=uuid4())

    wf = ClinicalService(
        lambda *, clinic_id: MemoryVisitTransaction(store, clinic_id),
        clock=FrozenClock(current=T0),
        ids=SequenceIdGenerator([UUID(int=idx) for idx in range(800, 820)]),
        policy=no_field_policy,
        assigned_staff=memory_patient_assigned_staff,
    )
    with pytest.raises(PermissionDeniedError):
        wf.consultation(principal, consultation_id=CONS_ID)
    item1 = PrescriptionItem(
        medication=Medication(name="Med1"), dose="1", route="oral", frequency="od", duration="1d"
    )
    rx_ctx = CommandContext(principal=principal, key=uuid4(), correlation_id=uuid4())
    with pytest.raises(InvalidTransitionError):
        wf.prescribe(rx_ctx, consultation_id=CONS_ID, items=(item1,))
    with pytest.raises(ValidationError):
        wf.prescribe(rx_ctx, consultation_id=CONS_ID, items=[item1])  # type: ignore[arg-type]
    with MemoryVisitTransaction(store, CLINIC_ID) as tx:
        with pytest.raises(NotFoundError):
            resolve_doctor_staff_id(tx, CLINIC_ID, uuid4())
    assert ConsultationStatus.DRAFT.value == "DRAFT"


def test_workflow_replay_and_stale_finalize_branches() -> None:
    """Exercise save_note replay, finalize replay/stale, amend replay and prescribe replay."""
    from clinic_management.application.contracts.paging import PageRequest
    from tests.unit.application.test_clinical_workflow import APPT_ID as WF_APPT
    from tests.unit.application.test_clinical_workflow import _ctx, _setup_clinic

    _, workflow, doc_a, _, _ = _setup_clinic()
    cons = workflow.start(_ctx(doc_a), appointment_id=WF_APPT, note="Draft")
    save_ctx = _ctx(doc_a)
    r_save = workflow.save_note(
        save_ctx, consultation_id=cons.resource_id, note="V1", expected_version=0
    )
    assert (
        workflow.save_note(
            save_ctx, consultation_id=cons.resource_id, note="V1", expected_version=0
        )
        == r_save
    )

    with pytest.raises(ConcurrencyError):
        workflow.finalize(_ctx(doc_a), consultation_id=cons.resource_id, expected_version=0)
    fin_ctx = _ctx(doc_a)
    r_fin = workflow.finalize(fin_ctx, consultation_id=cons.resource_id, expected_version=1)
    assert workflow.finalize(fin_ctx, consultation_id=cons.resource_id, expected_version=1) == r_fin

    summary_id = (
        workflow.history(
            doc_a,
            patient_id=UUID("00000000-0000-0000-0000-000000000202"),
            page=PageRequest(limit=5),
        )
        .items[0]
        .entry_id
    )
    amend_ctx = _ctx(doc_a)
    r_amend = workflow.amend(
        amend_ctx, entry_id=summary_id, reason="Clarify", replacement_content="Corr"
    )
    assert (
        workflow.amend(amend_ctx, entry_id=summary_id, reason="Clarify", replacement_content="Corr")
        == r_amend
    )

    rx_ctx = _ctx(doc_a)
    items = (
        PrescriptionItem(
            medication=Medication(name="MedA"),
            dose="1",
            route="oral",
            frequency="od",
            duration="1d",
        ),
    )
    r_rx = workflow.prescribe(rx_ctx, consultation_id=cons.resource_id, items=items)
    assert workflow.prescribe(rx_ctx, consultation_id=cons.resource_id, items=items) == r_rx
    with pytest.raises(ConflictError) as reuse_err:
        workflow.prescribe(
            rx_ctx,
            consultation_id=cons.resource_id,
            items=(
                PrescriptionItem(
                    medication=Medication(name="OtherMed"),
                    dose="1",
                    route="oral",
                    frequency="od",
                    duration="1d",
                ),
            ),
        )
    assert reuse_err.value.code == "COMMAND_CONFLICT"
