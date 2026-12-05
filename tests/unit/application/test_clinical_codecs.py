"""Unit tests for clinical codec payload validation and services read grants."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from clinic_management.application.clinical.auth import ensure_services_read
from clinic_management.application.clinical.codec import (
    normalize_prescription_items,
    parse_prescription_items,
    validate_uuid_value,
)
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import PermissionDeniedError, ValidationError


def test_clinical_codec_item_and_grant_validation() -> None:
    """Verify wire prescription validation, UUID checks and missing services read grants."""
    with pytest.raises(ValidationError):
        normalize_prescription_items(["bad"])  # type: ignore[list-item]
    bad_payloads: tuple[object, ...] = (
        [],
        [{"bad": 1}],
        [{"medication": {"bad": 1}}],
        [
            {
                "medication": {"name": 123},
                "dose": "1",
                "route": "oral",
                "frequency": "od",
                "duration": "1d",
            }
        ],
        [
            {
                "medication": {"name": "Med", "strength": 5},
                "dose": "1",
                "route": "oral",
                "frequency": "od",
                "duration": "1d",
            }
        ],
    )
    for bad_items in bad_payloads:
        with pytest.raises(ValidationError):
            parse_prescription_items(bad_items)
    with pytest.raises(ValidationError):
        validate_uuid_value("not-uuid", message_key="patient.id.invalid")
    secretary = Principal(
        account_id=uuid4(),
        clinic_id=UUID("00000000-0000-0000-0000-000000000201"),
        membership_id=uuid4(),
        staff_id=uuid4(),
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    with pytest.raises(PermissionDeniedError):
        ensure_services_read(AccessPolicy(grants=()), secretary, clinic_id=secretary.clinic_id)
