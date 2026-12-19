"""Server-side authorization policy and helpers for scheduling workflows."""

from __future__ import annotations

from uuid import UUID

from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import PermissionDeniedError


def default_scheduling_policy() -> AccessPolicy:
    """Build the default clinic-scoped scheduling authorization policy.

    Returns:
        An ``AccessPolicy`` granting read/write scheduling permissions to
        authorized clinic roles without bypassing clinic boundaries.
    """
    read_roles = (Role.OWNER, Role.MANAGER, Role.DOCTOR, Role.NURSE, Role.SECRETARY)
    write_roles = (Role.OWNER, Role.MANAGER, Role.DOCTOR, Role.SECRETARY)
    read_grants = tuple(
        RoleGrant(
            role=role,
            permission=Permission.APPOINTMENT_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        )
        for role in read_roles
    )
    write_grants = tuple(
        RoleGrant(
            role=role,
            permission=Permission.APPOINTMENT_WRITE,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        )
        for role in write_roles
    )
    return AccessPolicy(grants=read_grants + write_grants)


def authorize_scheduling(
    policy: AccessPolicy,
    principal: Principal,
    permission: Permission,
    *,
    resource_clinic_id: UUID | None = None,
    assigned_staff_ids: frozenset[UUID] = frozenset(),
) -> None:
    """Enforce clinic-scoped scheduling permissions for the verified principal.

    Args:
        policy: Active access policy containing explicit role grants.
        principal: Server-verified authenticated clinic principal.
        permission: Scheduling permission required by the operation.
        resource_clinic_id: Owning clinic of the target resource, if loaded.
        assigned_staff_ids: Staff IDs assigned to the target resource.

    Raises:
        PermissionDeniedError: If the principal lacks the required permission or
            targets a resource belonging to a different clinic.
    """
    target_clinic = principal.clinic_id if resource_clinic_id is None else resource_clinic_id
    if target_clinic != principal.clinic_id:
        raise PermissionDeniedError(
            code="ACCESS_DENIED",
            message_key="scheduling.access_denied",
        )
    context = ResourceContext(
        clinic_id=target_clinic,
        patient_id=None,
        assigned_staff_ids=assigned_staff_ids,
        available_fields=frozenset(),
    )
    try:
        policy.require(principal, permission, context)
    except PermissionDeniedError as exc:
        raise PermissionDeniedError(
            code="ACCESS_DENIED",
            message_key="scheduling.access_denied",
        ) from exc
