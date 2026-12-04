"""Branch-complete edge tests for PostgreSQL clinical adapters, mappers and SQL errors."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import Prescription, PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    PersistenceError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money
from clinic_management.infrastructure.persistence._clinical_mappers import (
    hydrate_amendment,
    hydrate_prescription,
    hydrate_service_item,
)
from clinic_management.infrastructure.persistence.clinical_catalog import (
    PostgresBillableVisitSource,
    PostgresServiceCatalogRepository,
)
from clinic_management.infrastructure.persistence.clinical_repo import PostgresClinicalRepository
from clinic_management.infrastructure.persistence.sql import (
    as_uuid,
    decode_cursor,
    encode_cursor,
    raise_mapped_db_error,
)
from tests.unit.infrastructure.test_clinical_postgres_repos import (
    AMEND_ID,
    APPT_ID,
    CLINIC_ID,
    CONS_ID,
    DOCTOR_ID,
    ENTRY_ID,
    OTHER_CLINIC,
    PATIENT_ID,
    RX_ID,
    SVC_ID,
    T0,
    _DbError,
    _FakeCursor,
    _ScriptedSession,
    _service_row,
)


def test_sql_cause_mappers_and_corrupt_rows() -> None:
    """Verify nested SQLSTATE causes, cursor edge failures and corrupt row handling."""
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = _DbError("40001")
    with pytest.raises(ConflictError):
        raise_mapped_db_error(wrapped)

    with pytest.raises(PersistenceError):
        as_uuid(999)
    bad_cursor = encode_cursor({"wrong": "value"})
    with pytest.raises(ValidationError):
        decode_cursor(bad_cursor, required_keys=frozenset({"id"}))

    with pytest.raises(PersistenceError):
        hydrate_amendment({"clinic_id": OTHER_CLINIC}, clinic_id=CLINIC_ID)
    with pytest.raises(PersistenceError):
        hydrate_service_item({"clinic_id": OTHER_CLINIC}, clinic_id=CLINIC_ID)
    with pytest.raises(PersistenceError):
        hydrate_service_item(
            {
                "clinic_id": CLINIC_ID,
                "id": SVC_ID,
                "code": "X",
                "description": "D",
                "price": Decimal("10.00"),
                "currency": "DZD",
                "duration_minutes": "bad",
                "active": True,
                "version": 0,
            },
            clinic_id=CLINIC_ID,
        )
    with pytest.raises(PersistenceError):
        hydrate_prescription(
            {
                "clinic_id": CLINIC_ID,
                "id": RX_ID,
                "consultation_id": None,
                "patient_id": PATIENT_ID,
                "doctor_id": DOCTOR_ID,
                "status": "DRAFT",
                "issued_at": None,
                "cancel_reason": None,
                "cancelled_at": None,
                "version": 0,
            },
            [
                {
                    "medication_name": "Med",
                    "strength": 123,
                    "form": None,
                    "dose": "1",
                    "route": "oral",
                    "frequency": "od",
                    "duration": "1d",
                    "instructions": None,
                }
            ],
            clinic_id=CLINIC_ID,
        )


def test_postgres_catalog_and_billable_source_error_paths() -> None:
    """Exercise PostgresServiceCatalogRepository and PostgresBillableVisitSource errors."""
    item = ServiceCatalogItem(
        id=SVC_ID,
        clinic_id=CLINIC_ID,
        code="SVC-01",
        description="Consult",
        price=Money(amount=Decimal("1000.00"), currency="DZD"),
    )
    cursor_tok = encode_cursor({"code": "SVC-01", "id": str(SVC_ID)})
    session = _ScriptedSession(
        [
            _FakeCursor(),
            _DbError("23505"),
            _FakeCursor(one={"version": 1}),
            _FakeCursor(one=None),
            _FakeCursor(one=None),
            _FakeCursor(one=None),
            _FakeCursor(one={"found": 1}),
            _DbError("23505"),
            _FakeCursor(many=[_service_row(active=True)]),
        ]
    )
    cat = PostgresServiceCatalogRepository(session, CLINIC_ID)
    assert cat.get(OTHER_CLINIC, SVC_ID) is None
    assert cat.list_active(OTHER_CLINIC, PageRequest()).items == ()
    cat.add(item)
    with pytest.raises(ConflictError):
        cat.add(item)
    cat.save(item, expected_version=0)
    with pytest.raises(NotFoundError):
        cat.save(item, expected_version=0)
    with pytest.raises(ConcurrencyError):
        cat.save(item, expected_version=0)
    with pytest.raises(ConflictError):
        cat.save(item, expected_version=0)
    assert len(cat.list_active(CLINIC_ID, PageRequest(limit=5, cursor=cursor_tok)).items) == 1
    with pytest.raises(PermissionDeniedError):
        cat.add(
            ServiceCatalogItem(
                id=SVC_ID,
                clinic_id=OTHER_CLINIC,
                code="X",
                description="D",
                price=Money(amount=Decimal("10.00"), currency="DZD"),
            )
        )

    src_sess = _ScriptedSession(
        [
            _FakeCursor(one=None),
            _FakeCursor(one={"patient_id": uuid4(), "status": "FINAL"}),
            _FakeCursor(one={"patient_id": PATIENT_ID, "status": "FINAL"}),
            _FakeCursor(one=None),
            _FakeCursor(one={"patient_id": PATIENT_ID, "status": "FINAL"}),
            _FakeCursor(one=_service_row(active=False)),
        ]
    )
    src = PostgresBillableVisitSource(src_sess, CLINIC_ID)
    with pytest.raises(NotFoundError):
        src.snapshot(OTHER_CLINIC, PATIENT_ID, CONS_ID, SVC_ID)
    for _ in range(4):
        with pytest.raises(NotFoundError):
            src.snapshot(CLINIC_ID, PATIENT_ID, CONS_ID, SVC_ID)


def test_postgres_consultation_and_entry_edge_branches() -> None:
    """Exercise consultation duplicate/stale errors and linked entry/amendment guards."""
    draft = Consultation(
        id=CONS_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        appointment_id=APPT_ID,
        doctor_id=DOCTOR_ID,
        note="Draft",
        created_at=T0,
        updated_at=T0,
    )
    cons_row = {
        "clinic_id": CLINIC_ID,
        "id": CONS_ID,
        "patient_id": PATIENT_ID,
        "appointment_id": APPT_ID,
        "doctor_id": DOCTOR_ID,
        "note": "Draft",
        "created_at": T0,
        "updated_at": T0,
        "status": "DRAFT",
        "finalized_at": None,
        "version": 0,
    }
    hist_cursor = encode_cursor({"recorded_at": T0.isoformat(), "id": str(ENTRY_ID)})
    session = _ScriptedSession(
        [
            _FakeCursor(one=None),
            _FakeCursor(one={"patient_id": uuid4(), "doctor_id": DOCTOR_ID}),
            _FakeCursor(one={"patient_id": PATIENT_ID, "doctor_id": DOCTOR_ID}),
            _DbError("23505"),
            _FakeCursor(one=None),
            _FakeCursor(one=None),
            _DbError("23505"),
            _FakeCursor(one=cons_row),
            _FakeCursor(),
            _FakeCursor(one=None),
            _FakeCursor(many=[]),
        ]
    )
    repo = PostgresClinicalRepository(session, CLINIC_ID)
    with pytest.raises(NotFoundError):
        repo.add_consultation(draft)
    with pytest.raises(ValidationError):
        repo.add_consultation(draft)
    with pytest.raises(ConflictError):
        repo.add_consultation(draft)
    with pytest.raises(NotFoundError):
        repo.save_consultation(draft, expected_version=0)
    with pytest.raises(ConflictError):
        repo.save_consultation(draft, expected_version=0)

    linked_entry = ClinicalEntry(
        id=ENTRY_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        consultation_id=CONS_ID,
        author_id=DOCTOR_ID,
        kind="note",
        content="Note",
        recorded_at=T0,
    )
    repo.append_entry(linked_entry)
    with pytest.raises(NotFoundError):
        repo.append_amendment(
            ClinicalAmendment(
                id=AMEND_ID,
                clinic_id=CLINIC_ID,
                patient_id=PATIENT_ID,
                entry_id=ENTRY_ID,
                author_id=DOCTOR_ID,
                reason="Fix",
                replacement_content="Fixed",
                recorded_at=T0,
            )
        )
    assert repo.get_entry(OTHER_CLINIC, ENTRY_ID) is None
    assert repo.list_amendments(OTHER_CLINIC, ENTRY_ID) == ()
    assert repo.get_amendment(OTHER_CLINIC, AMEND_ID) is None
    assert repo.list_history(OTHER_CLINIC, PATIENT_ID, PageRequest()).items == ()
    assert repo.list_history(CLINIC_ID, PATIENT_ID, PageRequest(cursor=hist_cursor)).items == ()


def test_postgres_prescription_repo_edge_branches() -> None:
    """Exercise linked prescription inserts, immutable order rejection and stale saves."""
    cons_row = {
        "clinic_id": CLINIC_ID,
        "id": CONS_ID,
        "patient_id": PATIENT_ID,
        "appointment_id": APPT_ID,
        "doctor_id": DOCTOR_ID,
        "note": "Draft",
        "created_at": T0,
        "updated_at": T0,
        "status": "DRAFT",
        "finalized_at": None,
        "version": 0,
    }
    med1, med2 = Medication(name="Med1"), Medication(name="Med2")
    item1 = PrescriptionItem(medication=med1, dose="1", route="oral", frequency="od", duration="1d")
    item2 = PrescriptionItem(medication=med2, dose="2", route="oral", frequency="od", duration="1d")
    rx_two = Prescription(
        id=RX_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        consultation_id=CONS_ID,
    )
    rx_two.add_item(item1)
    rx_two.add_item(item2)
    rx_row_v0 = {
        "clinic_id": CLINIC_ID,
        "id": RX_ID,
        "consultation_id": CONS_ID,
        "patient_id": PATIENT_ID,
        "doctor_id": DOCTOR_ID,
        "status": "DRAFT",
        "issued_at": None,
        "cancel_reason": None,
        "cancelled_at": None,
        "version": 0,
    }
    item1_row = {
        "position": 0,
        "medication_name": "Med1",
        "strength": None,
        "form": None,
        "dose": "1",
        "route": "oral",
        "frequency": "od",
        "duration": "1d",
        "instructions": None,
    }
    session = _ScriptedSession(
        [
            _FakeCursor(one=cons_row),
            _FakeCursor(),
            _FakeCursor(),
            _FakeCursor(),
            _FakeCursor(one=None),
            _FakeCursor(one=rx_row_v0),
            _FakeCursor(many=[item1_row]),
            _FakeCursor(one=rx_row_v0),
            _FakeCursor(many=[item1_row]),
            _FakeCursor(one=rx_row_v0),
            _FakeCursor(many=[item1_row]),
            _FakeCursor(one={"version": 1}),
            _FakeCursor(),
        ]
    )
    repo = PostgresClinicalRepository(session, CLINIC_ID)
    assert repo.get_prescription(OTHER_CLINIC, RX_ID) is None
    repo.add_prescription(rx_two)
    with pytest.raises(NotFoundError):
        repo.save_prescription(rx_two, expected_version=0)
    with pytest.raises(ConcurrencyError):
        repo.save_prescription(rx_two, expected_version=99)
    with pytest.raises(ConflictError):
        repo.save_prescription(
            Prescription(
                id=RX_ID,
                clinic_id=CLINIC_ID,
                patient_id=PATIENT_ID,
                doctor_id=DOCTOR_ID,
                consultation_id=CONS_ID,
            ),
            expected_version=0,
        )
    repo.save_prescription(rx_two, expected_version=0)
