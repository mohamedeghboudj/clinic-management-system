"""Authorization and server-derived doctor-assignment guards for clinical workflows."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from clinic_management.application.clinical.codec import (
    ALLOWED_SERVICES_READ_PERMISSIONS,
    CLINICAL_FIELDS,
)
from clinic_management.application.ports.visit_transaction import VisitTransaction
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import NotFoundError, PermissionDeniedError

type PolicyProvider = AccessPolicy | Callable[[VisitTransaction, UUID], AccessPolicy]
type AssignedStaffLookup = Callable[[VisitTransaction, UUID, UUID], frozenset[UUID]]


def clinical_default_grants() -> tuple[RoleGrant, ...]:
    """Return the clinical/catalog default grants used when composing unit policies.

    Note:
        Production deployments should load reviewed grants from persistent role-grant
        tables; OWNER intentionally has no implicit bypass on clinical narratives.

    Returns:
        Ordered tuple of reviewed clinical and service-read grants.
    """
    return (
        RoleGrant(
            role=Role.DOCTOR,
            permission=Permission.CLINICAL_READ,
            scope=AccessScope.ASSIGNED,
            fields=CLINICAL_FIELDS,
        ),
        RoleGrant(
            role=Role.DOCTOR,
            permission=Permission.CLINICAL_WRITE,
            scope=AccessScope.ASSIGNED,
            fields=CLINICAL_FIELDS,
        ),
        RoleGrant(
            role=Role.DOCTOR,
            permission=Permission.PRESCRIBE,
            scope=AccessScope.ASSIGNED,
            fields=frozenset(),
        ),
        RoleGrant(
            role=Role.DOCTOR,
            permission=Permission.BILLING_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        ),
        RoleGrant(
            role=Role.SECRETARY,
            permission=Permission.BILLING_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        ),
        RoleGrant(
            role=Role.MANAGER,
            permission=Permission.BILLING_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        ),
        RoleGrant(
            role=Role.OWNER,
            permission=Permission.BILLING_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        ),
    )


def resolve_policy(provider: PolicyProvider, tx: VisitTransaction, clinic_id: UUID) -> AccessPolicy:
    """Obtain an ``AccessPolicy`` either directly or from a transaction callback.

    Args:
        provider: Static policy or per-transaction policy resolver.
        tx: Active unit-of-work transaction.
        clinic_id: Verified tenant clinic identifier.

    Returns:
        An ``AccessPolicy`` instance scoped to the clinic.
    """
    return provider if isinstance(provider, AccessPolicy) else provider(tx, clinic_id)


def resolve_doctor_staff_id(
    tx: VisitTransaction,
    clinic_id: UUID,
    doctor_id: UUID,
    *,
    error_key: str = "clinical.doctor.not_found",
) -> UUID:
    """Resolve the staff identifier associated with a trusted doctor profile.

    Args:
        tx: Active transaction containing staff repository.
        clinic_id: Verified clinic identifier.
        doctor_id: DoctorProfile identifier from trusted scheduling/clinical data.
        error_key: Error key raised when the doctor profile cannot be resolved.

    Returns:
        The ``staff_id`` linked to ``DoctorProfile``.

    Raises:
        NotFoundError: If no doctor profile exists in the clinic.
    """
    doctor = tx.staff.get_doctor(clinic_id, doctor_id)
    if doctor is None:
        raise NotFoundError(code="NOT_FOUND", message_key=error_key)
    return doctor.staff_id


def ensure_clinical_write(
    policy: AccessPolicy,
    principal: Principal,
    *,
    permission: Permission,
    clinic_id: UUID,
    patient_id: UUID,
    assigned_staff_id: UUID,
) -> None:
    """Verify action grant and direct clinician assignment from trusted resource data.

    Args:
        policy: Evaluated clinic access policy.
        principal: Verified server-resolved actor identity.
        permission: Required clinical mutation permission (CLINICAL_WRITE or PRESCRIBE).
        clinic_id: Trusted clinic owning the appointment/consultation/entry.
        patient_id: Trusted patient derived from the encounter.
        assigned_staff_id: Trusted ``staff_id`` derived from the encounter's doctor.

    Raises:
        PermissionDeniedError: If the actor lacks grant, clinic match, or assignment.
    """
    if (
        principal.clinic_id != clinic_id
        or principal.staff_id is None
        or principal.staff_id != assigned_staff_id
    ):
        raise PermissionDeniedError(
            code="ACCESS_DENIED",
            message_key="clinical.assignment.denied",
        )
    resource = ResourceContext(
        clinic_id=clinic_id,
        patient_id=patient_id,
        assigned_staff_ids=frozenset({assigned_staff_id}),
        available_fields=frozenset(),
    )
    policy.require(principal, permission, resource)


def ensure_clinical_read(
    policy: AccessPolicy,
    principal: Principal,
    *,
    clinic_id: UUID,
    patient_id: UUID,
    assigned_staff_ids: frozenset[UUID],
    required_fields: frozenset[str] = frozenset(),
) -> frozenset[str]:
    """Verify read permission, scope/assignment and required narrative fields.

    Args:
        policy: Evaluated clinic access policy.
        principal: Verified server-resolved actor identity.
        clinic_id: Trusted clinic identifier.
        patient_id: Target patient identifier.
        assigned_staff_ids: Server-resolved assigned staff identifiers.
        required_fields: Field names required to build the requested read DTO.

    Returns:
        Authorized subset of fields allowed for the caller.

    Raises:
        PermissionDeniedError: If action or any required response field is denied.
    """
    if principal.clinic_id != clinic_id:
        raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")
    resource = ResourceContext(
        clinic_id=clinic_id,
        patient_id=patient_id,
        assigned_staff_ids=assigned_staff_ids,
        available_fields=required_fields,
    )
    policy.require(principal, Permission.CLINICAL_READ, resource)
    allowed = policy.allowed_fields(principal, Permission.CLINICAL_READ, resource)
    if required_fields and not required_fields.issubset(allowed):
        raise PermissionDeniedError(
            code="ACCESS_DENIED",
            message_key="clinical.fields.denied",
        )
    return allowed


def ensure_services_read(
    policy: AccessPolicy,
    principal: Principal,
    *,
    clinic_id: UUID,
) -> None:
    """Verify clinic staff may read the non-clinical active billing-safe catalog projection.

    Args:
        policy: Evaluated clinic access policy.
        principal: Verified server-resolved actor identity.
        clinic_id: Clinic whose active catalog is being read.

    Raises:
        PermissionDeniedError: If no permitted billing or clinical read grant matches.
    """
    if principal.clinic_id != clinic_id:
        raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")
    resource = ResourceContext(
        clinic_id=clinic_id,
        patient_id=None,
        assigned_staff_ids=(
            frozenset({principal.staff_id}) if principal.staff_id is not None else frozenset()
        ),
        available_fields=frozenset(),
    )
    for perm in ALLOWED_SERVICES_READ_PERMISSIONS:
        try:
            policy.require(principal, perm, resource)
            return
        except PermissionDeniedError:
            continue
    raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinical.catalog.denied")
