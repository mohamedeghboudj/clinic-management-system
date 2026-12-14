"""Independent M3 verification of M2 identity, access policy, people and paging contracts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.domain.access.account import UserAccount
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.access.session import Session
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.person import Person
from clinic_management.domain.shared.address import Address
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import (
    InvalidTransitionError,
    PermissionDeniedError,
    ValidationError,
)


def test_disabled_account_and_auth_version_invalidate_sessions() -> None:
    """Disabling an account bumps auth_version and invalidates active sessions."""
    now = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
    account = UserAccount(
        id=uuid4(),
        person_id=uuid4(),
        username="staff.test",
        password_hash="argon2id$v=19$synthetic_hash",  # pragma: allowlist secret
    )
    session = Session(
        id=uuid4(),
        account_id=account.id,
        auth_version=account.auth_version,
        refresh_token_hash="sha256$synthetic_refresh_hash",  # pragma: allowlist secret
        created_at=now,
        expires_at=now + timedelta(hours=4),
    )
    assert session.is_valid(
        at=now + timedelta(minutes=10), current_auth_version=account.auth_version
    )
    assert "synthetic_hash" not in repr(account)
    assert "synthetic_refresh_hash" not in repr(session)

    account.disable()
    assert account.enabled is False
    assert not session.is_valid(
        at=now + timedelta(minutes=10), current_auth_version=account.auth_version
    )

    with pytest.raises(InvalidTransitionError):
        account.disable()


def test_expired_and_revoked_sessions_are_invalid() -> None:
    """Expired or revoked sessions fail validity checks."""
    now = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
    session = Session(
        id=uuid4(),
        account_id=uuid4(),
        auth_version=1,
        refresh_token_hash="sha256$synthetic",  # pragma: allowlist secret
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )
    assert not session.is_valid(at=now + timedelta(hours=1), current_auth_version=1)
    session.revoke(at=now + timedelta(minutes=5))
    assert not session.is_valid(at=now + timedelta(minutes=10), current_auth_version=1)


def test_cross_clinic_and_secretary_clinical_access_denied() -> None:
    """Cross-clinic requests and secretary clinical reads/writes are denied server-side."""
    clinic_a = uuid4()
    clinic_b = uuid4()
    doctor_staff_id = uuid4()
    patient_id = uuid4()

    policy = AccessPolicy(
        grants=(
            RoleGrant(
                role=Role.SECRETARY,
                permission=Permission.PATIENT_READ,
                scope=AccessScope.CLINIC,
                fields=frozenset({"patient_number", "display_name"}),
            ),
            RoleGrant(
                role=Role.DOCTOR,
                permission=Permission.CLINICAL_READ,
                scope=AccessScope.ASSIGNED,
                fields=frozenset({"note"}),
            ),
        )
    )
    secretary = Principal(
        account_id=uuid4(),
        clinic_id=clinic_a,
        membership_id=uuid4(),
        staff_id=uuid4(),
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    resource_a = ResourceContext(
        clinic_id=clinic_a,
        patient_id=patient_id,
        assigned_staff_ids=frozenset({doctor_staff_id}),
        available_fields=frozenset({"patient_number", "display_name", "note"}),
    )
    resource_b = ResourceContext(
        clinic_id=clinic_b,
        patient_id=patient_id,
        assigned_staff_ids=frozenset({doctor_staff_id}),
        available_fields=frozenset({"patient_number", "display_name", "note"}),
    )

    policy.require(secretary, Permission.PATIENT_READ, resource_a)
    assert policy.allowed_fields(secretary, Permission.PATIENT_READ, resource_a) == frozenset(
        {"patient_number", "display_name"}
    )

    with pytest.raises(PermissionDeniedError):
        policy.require(secretary, Permission.CLINICAL_READ, resource_a)
    with pytest.raises(PermissionDeniedError):
        policy.require(secretary, Permission.PATIENT_READ, resource_b)


def test_patient_archival_safe_form_errors_and_stable_paging() -> None:
    """Patient lifecycle, contact/address validation errors and bounded paging hold."""
    now = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
    patient = Patient(
        id=uuid4(),
        clinic_id=uuid4(),
        person_id=uuid4(),
        patient_number="P-001",
    )
    assert patient.is_active()
    patient.archive(at=now)
    assert not patient.is_active()
    patient.restore()
    assert patient.is_active()

    with pytest.raises(ValidationError) as email_err:
        ContactInfo(email="not-an-email")
    assert "not-an-email" not in repr(email_err.value)
    assert email_err.value.code == "INVALID_VALUE"

    with pytest.raises(ValidationError):
        Address(line1="1 Rue", city="Algiers", country_code="INVALID")

    person = Person(
        id=uuid4(),
        given_name="  Amira  ",
        family_name="  Ziani  ",
        contact=ContactInfo(phone="0550123456"),
    )
    assert person.full_name() == "Amira Ziani"
    assert person.contact.phone == "+213550123456"

    with pytest.raises(ValidationError):
        PageRequest(limit=101)
    with pytest.raises(ValidationError):
        Page(items=(1, 2), next_cursor="bad cursor with space")
