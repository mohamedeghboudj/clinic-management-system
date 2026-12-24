"""Billing facade over the shared VisitClient transport and retry policy."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.domain.billing.balance import BalanceSummary
from clinic_management.domain.billing.enums import InvoiceStatus, SettlementStatus
from clinic_management.domain.shared.errors import (
    DependencyUnavailableError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money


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

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Send a keyed billing command through the shared VisitClient transport."""
        ...


class BillingClient:
    """Coordinate billing command recovery using the original command key."""

    def __init__(self, transport: BillingTransport) -> None:
        """Bind the client to an authenticated HTTPS transport.

        Args:
            transport: M1 ``VisitClient`` or a compatible billing facade.
        """
        self._transport = transport

    async def draft(
        self,
        *,
        patient_id: UUID,
        consultation_id: UUID,
        service_ids: tuple[UUID, ...],
        key: UUID,
    ) -> dict[str, object]:
        """Create an invoice draft through the shared keyed transport."""
        return await self._transport.request(
            "POST",
            "/invoices",
            body={
                "patient_id": str(patient_id),
                "consultation_id": str(consultation_id),
                "service_ids": [str(service_id) for service_id in service_ids],
            },
            key=key,
        )

    async def issue(
        self,
        *,
        invoice_id: UUID,
        due_on: date,
        key: UUID,
        version: int,
    ) -> dict[str, object]:
        """Issue an invoice through the shared keyed transport."""
        return await self._transport.request(
            "POST",
            "/invoices/" + str(invoice_id) + "/issue",
            body={"due_on": due_on.isoformat()},
            key=key,
            version=version,
        )

    async def pay(
        self,
        *,
        invoice_id: UUID,
        amount: dict[str, object],
        method: str,
        key: UUID,
        version: int,
    ) -> dict[str, object]:
        """Post one payment through VisitClient's keyed retry and recovery path."""
        return await self._transport.request(
            "POST",
            "/invoices/" + str(invoice_id) + "/payments",
            body={"amount": amount, "method": method},
            key=key,
            version=version,
        )

    async def reverse(
        self,
        *,
        payment_id: UUID,
        amount: dict[str, object],
        reason: str,
        key: UUID,
        version: int,
    ) -> dict[str, object]:
        """Reverse a payment through the shared keyed transport."""
        return await self._transport.request(
            "POST",
            "/payments/" + str(payment_id) + "/reversals",
            body={"amount": amount, "reason": reason},
            key=key,
            version=version,
        )

    async def summary(self, invoice_id: UUID) -> InvoiceSummary:
        """Load the current invoice summary through VisitClient's JSON transport."""
        value = await self._transport.request("GET", "/invoices/" + str(invoice_id))
        return _summary_from_wire(value)

    async def balance(self, invoice_id: UUID) -> BalanceSummary:
        """Load the current invoice balance through VisitClient's JSON transport."""
        value = await self._transport.request("GET", "/invoices/" + str(invoice_id) + "/balance")
        return _balance_from_wire(value)

    async def recover_payment(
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
        receipt = await self.command_status(key, attempts=attempts)
        if receipt is not None:
            return RecoveryResult(
                state=RecoveryState.COMPLETED,
                receipt=receipt,
                summary=await self.summary(invoice_id),
                balance=await self.balance(invoice_id),
            )
        return RecoveryResult(state=RecoveryState.UNKNOWN, receipt=None, summary=None, balance=None)

    async def command_status(self, key: UUID, *, attempts: int = 3) -> CommandReceipt | None:
        """Look up the original receipt within the existing bounded recovery budget."""
        if type(attempts) is not int or not 1 <= attempts <= 3:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE",
                message_key="command.recovery.budget.invalid",
            )
        for _ in range(attempts):
            try:
                receipt = await self._transport.request("GET", "/commands/" + str(key))
            except NotFoundError:
                continue
            if receipt:
                return decode_receipt(receipt)
        return None


def decode_receipt(value: Mapping[str, object]) -> CommandReceipt:
    """Decode a command receipt returned by the shared status route."""
    try:
        return CommandReceipt(
            key=UUID(_required_text(value, "key")),
            operation=_required_text(value, "operation"),
            resource_id=UUID(_required_text(value, "resource_id")),
            resource_version=_required_int(value, "resource_version"),
            committed_at=datetime.fromisoformat(_required_text(value, "committed_at")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid") from exc


def _summary_from_wire(value: Mapping[str, object]) -> InvoiceSummary:
    """Decode a JSON invoice summary using exact Money values."""
    try:
        return InvoiceSummary(
            invoice_id=UUID(_required_text(value, "invoice_id")),
            patient_id=UUID(_required_text(value, "patient_id")),
            number=_optional_text(value, "number"),
            status=InvoiceStatus(_required_text(value, "status")),
            total=_money_from_wire(value["total"]),
            outstanding=_money_from_wire(value["outstanding"]),
            due_on=_optional_date(value, "due_on"),
            version=_required_int(value, "version"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid") from exc


def _balance_from_wire(value: Mapping[str, object]) -> BalanceSummary:
    """Decode a JSON balance projection returned by the shared API."""
    try:
        return BalanceSummary(
            invoice_id=UUID(_required_text(value, "invoice_id")),
            total=_money_from_wire(value["total"]),
            net_paid=_money_from_wire(value["net_paid"]),
            outstanding=_money_from_wire(value["outstanding"]),
            settlement=SettlementStatus(_required_text(value, "settlement")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid") from exc


def _money_from_wire(value: object) -> Money:
    """Decode a JSON Money object without accepting binary floats."""
    if not isinstance(value, Mapping) or set(value) != {"amount", "currency"}:
        raise ValidationError(code="INVALID_VALUE", message_key="money.invalid")
    amount = value["amount"]
    currency = value["currency"]
    if not isinstance(amount, str) or not isinstance(currency, str):
        raise ValidationError(code="INVALID_VALUE", message_key="money.invalid")
    try:
        return Money(amount=Decimal(amount), currency=currency)
    except (ArithmeticError, ValueError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="money.invalid") from exc


def _required_text(value: Mapping[str, object], key: str) -> str:
    """Read a required string field from a decoded wire object."""
    result = value[key]
    if not isinstance(result, str) or not result:
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
    return result


def _required_int(value: Mapping[str, object], key: str) -> int:
    """Read a required nonnegative integer field from a decoded wire object."""
    result = value[key]
    if type(result) is not int or result < 0:
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
    return result


def _optional_text(value: Mapping[str, object], key: str) -> str | None:
    """Read an optional string field from a decoded wire object."""
    result = value[key]
    if result is not None and not isinstance(result, str):
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
    return result


def _optional_date(value: Mapping[str, object], key: str) -> date | None:
    """Read an optional ISO date field from a decoded wire object."""
    result = value[key]
    if result is None:
        return None
    if not isinstance(result, str):
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
    return date.fromisoformat(result)
