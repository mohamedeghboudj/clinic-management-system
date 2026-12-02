"""HTTP billing client protocol and lost-response recovery."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.domain.billing.balance import BalanceSummary
from clinic_management.domain.shared.errors import DependencyUnavailableError


class RecoveryState(StrEnum):
    """User-visible state for a command whose response may be unknown."""

    COMPLETED = "COMPLETED"
    PENDING = "PENDING"
    UNKNOWN = "UNKNOWN"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    """Describe a reconciled command without creating a replacement key."""

    state: RecoveryState
    receipt: CommandReceipt | None
    summary: InvoiceSummary | None
    balance: BalanceSummary | None


class BillingTransport(Protocol):
    """Minimal HTTPS transport needed by the desktop billing flow."""

    def command_status(self, key: UUID) -> CommandReceipt | None:
        """Query the authorized command status endpoint."""
        ...

    def invoice_summary(self, invoice_id: UUID) -> InvoiceSummary:
        """Reload an authorized invoice summary."""
        ...

    def invoice_balance(self, invoice_id: UUID) -> BalanceSummary:
        """Reload an authorized invoice balance."""
        ...


class BillingClient:
    """Coordinate billing command recovery using the original command key."""

    def __init__(self, transport: BillingTransport) -> None:
        """Bind the client to an authenticated HTTPS transport.

        Args:
            transport: Transport that injects bearer and clinic headers.
        """
        self._transport = transport

    def recover_payment(
        self,
        *,
        key: UUID,
        invoice_id: UUID,
        attempts: int = 3,
    ) -> RecoveryResult:
        """Reconcile an ambiguous payment outcome without posting a new command.

        Args:
            key: Original idempotency key retained from the timed-out command.
            invoice_id: Invoice to refresh after a committed receipt is found.
            attempts: Bounded status attempts before returning UNKNOWN.

        Returns:
            A completed, pending, failed or unknown recovery result.

        Raises:
            DependencyUnavailableError: If the retry budget is invalid.
        """
        if type(attempts) is not int or not 1 <= attempts <= 3:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE",
                message_key="command.recovery.budget.invalid",
            )
        for _ in range(attempts):
            receipt = self._transport.command_status(key)
            if receipt is not None:
                return RecoveryResult(
                    state=RecoveryState.COMPLETED,
                    receipt=receipt,
                    summary=self._transport.invoice_summary(invoice_id),
                    balance=self._transport.invoice_balance(invoice_id),
                )
        return RecoveryResult(
            state=RecoveryState.UNKNOWN,
            receipt=None,
            summary=None,
            balance=None,
        )
