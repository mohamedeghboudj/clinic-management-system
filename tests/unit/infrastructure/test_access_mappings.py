"""Unit tests for PostgreSQL membership, role, and grant mappings."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.policy import ResourceContext
from clinic_management.domain.shared.errors import PermissionDeniedError
from clinic_management.infrastructure.persistence.access import PostgresAccessRepository
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    CLINIC_B_ID,
    DOCTOR_ACCOUNT_ID,
    DOCTOR_MEMBERSHIP_ID,
    DOCTOR_STAFF_ID,
    make_clinic_b_principal,
    make_doctor_principal,
    make_secretary_principal,
)


def test_load_policy_groups_grants_and_preserves_empty_fields() -> None:
    """Load RoleGrants with explicit field sets and keep action-only grants empty."""
    conn = MagicMock()
    cursor = conn.execute.return_value
    cursor.fetchall.return_value = [
        {
            "role": "SECRETARY",
            "permission": "PATIENT_READ",
            "scope": "CLINIC",
            "field_name": "display_name",
        },
        {
            "role": "SECRETARY",
            "permission": "PATIENT_READ",
            "scope": "CLINIC",
            "field_name": "patient_number",
        },
        {
            "role": "SECRETARY",
            "permission": "PATIENT_WRITE",
            "scope": "CLINIC",
            "field_name": None,
        },
    ]

    repo = PostgresAccessRepository(conn, CLINIC_A_ID)
    policy = repo.load_policy(CLINIC_A_ID)
    assert len(policy.grants) == 2

    secretary = make_secretary_principal()
    resource = ResourceContext(
        clinic_id=CLINIC_A_ID,
        patient_id=None,
        assigned_staff_ids=frozenset(),
        available_fields=frozenset({"patient_number", "display_name", "phone"}),
    )
    policy.require(secretary, Permission.PATIENT_READ, resource)
    assert policy.allowed_fields(secretary, Permission.PATIENT_READ, resource) == frozenset(
        {"patient_number", "display_name"}
    )
    assert policy.allowed_fields(secretary, Permission.PATIENT_WRITE, resource) == frozenset()

    with pytest.raises(PermissionDeniedError):
        policy.require(make_clinic_b_principal(), Permission.PATIENT_READ, resource)


def test_get_membership_and_cross_clinic_isolation() -> None:
    """Resolve clinic membership with roles and deny mismatched clinic requests."""
    conn = MagicMock()
    membership_cursor = MagicMock()
    membership_cursor.fetchone.return_value = {
        "id": DOCTOR_MEMBERSHIP_ID,
        "clinic_id": CLINIC_A_ID,
        "account_id": DOCTOR_ACCOUNT_ID,
        "staff_id": DOCTOR_STAFF_ID,
        "patient_id": None,
        "active": True,
        "version": 0,
    }
    roles_cursor = MagicMock()
    roles_cursor.fetchall.return_value = [{"role": "DOCTOR"}]
    grant_cursor = MagicMock()
    grant_cursor.fetchall.return_value = [
        {
            "role": "DOCTOR",
            "permission": "PATIENT_READ",
            "scope": AccessScope.CLINIC.value,
            "field_name": "display_name",
        }
    ]

    def execute(sql: str, params: tuple[object, ...] | None = None) -> MagicMock:
        """Route SQL queries to synthetic membership and grant rows."""
        if "FROM clinic_app.membership_role" in sql:
            return roles_cursor
        if "FROM clinic_app.membership" in sql:
            return membership_cursor
        if "FROM clinic_app.role_grant" in sql:
            return grant_cursor
        return MagicMock()

    conn.execute.side_effect = execute
    repo = PostgresAccessRepository(conn, CLINIC_A_ID)

    membership = repo.get_membership(DOCTOR_ACCOUNT_ID, CLINIC_A_ID)
    assert membership is not None
    assert membership.roles == frozenset({Role.DOCTOR})
    assert repo.get_membership(DOCTOR_ACCOUNT_ID, CLINIC_B_ID) is None
    assert repo.load_policy(CLINIC_B_ID).grants == ()
    assert repo.is_patient_visible(make_doctor_principal(), permission=Permission.PATIENT_READ)
    assert not repo.is_patient_visible(
        make_clinic_b_principal(), permission=Permission.PATIENT_READ
    )
    assert not repo.is_patient_visible(
        make_doctor_principal(), permission=Permission.PAYMENT_RECORD
    )
    membership_cursor.fetchone.return_value = None
    assert repo.get_membership(DOCTOR_ACCOUNT_ID, CLINIC_A_ID) is None
    assert not repo.is_patient_visible(make_doctor_principal(), permission=Permission.PATIENT_READ)
