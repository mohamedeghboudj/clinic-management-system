"""Assigned staff reads must stay restricted to the authenticated doctor."""

from dataclasses import replace
from datetime import date
from uuid import uuid4

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.shared.errors import PermissionDeniedError
from tests.unit.application.test_booking_workflow import _seed_environment


def test_assigned_doctor_isolation() -> None:
    """Enforce resource and schedule boundaries for separate clinic identities."""
    _, service, _, actor, _, _, doctor_id, _ = _seed_environment()
    service._policy = AccessPolicy(
        grants=(
            RoleGrant(
                role=Role.DOCTOR,
                permission=Permission.APPOINTMENT_READ,
                scope=AccessScope.ASSIGNED,
                fields=frozenset(),
            ),
        )
    )
    doctor = replace(actor, roles=frozenset({Role.DOCTOR}))
    peer = replace(doctor, staff_id=uuid4(), account_id=uuid4(), membership_id=uuid4())
    page = PageRequest()
    day = date(2026, 11, 9)
    assert [d.id for d in service.resources(doctor, kind="doctor", page=page).items] == [doctor_id]
    assert not service.resources(peer, kind="doctor", page=page).items
    assert not service.resources(doctor, kind="room", page=page).items
    assert not service.schedule(doctor, doctor_id=doctor_id, day=day, page=page).items
    for other in (peer, actor):
        with pytest.raises(PermissionDeniedError):
            service.schedule(other, doctor_id=doctor_id, day=day, page=page)
    with pytest.raises(PermissionDeniedError):
        service.schedule(doctor, doctor_id=uuid4(), day=day, page=page)
