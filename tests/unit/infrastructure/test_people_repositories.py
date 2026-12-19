"""Unit tests for PostgreSQL Person, Patient, and Staff repositories."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from psycopg import errors as db_errors

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from clinic_management.infrastructure.persistence.people import (
    PostgresPatientRepository,
    PostgresPersonRepository,
    PostgresStaffRepository,
)
from tests.support.m2_fixtures import CLINIC_A_ID, CLINIC_B_ID, make_synthetic_patient


def test_person_repository_crud_and_clinic_visibility() -> None:
    """Enforce clinic visibility on get, duplicate conflict on add, and version on save."""
    conn = MagicMock()
    repo = PostgresPersonRepository(conn, CLINIC_A_ID)
    person, _ = make_synthetic_patient(clinic_id=CLINIC_A_ID)

    assert repo.get(CLINIC_B_ID, person.id) is None
    conn.execute.return_value.fetchone.return_value = {
        "id": person.id,
        "given_name": person.given_name,
        "family_name": person.family_name,
        "birth_date": person.birth_date,
        "phone": person.contact.phone,
        "email": None,
        "address_line1": None,
        "city": None,
        "region": None,
        "postal_code": None,
        "country_code": None,
        "version": 0,
    }
    loaded = repo.get(CLINIC_A_ID, person.id)
    assert loaded is not None
    assert loaded.id == person.id

    repo.add(person)
    conn.execute.side_effect = db_errors.UniqueViolation()
    with pytest.raises(ConflictError):
        repo.add(person)

    conn.execute.side_effect = None
    conn.execute.reset_mock()
    with pytest.raises(PermissionDeniedError) as exc_info:
        repo.save(person, expected_version=0)
    assert exc_info.value.code == "OPERATION_UNSUPPORTED"
    assert exc_info.value.message_key == "person.update.deferred"
    conn.execute.assert_not_called()


def test_patient_repository_search_pagination_and_concurrency() -> None:
    """Paginate clinic-scoped patient search and reject mismatched cursors."""
    conn = MagicMock()
    repo = PostgresPatientRepository(conn, CLINIC_A_ID)
    p1_id, p2_id = uuid4(), uuid4()
    conn.execute.return_value.fetchall.return_value = [
        {
            "id": p1_id,
            "patient_number": "PAT-000001",
            "given_name": "Yasmine",
            "family_name": "Haddad",
            "phone": "+213555010101",
            "version": 0,
        },
        {
            "id": p2_id,
            "patient_number": "PAT-000002",
            "given_name": "Yacine",
            "family_name": "Brahimi",
            "phone": None,
            "version": 0,
        },
    ]

    page = repo.search(CLINIC_A_ID, "Ya", PageRequest(limit=1))
    assert len(page.items) == 1
    assert page.items[0].patient_id == p1_id
    assert page.next_cursor is not None

    with pytest.raises(ValidationError):
        repo.search(CLINIC_A_ID, "Other", PageRequest(limit=1, cursor=page.next_cursor))

    assert repo.search(CLINIC_B_ID, "Ya", PageRequest(limit=1)).items == ()

    conn.execute.return_value.rowcount = 0
    conn.execute.return_value.fetchone.return_value = None
    patient = Patient(
        id=p1_id,
        clinic_id=CLINIC_A_ID,
        person_id=uuid4(),
        patient_number="PAT-000001",
    )
    with pytest.raises(NotFoundError):
        repo.save(patient, expected_version=0)

    conn.execute.return_value.rowcount = 1
    repo.save(patient, expected_version=0)
    assert repo.get(CLINIC_B_ID, p1_id) is None
    conn.execute.return_value.fetchone.return_value = {
        "clinic_id": CLINIC_A_ID,
        "id": p1_id,
        "person_id": patient.person_id,
        "patient_number": "PAT-000001",
        "emergency_phone": None,
        "emergency_email": None,
        "archived_at": None,
        "version": 0,
    }
    loaded_patient = repo.get(CLINIC_A_ID, p1_id)
    assert loaded_patient is not None
    assert loaded_patient.patient_number == "PAT-000001"

    conn.execute.return_value.fetchone.return_value = {"last_number": 17}
    assert repo.next_patient_number(CLINIC_A_ID) == "PAT-000018"
    lock, read = conn.execute.call_args_list[-2:]
    assert "pg_advisory_xact_lock" in lock.args[0]
    assert lock.args[1] == (f"patient-number:{CLINIC_A_ID}",)
    assert "MAX(" in read.args[0] and read.args[1] == (CLINIC_A_ID,)

    page2 = repo.search(CLINIC_A_ID, "Ya", PageRequest(limit=1, cursor=page.next_cursor))
    assert len(page2.items) == 1

    wrong_clinic_patient = Patient(
        id=uuid4(),
        clinic_id=CLINIC_B_ID,
        person_id=uuid4(),
        patient_number="PAT-000009",
    )
    with pytest.raises(ValueError):
        repo.add(wrong_clinic_patient)
    with pytest.raises(ValueError):
        repo.save(wrong_clinic_patient, expected_version=0)
    with pytest.raises(ValueError):
        repo.next_patient_number(CLINIC_B_ID)


def test_staff_and_doctor_repository_operations() -> None:
    """Persist and retrieve StaffProfile and DoctorProfile within clinic scope."""
    conn = MagicMock()
    repo = PostgresStaffRepository(conn, CLINIC_A_ID)
    staff = StaffProfile(
        id=uuid4(),
        clinic_id=CLINIC_A_ID,
        person_id=uuid4(),
        staff_number="STF-001",
        hired_on=date(2026, 1, 1),
    )
    doctor = DoctorProfile(
        id=uuid4(),
        clinic_id=CLINIC_A_ID,
        staff_id=staff.id,
        specialty="Cardiology",
        licence_number="LIC-123",
    )
    repo.add(staff)
    repo.add_doctor(doctor)
    assert repo.get(CLINIC_B_ID, staff.id) is None
    assert repo.get_doctor(CLINIC_B_ID, doctor.id) is None

    conn.execute.return_value.fetchone.return_value = {
        "clinic_id": CLINIC_A_ID,
        "id": doctor.id,
        "staff_id": staff.id,
        "specialty": "Cardiology",
        "licence_number": "LIC-123",
        "active": True,
        "version": 0,
    }
    loaded_doc = repo.get_doctor(CLINIC_A_ID, doctor.id)
    assert loaded_doc is not None
    assert loaded_doc.licence_number == "LIC-123"

    conn.execute.return_value.rowcount = 0
    conn.execute.return_value.fetchone.return_value = {"1": 1}
    with pytest.raises(ConcurrencyError):
        repo.save_doctor(doctor, expected_version=0)
    with pytest.raises(ConcurrencyError):
        repo.save(staff, expected_version=0)

    conn.execute.return_value.rowcount = 1
    repo.save(staff, expected_version=0)
    repo.save_doctor(doctor, expected_version=0)

    conn.execute.return_value.fetchone.return_value = {
        "clinic_id": CLINIC_A_ID,
        "id": staff.id,
        "person_id": staff.person_id,
        "staff_number": "STF-001",
        "hired_on": date(2026, 1, 1),
        "active": True,
        "version": 0,
    }
    loaded_staff = repo.get(CLINIC_A_ID, staff.id)
    assert loaded_staff is not None
    assert loaded_staff.staff_number == "STF-001"

    conn.execute.return_value.rowcount = 0
    conn.execute.return_value.fetchone.return_value = None
    with pytest.raises(NotFoundError):
        repo.save(staff, expected_version=0)
    with pytest.raises(NotFoundError):
        repo.save_doctor(doctor, expected_version=0)

    conn.execute.side_effect = db_errors.UniqueViolation()
    with pytest.raises(ConflictError):
        repo.add(staff)
    with pytest.raises(ConflictError):
        repo.add_doctor(doctor)
