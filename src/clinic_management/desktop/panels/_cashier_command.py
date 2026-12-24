"""Immutable cashier command capture and safe worker results."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from functools import partial
from uuid import UUID, uuid4

from clinic_management.application.contracts.visit import ChangeHint, CommandReceipt
from clinic_management.desktop.clients.billing import BillingClient, RecoveryState, decode_receipt
from clinic_management.desktop.presenters.billing import InvoicePresentation
from clinic_management.desktop.views.billing import BillingView
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)


class Failure(StrEnum):
    """Worker results that can safely be interpreted on Tk."""

    EXPIRED = "expired"
    DENIED = "denied"
    DENIED_UNRESOLVED = "denied_unresolved"
    CONFLICT = "conflict"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


async def resolve[T](work: Callable[[], Awaitable[T]]) -> T | Failure:
    """Return a typed result or a safe failure without transferring exceptions."""
    try:
        return await work()
    except AuthenticationError:
        return Failure.EXPIRED
    except (PermissionDeniedError, NotFoundError) as error:
        return (
            Failure.DENIED_UNRESOLVED
            if error.message_key == "command.outcome.denied"
            else Failure.DENIED
        )
    except ConflictError:
        return Failure.CONFLICT
    except DependencyUnavailableError:
        return Failure.UNAVAILABLE
    except ValidationError as error:
        return (
            Failure.UNAVAILABLE if error.message_key == "api.response.invalid" else Failure.INVALID
        )


@dataclass(frozen=True, slots=True)
class CashierCommand:
    """Bind the original operation, version, key and captured request to one intent."""

    operation: str
    key: UUID
    invoice_id: UUID | None
    version: int | None
    send: Callable[[], Awaitable[dict[str, object]]]
    amount: str | None = None

    @classmethod
    def draft(
        cls, client: BillingClient, patient: UUID, consultation: UUID, services: tuple[UUID, ...]
    ) -> CashierCommand:
        """Capture server-validated visit and service references for a new draft."""
        key = uuid4()
        return cls(
            "draft",
            key,
            None,
            None,
            partial(
                client.draft,
                patient_id=patient,
                consultation_id=consultation,
                service_ids=services,
                key=key,
            ),
        )

    @classmethod
    def issue(
        cls, client: BillingClient, invoice: InvoicePresentation, due: date
    ) -> CashierCommand:
        """Capture a draft's observed version and the selected issue date."""
        key, invoice_id = uuid4(), UUID(invoice.invoice_id)
        send = partial(
            client.issue, invoice_id=invoice_id, due_on=due, key=key, version=invoice.version
        )
        return cls("issue", key, invoice_id, invoice.version, send)

    @classmethod
    def pay(
        cls, client: BillingClient, invoice: InvoicePresentation, amount: str, method: str
    ) -> CashierCommand:
        """Capture the exact payment payload used by VisitClient's keyed retry."""
        key, invoice_id = uuid4(), UUID(invoice.invoice_id)
        send = partial(
            client.pay,
            invoice_id=invoice_id,
            amount={"amount": amount, "currency": "DZD"},
            method=method,
            key=key,
            version=invoice.version,
        )
        return cls("pay", key, invoice_id, invoice.version, send, amount=amount)

    @classmethod
    def reverse(
        cls,
        client: BillingClient,
        invoice: InvoicePresentation,
        payment: UUID,
        amount: str,
        reason: str,
    ) -> CashierCommand:
        """Capture an explicit reversal using the parent invoice's version."""
        key = uuid4()
        send = partial(
            client.reverse,
            payment_id=payment,
            amount={"amount": amount, "currency": "DZD"},
            reason=reason,
            key=key,
            version=invoice.version,
        )
        return cls("reverse", key, UUID(invoice.invoice_id), invoice.version, send)

    async def receipt(self) -> CommandReceipt:
        """Decode the original acknowledgement or VisitClient's same-key replay."""
        return decode_receipt(await self.send())

    def matches(self, receipt: CommandReceipt) -> bool:
        """Check key, operation and target version from the server receipt."""
        return (
            receipt.key == self.key
            and receipt.operation == f"BillingWorkflow.{self.operation}"
            and (self.version is None or receipt.resource_version == self.version + 1)
            and (self.operation != "issue" or receipt.resource_id == self.invoice_id)
            and receipt.resource_id.int != 0
        )


async def recover_payment(
    client: BillingClient, view: BillingView, command: CashierCommand, invoice_id: UUID, locale: str
) -> tuple[CommandReceipt, InvoicePresentation] | None:
    """Reuse bounded payment recovery and format only its authorized result."""
    result = await client.recover_payment(key=command.key, invoice_id=invoice_id)
    if result.state is not RecoveryState.COMPLETED:
        return None
    receipt, summary, balance = result.receipt, result.summary, result.balance
    if receipt is None or summary is None or balance is None or not command.matches(receipt):
        return None
    return receipt, view.present(invoice_id, summary, balance, locale=locale)


def parse_amount(value: str) -> Decimal:
    """Read plain fixed-point DZD text without rounding or accepting exponents."""
    value = value.strip()
    if not re.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?", value):
        raise ValueError("Enter a DZD amount with up to two decimal places.")
    return Decimal(value.replace(",", "."))


def amount_text(value: Decimal) -> str:
    """Return a positive two-place value without performing financial calculations."""
    if not value.is_finite() or value <= 0 or value.as_tuple().exponent not in {0, -1, -2}:
        raise ValueError("Enter a positive DZD amount with up to two decimal places.")
    return f"{value:.2f}"


def valid_draft_references(visit: tuple[UUID, UUID], services: tuple[UUID, ...]) -> bool:
    """Check identifier shape and uniqueness before sending the selected references."""
    return (
        bool(services)
        and all(isinstance(item, UUID) and item.int != 0 for item in (*visit, *services))
        and len(set(services)) == len(services)
    )


def relevant_hint(hint: ChangeHint, invoice_id: UUID | None) -> bool:
    """Use only hint metadata, since payment hints omit their parent invoice ID."""
    if invoice_id is None:
        return False
    return hint.event_type in {"PAYMENT_RECORDED", "PAYMENT_REVERSED"} or (
        hint.event_type in {"INVOICE_DRAFTED", "INVOICE_ISSUED"} and hint.entity_id == invoice_id
    )
