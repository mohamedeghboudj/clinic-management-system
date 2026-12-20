"""Desktop billing presentation state without financial calculation logic."""

from __future__ import annotations

from dataclasses import dataclass

from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.desktop.clients.billing import RecoveryResult, RecoveryState
from clinic_management.domain.billing.balance import BalanceSummary
from clinic_management.domain.shared.money import Money


@dataclass(frozen=True, slots=True)
class InvoicePresentation:
    """Display-safe invoice and balance values for the desktop view."""

    invoice_id: str
    number: str | None
    status: str
    total: str
    paid: str
    outstanding: str
    settlement: str
    version: int
    patient_id: str
    due_on: str | None


class BillingPresenter:
    """Format authorized billing projections for views."""

    def present(
        self,
        summary: InvoiceSummary,
        balance: BalanceSummary,
        *,
        locale: str = "en_US",
    ) -> InvoicePresentation:
        """Create a display projection from authorized DTOs.

        Args:
            summary: Authorized invoice summary.
            balance: Authorized current balance.
            locale: Display locale; calculations remain in Money/Decimal.

        Returns:
            A view-ready invoice presentation.
        """
        return InvoicePresentation(
            invoice_id=str(summary.invoice_id),
            number=summary.number,
            status=summary.status.value,
            total=format_money(summary.total, locale),
            paid=format_money(balance.net_paid, locale),
            outstanding=format_money(balance.outstanding, locale),
            settlement=balance.settlement.value,
            version=summary.version,
            patient_id=str(summary.patient_id),
            due_on=summary.due_on.isoformat() if summary.due_on else None,
        )

    def recovery_message(self, result: RecoveryResult) -> str:
        """Return a safe user-facing recovery state message.

        Args:
            result: Reconciliation result from the billing client.

        Returns:
            A localized-key-compatible message identifier.
        """
        messages = {
            RecoveryState.COMPLETED: "payment.recovery.completed",
            RecoveryState.PENDING: "payment.recovery.pending",
            RecoveryState.UNKNOWN: "payment.recovery.unknown",
            RecoveryState.FAILED: "payment.recovery.failed",
        }
        return messages[result.state]


def format_money(value: Money, locale: str) -> str:
    """Format Money for display without parsing presentation text for writes.

    Args:
        value: Exact-decimal Money value.
        locale: Locale identifier from validated desktop settings.

    Returns:
        A locale-oriented display string with the currency code.
    """
    amount = f"{value.amount:,.2f}"
    if locale.lower() in {"fr_dz", "fr-dz"}:
        amount = amount.replace(",", " ").replace(".", ",")
    return f"{amount} {value.currency}"
