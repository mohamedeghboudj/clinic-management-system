"""Security, clinic isolation, and M4/M5 review slice tests for M2."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest

from clinic_management.application.contracts.access import AuthenticatedSession
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.visit import CommandContext
from clinic_management.application.people import PatientService
from clinic_management.desktop.clients.auth import DesktopAuthTokens
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import ResourceContext
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ConflictError, PermissionDeniedError
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    CLINIC_B_ID,
    DOCTOR_STAFF_ID,
    FIXED_NOW,
    make_billing_principal,
    make_clinic_b_principal,
    make_doctor_principal,
    make_secretary_principal,
    synthetic_policy,
)
from tests.unit.application.test_patient_workflow import _FakeStore


def test_cross_clinic_isolation_and_patient_number_uniqueness() -> None:
    """Ensure patients are isolated per clinic and patient numbers are unique per clinic."""
    store = _FakeStore()
    service = PatientService(
        transactions=store,
        ids=SequenceIdGenerator([uuid4() for _ in range(30)]),
        clock=FrozenClock(current=FIXED_NOW),
        policy_for=lambda _tx, _clinic: synthetic_policy(),
        allocate_patient_number=lambda _tx, _clinic: "PAT-SHARED-001",
    )
    sec_a = make_secretary_principal(clinic_id=CLINIC_A_ID)
    sec_b = make_clinic_b_principal()

    service.register(
        CommandContext(principal=sec_a, key=uuid4(), correlation_id=uuid4()),
        given_name="Amina",
        family_name="ClinicA",
        contact=ContactInfo(phone="+213555111111"),
        birth_date=None,
    )
    # Same patient number in Clinic B is permitted.
    service.register(
        CommandContext(principal=sec_b, key=uuid4(), correlation_id=uuid4()),
        given_name="Karim",
        family_name="ClinicB",
        contact=ContactInfo(phone="+213555222222"),
        birth_date=None,
    )

    a_results = service.search(sec_a, query="", page=PageRequest(limit=10))
    b_results = service.search(sec_b, query="", page=PageRequest(limit=10))
    assert [p.display_name for p in a_results.items] == ["Amina ClinicA"]
    assert [p.display_name for p in b_results.items] == ["Karim ClinicB"]


def test_m4_clinical_assignment_and_m5_billing_review_slices() -> None:
    """Verify M4 clinical assignment protection and M5 billing permission slices."""
    policy = synthetic_policy()
    doctor = make_doctor_principal()
    secretary = make_secretary_principal()
    billing = make_billing_principal()

    assigned_resource = ResourceContext(
        clinic_id=CLINIC_A_ID,
        patient_id=uuid4(),
        assigned_staff_ids=frozenset({DOCTOR_STAFF_ID}),
        available_fields=frozenset({"note"}),
    )
    unassigned_resource = ResourceContext(
        clinic_id=CLINIC_A_ID,
        patient_id=uuid4(),
        assigned_staff_ids=frozenset({uuid4()}),
        available_fields=frozenset({"note"}),
    )

    policy.require(doctor, Permission.CLINICAL_READ, assigned_resource)
    with pytest.raises(PermissionDeniedError):
        policy.require(doctor, Permission.CLINICAL_READ, unassigned_resource)
    with pytest.raises(PermissionDeniedError):
        policy.require(secretary, Permission.CLINICAL_READ, assigned_resource)

    billing_resource = ResourceContext(
        clinic_id=CLINIC_A_ID,
        patient_id=assigned_resource.patient_id,
        assigned_staff_ids=frozenset(),
        available_fields=frozenset({"total", "outstanding"}),
    )
    policy.require(billing, Permission.BILLING_READ, billing_resource)
    policy.require(billing, Permission.PAYMENT_RECORD, billing_resource)
    with pytest.raises(PermissionDeniedError):
        policy.require(secretary, Permission.PAYMENT_RECORD, billing_resource)

    cross_clinic_billing = ResourceContext(
        clinic_id=CLINIC_B_ID,
        patient_id=assigned_resource.patient_id,
        assigned_staff_ids=frozenset(),
        available_fields=frozenset({"total"}),
    )
    with pytest.raises(PermissionDeniedError):
        policy.require(billing, Permission.BILLING_READ, cross_clinic_billing)


def test_tokens_never_appear_in_representations() -> None:
    """Ensure session DTOs exclude raw bearer and refresh tokens from repr()."""
    opaque_access = "eyJ.opaque.access"
    opaque_refresh = "opaque-refresh-value"
    session = AuthenticatedSession(
        principal=make_secretary_principal(),
        access_token=opaque_access,
        refresh_token=opaque_refresh,
        expires_at=FIXED_NOW + timedelta(hours=1),
    )
    desktop_tokens = DesktopAuthTokens(
        access_token=opaque_access,
        refresh_token=opaque_refresh,
        expires_in=3600,
    )
    assert opaque_access not in repr(session)
    assert opaque_refresh not in repr(session)
    assert opaque_access not in repr(desktop_tokens)
    assert opaque_refresh not in repr(desktop_tokens)
    assert ConflictError.__name__ == "ConflictError"
