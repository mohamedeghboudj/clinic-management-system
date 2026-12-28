"""Synthetic wire responses for #74 reference reads in cashier workflow tests."""

from collections import deque
from decimal import Decimal
from uuid import UUID

from clinic_management.api.billing import ApiResponse
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import PermissionDeniedError
from tests.support.billing_fixtures import CLINIC_ID, CONSULTATION_ID, PATIENT_ID
from tests.support.billing_workflow import WorkflowState
from tests.unit.application.test_billing_workflow import policy

APPOINTMENT = UUID(int=53)


def workstation_policy(cashier: tuple[Permission, ...]) -> AccessPolicy:
    """Add the manager and owner grants from the synthetic clinic contract."""
    grants = policy(*cashier).grants
    finance = {
        Role.MANAGER: (Permission.BILLING_READ, Permission.PAYMENT_REVERSE),
        Role.OWNER: (Permission.BILLING_READ,),
    }
    return AccessPolicy(
        grants=grants
        + tuple(
            RoleGrant(role=role, permission=grant, scope=AccessScope.CLINIC, fields=frozenset())
            for role, permissions in finance.items()
            for grant in permissions
        )
    )


def _permits(policy: AccessPolicy, actor: Principal, permission: Permission, patient: UUID) -> bool:
    """Use the workflow's real access policy for the fixture lookup."""
    try:
        policy.require(
            actor,
            permission,
            ResourceContext(
                clinic_id=CLINIC_ID,
                patient_id=patient,
                assigned_staff_ids=frozenset(),
                available_fields=frozenset(),
            ),
        )
    except PermissionDeniedError:
        return False
    return True


class ReferenceResponses:
    """Project the shared in-memory workflow state onto #74's read-only wire contract."""

    def __init__(self, state: WorkflowState, access: AccessPolicy) -> None:
        """Keep synthetic routing controls and an independent reference-read trace."""
        self.state = state
        self.access = access
        self.finalized = {CONSULTATION_ID}
        self.page_overrides: deque[dict[str, object] | int] = deque()
        self.calls: list[tuple[UUID | None, str, dict[str, str]]] = []

    def request(self, actor: Principal | None, path: str, query: dict[str, str]) -> ApiResponse:
        """Serve only the two reviewed cashier reference reads."""
        self.calls.append((actor.account_id if actor else None, path, dict(query)))
        if actor is None:
            return ApiResponse(401, {}, {})
        reference = UUID(path.split("/")[-2])
        if path.endswith("/billing-context"):
            return self._billable(actor, reference)
        return self._payments(actor, reference, UUID(query["after"]) if "after" in query else None)

    def _billable(self, actor: Principal, reference: UUID) -> ApiResponse:
        """Expose only IDs for the allowed finalized fixture consultation."""
        if reference not in self.finalized or not _permits(
            self.access, actor, Permission.BILLING_WRITE, PATIENT_ID
        ):
            return ApiResponse(404, {}, {})
        return ApiResponse(
            200,
            {
                "patient_id": str(PATIENT_ID),
                "appointment_id": str(APPOINTMENT),
                "consultation_id": str(reference),
            },
            {},
        )

    def _payments(self, actor: Principal, invoice_id: UUID, after: UUID | None) -> ApiResponse:
        """Provide cursor pages with independent amount and remaining fields."""
        invoice = self.state.invoices.get(invoice_id)
        if invoice is None or not _permits(
            self.access, actor, Permission.BILLING_READ, invoice.patient_id
        ):
            return ApiResponse(404, {}, {})
        ids = sorted(
            item.id for item in self.state.payments.values() if item.invoice_id == invoice_id
        )
        ids = [item for item in ids if after is None or item > after]
        payload: dict[str, object] = {
            "invoice_id": str(invoice_id),
            "version": invoice.version,
            "currency": "DZD",
            "can_issue": _permits(self.access, actor, Permission.BILLING_WRITE, invoice.patient_id),
            "can_record": _permits(
                self.access, actor, Permission.PAYMENT_RECORD, invoice.patient_id
            ),
            "can_reverse": _permits(
                self.access, actor, Permission.PAYMENT_REVERSE, invoice.patient_id
            ),
            "items": [self._row(payment_id) for payment_id in ids[:50]],
            "next_after": str(ids[49]) if len(ids) > 50 else None,
        }
        override = self.page_overrides.popleft() if self.page_overrides else {}
        return (
            ApiResponse(override, {}, {})
            if isinstance(override, int)
            else ApiResponse(200, payload | override, {})
        )

    def _row(self, payment_id: UUID) -> dict[str, str]:
        """Format the test ledger without exposing command keys or reversal reasons."""
        payment = self.state.payments[payment_id]
        reversed_amount = sum(
            (
                entry.amount.amount
                for entry in self.state.reversals.values()
                if entry.payment_id == payment_id
            ),
            Decimal(0),
        )
        return {
            "payment_id": str(payment_id),
            "amount": f"{payment.amount.amount:.2f}",
            "remaining": f"{payment.amount.amount - reversed_amount:.2f}",
            "method": payment.method.value,
            "received_at": payment.received_at.isoformat(),
        }
