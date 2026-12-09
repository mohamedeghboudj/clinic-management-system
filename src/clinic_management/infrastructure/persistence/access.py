"""PostgreSQL mappings for clinic memberships, roles, and permission grants."""

from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.membership import ClinicMembership
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import PermissionDeniedError
from clinic_management.infrastructure.persistence.postgres import Session


class PostgresAccessRepository:
    """Read clinic-scoped memberships, role assignments, and grant matrices on a session."""

    def __init__(self, conn: Session, clinic_id: UUID) -> None:
        """Bind the repository to the caller's active transaction and clinic."""
        self.conn = conn
        self.clinic_id = clinic_id

    def get_membership(self, account_id: UUID, clinic_id: UUID) -> ClinicMembership | None:
        """Load the ClinicMembership and its assigned roles for an account in this clinic."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(
            "SELECT id, clinic_id, account_id, staff_id, patient_id, active, version "
            "FROM clinic_app.membership WHERE clinic_id = %s AND account_id = %s",
            (clinic_id, account_id),
        ).fetchone()
        if not row:
            return None
        role_rows = self.conn.execute(
            "SELECT role FROM clinic_app.membership_role "
            "WHERE clinic_id = %s AND membership_id = %s",
            (clinic_id, row["id"]),
        ).fetchall()
        roles = frozenset(Role(str(r["role"])) for r in role_rows)
        return ClinicMembership(
            id=row["id"],
            version=int(row["version"]),
            account_id=row["account_id"],
            clinic_id=row["clinic_id"],
            staff_id=row["staff_id"],
            patient_id=row["patient_id"],
            roles=roles,
            active=bool(row["active"]),
        )

    def load_policy(self, clinic_id: UUID) -> AccessPolicy:
        """Load all explicit RoleGrant and GrantField rules for the selected clinic."""
        if clinic_id != self.clinic_id:
            return AccessPolicy(grants=())
        rows = self.conn.execute(
            "SELECT rg.role, rg.permission, rg.scope, gf.field_name "
            "FROM clinic_app.role_grant rg "
            "LEFT JOIN clinic_app.grant_field gf "
            "  ON gf.clinic_id = rg.clinic_id "
            " AND gf.role = rg.role "
            " AND gf.permission = rg.permission "
            " AND gf.scope = rg.scope "
            "WHERE rg.clinic_id = %s "
            "ORDER BY rg.role, rg.permission, rg.scope, gf.field_name",
            (clinic_id,),
        ).fetchall()
        grouped: dict[tuple[Role, Permission, AccessScope], set[str]] = defaultdict(set)
        for row in rows:
            key = (
                Role(str(row["role"])),
                Permission(str(row["permission"])),
                AccessScope(str(row["scope"])),
            )
            fields = grouped[key]
            if row["field_name"] is not None:
                fields.add(str(row["field_name"]))
        grants = tuple(
            RoleGrant(
                role=role,
                permission=permission,
                scope=scope,
                fields=frozenset(fields),
            )
            for (role, permission, scope), fields in grouped.items()
        )
        return AccessPolicy(grants=grants)

    def is_patient_visible(
        self,
        principal: Principal,
        *,
        permission: Permission,
        patient_id: UUID | None = None,
    ) -> bool:
        """Check whether the principal's current membership and policy permit a patient action."""
        if principal.clinic_id != self.clinic_id:
            return False
        membership = self.get_membership(principal.account_id, self.clinic_id)
        if membership is None or not membership.active:
            return False
        policy = self.load_policy(self.clinic_id)
        resource = ResourceContext(
            clinic_id=self.clinic_id,
            patient_id=patient_id,
            assigned_staff_ids=frozenset(),
            available_fields=frozenset(),
        )
        try:
            policy.require(principal, permission, resource)
        except PermissionDeniedError:
            return False
        return True
