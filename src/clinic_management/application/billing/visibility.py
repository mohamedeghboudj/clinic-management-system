"""Authorize billing receipts and change notifications against the current invoice."""

from dataclasses import dataclass
from uuid import UUID

from clinic_management.application.ports.visit_transaction import TransactionFactory
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ClinicError

_INVOICES = {"BillingWorkflow.draft", "BillingWorkflow.issue", "INVOICE_DRAFTED", "INVOICE_ISSUED"}
_PAYMENTS = {"BillingWorkflow.pay", "PAYMENT_RECORDED"}
_REVERSALS = {"BillingWorkflow.reverse", "PAYMENT_REVERSED"}
BILLING_OPERATIONS = frozenset(_INVOICES | _PAYMENTS | _REVERSALS)


def _invoice_id(payments: object, clinic: UUID, kind: str, entity: UUID) -> UUID | None:
    """Follow only a clinic-scoped payment or reversal to its parent invoice."""
    if kind in _INVOICES:
        return entity
    if kind in _REVERSALS:
        lookup = getattr(payments, "get_reversal", None)
        reversal = lookup(clinic, entity) if callable(lookup) else None
        if reversal is None:
            return None
        entity = reversal.payment_id
    get_payment = getattr(payments, "get", None)
    payment = get_payment(clinic, entity) if callable(get_payment) else None
    candidate = getattr(payment, "invoice_id", None)
    return candidate if isinstance(candidate, UUID) else None


@dataclass(frozen=True)
class BillingVisibility:
    """Keep financial visibility independent of access to clinical notes."""

    transactions: TransactionFactory
    policy: AccessPolicy

    def is_visible(self, principal: Principal, kind: str, entity: UUID) -> bool:
        """Deny unknown operations, missing records and unauthorized invoice reads."""
        if kind not in BILLING_OPERATIONS:
            return False
        clinic = principal.clinic_id
        try:
            with self.transactions(clinic_id=clinic) as tx:
                invoice_id = _invoice_id(tx.payments, clinic, kind, entity)
                if invoice_id is None:
                    return False
                invoice = tx.invoices.get(clinic, invoice_id)
                if invoice is None:
                    return False
                self.policy.require(
                    principal,
                    Permission.BILLING_READ,
                    ResourceContext(
                        clinic_id=clinic,
                        patient_id=invoice.patient_id,
                        assigned_staff_ids=frozenset(),
                        available_fields=frozenset(),
                    ),
                )
        except ClinicError:
            return False
        return True
