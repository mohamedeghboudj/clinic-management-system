"""Read-only, tenant-bound projections for staff sharing a visit across workstations."""

from uuid import UUID

from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import NotFoundError, PermissionDeniedError
from clinic_management.infrastructure.persistence.access import PostgresAccessRepository
from clinic_management.infrastructure.persistence.postgres import Database, Session

_PAGE_SIZE = 50
_APPOINTMENT = """
SELECT a.patient_id, a.status, c.id AS consultation_id
FROM clinic_app.appointment a
JOIN clinic_app.doctor d ON (d.clinic_id,d.id) = (a.clinic_id,a.doctor_id)
JOIN clinic_app.staff s ON (s.clinic_id,s.id) = (d.clinic_id,d.staff_id)
LEFT JOIN clinic_app.consultation c ON (c.clinic_id,c.appointment_id) = (a.clinic_id,a.id)
WHERE a.clinic_id=%s AND a.id=%s AND s.id=%s AND d.active AND s.active
"""
_BILLABLE = """
SELECT a.patient_id, a.id AS appointment_id
FROM clinic_app.consultation c
JOIN clinic_app.appointment a ON (a.clinic_id,a.id) = (c.clinic_id,c.appointment_id)
WHERE c.clinic_id=%s AND c.id=%s AND c.status='FINAL'
"""
# The invoice version and all amounts in a page come from one statement snapshot.
_PAYMENTS = """
SELECT i.patient_id, i.version, i.currency, p.id, p.amount, p.method, p.received_at,
       p.amount - COALESCE((
           SELECT sum(r.amount) FROM clinic_app.payment_reversal r
           WHERE r.clinic_id=i.clinic_id AND r.payment_id=p.id
       ),0) AS remaining
FROM clinic_app.invoice i
LEFT JOIN clinic_app.payment p ON (p.clinic_id,p.invoice_id) = (i.clinic_id,i.id)
    AND (%s::uuid IS NULL OR p.id > %s::uuid)
WHERE i.clinic_id=%s AND i.id=%s
ORDER BY p.id LIMIT %s
"""


def _authorize(
    conn: Session,
    actor: Principal,
    patient: UUID,
    action: Permission,
    *,
    assigned: bool = False,
) -> tuple[AccessPolicy, ResourceContext]:
    """Check current grants against the patient and verified assignment from the query."""
    context = ResourceContext(
        clinic_id=actor.clinic_id,
        patient_id=patient,
        assigned_staff_ids=(
            frozenset({actor.staff_id}) if assigned and actor.staff_id is not None else frozenset()
        ),
        available_fields=frozenset(),
    )
    policy = PostgresAccessRepository(conn, actor.clinic_id).load_policy(actor.clinic_id)
    try:
        policy.require(actor, action, context)
    except PermissionDeniedError:
        raise _missing() from None
    return policy, context


def _missing() -> NotFoundError:
    """Use the same response for absent and inaccessible references."""
    return NotFoundError(code="NOT_FOUND", message_key="reference.not_found")


def _permits(
    policy: AccessPolicy, actor: Principal, permission: Permission, context: ResourceContext
) -> bool:
    """Describe current actions to the UI without granting authority over future writes."""
    try:
        policy.require(actor, permission, context)
    except PermissionDeniedError:
        return False
    return True


class PostgresReferences:
    """Load only allowlisted fields using the authenticated clinic's runtime session."""

    def __init__(self, runtime: Database) -> None:
        """Bind the same connection factory as the visit workflows."""
        self.runtime = runtime

    def appointment(self, actor: Principal, appointment_id: UUID) -> dict[str, object]:
        """Resolve one treating doctor's appointment without fetching a clinical note."""
        with self.runtime.session(actor.clinic_id) as conn:
            row = conn.execute(
                _APPOINTMENT, (actor.clinic_id, appointment_id, actor.staff_id)
            ).fetchone()
            if row is None:
                raise _missing()
            _authorize(conn, actor, row["patient_id"], Permission.CLINICAL_READ, assigned=True)
            return {
                "appointment_id": str(appointment_id),
                "patient_id": str(row["patient_id"]),
                "status": row["status"],
                "consultation_id": str(row["consultation_id"]) if row["consultation_id"] else None,
            }

    def billable(self, actor: Principal, consultation_id: UUID) -> dict[str, object]:
        """Resolve a finalized visit for a staff member allowed to create a bill."""
        with self.runtime.session(actor.clinic_id) as conn:
            row = conn.execute(_BILLABLE, (actor.clinic_id, consultation_id)).fetchone()
            if row is None:
                raise _missing()
            _authorize(conn, actor, row["patient_id"], Permission.BILLING_WRITE)
            return {
                "consultation_id": str(consultation_id),
                "appointment_id": str(row["appointment_id"]),
                "patient_id": str(row["patient_id"]),
            }

    def payments(self, actor: Principal, invoice_id: UUID, after: UUID | None) -> dict[str, object]:
        """Return up to 50 payments, net reversible amounts and current UI permissions."""
        with self.runtime.session(actor.clinic_id) as conn:
            rows = conn.execute(
                _PAYMENTS, (after, after, actor.clinic_id, invoice_id, _PAGE_SIZE + 1)
            ).fetchall()
            if not rows:
                raise _missing()
            invoice = rows[0]
            policy, context = _authorize(
                conn, actor, invoice["patient_id"], Permission.BILLING_READ
            )
            items = [
                {
                    "payment_id": str(row["id"]),
                    "amount": format(row["amount"], ".2f"),
                    "remaining": format(row["remaining"], ".2f"),
                    "method": row["method"],
                    "received_at": row["received_at"].isoformat(),
                }
                for row in rows[:_PAGE_SIZE]
                if row["id"] is not None
            ]
            return {
                "invoice_id": str(invoice_id),
                "version": invoice["version"],
                "currency": invoice["currency"],
                "can_record": _permits(policy, actor, Permission.PAYMENT_RECORD, context),
                "can_reverse": _permits(policy, actor, Permission.PAYMENT_REVERSE, context),
                "can_issue": _permits(policy, actor, Permission.BILLING_WRITE, context),
                "items": items,
                "next_after": items[-1]["payment_id"] if len(rows) > _PAGE_SIZE else None,
            }
