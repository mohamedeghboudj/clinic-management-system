"""Typed helpers for transactional billing workflows."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Protocol, runtime_checkable
from uuid import UUID

from clinic_management.application.contracts.visit import (
    CommandContext,
    CommandReceipt,
    ServiceSnapshot,
)
from clinic_management.application.ports.billing import InvoiceRepository, PaymentRepository
from clinic_management.domain.access.audit import AuditEntry
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.billing.invoice_line import InvoiceLine
from clinic_management.domain.billing.payment import Payment
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.domain.shared.errors import (
    DependencyUnavailableError,
    InvalidTransitionError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.events import DomainEvent
from clinic_management.domain.shared.money import Money


class IdentifierGenerator(Protocol):
    """Generate UUID identifiers for command-created records."""

    def new_id(self) -> UUID:
        """Return a new UUID."""
        ...


class AuditStage(Protocol):
    """Callable shape for UnitOfWork audit staging."""

    def __call__(self, entry: AuditEntry) -> None:
        """Stage one audit record."""
        ...


class EventStage(Protocol):
    """Callable shape for UnitOfWork event staging."""

    def __call__(self, event: DomainEvent) -> None:
        """Stage one domain event."""
        ...


@runtime_checkable
class TransactionEffects(Protocol):
    """Structural staging surface exposed by UnitOfWork."""

    def stage_audit(self, entry: AuditEntry) -> None:
        """Stage one audit record."""
        ...

    def stage_event(self, event: DomainEvent) -> None:
        """Stage one domain event."""
        ...


@runtime_checkable
class PaymentLookup(Protocol):
    """Structural extension needed by reversal without changing the shared port."""

    def get(self, clinic_id: UUID, payment_id: UUID) -> Payment | None:
        """Load a payment without a lock."""
        ...

    def get_for_update(self, clinic_id: UUID, payment_id: UUID) -> Payment | None:
        """Load and lock a payment after its parent invoice is locked."""
        ...


def stage_effects(
    transaction: TransactionEffects,
    identifiers: IdentifierGenerator,
    ctx: CommandContext,
    receipt: CommandReceipt,
    event_type: str,
    entity_id: UUID,
    entity_version: int,
) -> None:
    """Stage receipt-adjacent audit and outbox metadata atomically.

    Args:
        transaction: Active transaction exposing audit and event staging.
        identifiers: UUID source for audit and event records.
        ctx: Verified command context.
        receipt: Committed command metadata.
        event_type: Allowlisted metadata-only event type.
        entity_id: Affected billing resource identifier.
        entity_version: Resulting aggregate version.
    """
    transaction.stage_audit(
        AuditEntry(
            id=identifiers.new_id(),
            clinic_id=ctx.principal.clinic_id,
            actor_id=ctx.principal.account_id,
            action=receipt.operation,
            resource_type="billing",
            resource_id=entity_id,
            outcome="SUCCESS",
            occurred_at=receipt.committed_at,
            correlation_id=ctx.correlation_id,
            reason_code=None,
        )
    )
    transaction.stage_event(
        DomainEvent(
            event_id=identifiers.new_id(),
            event_type=event_type,
            clinic_id=ctx.principal.clinic_id,
            entity_id=entity_id,
            entity_version=entity_version,
            actor_id=ctx.principal.account_id,
            occurred_at=receipt.committed_at,
            correlation_id=ctx.correlation_id,
        )
    )


def line_from_snapshot(
    snapshot: ServiceSnapshot,
    consultation_id: UUID,
    identifiers: IdentifierGenerator,
) -> InvoiceLine:
    """Create a zero-discount, zero-tax line from a trusted service snapshot.

    Args:
        snapshot: Authorized service description and price at selection time.
        consultation_id: Finalized consultation that supplied the service.
        identifiers: UUID source for the immutable line.

    Returns:
        An immutable invoice line preserving the snapshot values.
    """
    return InvoiceLine(
        line_id=identifiers.new_id(),
        description=snapshot.description,
        quantity=Decimal("1"),
        unit_price=snapshot.unit_price,
        discount_amount=Money(amount=Decimal("0"), currency=snapshot.unit_price.currency),
        tax_rate=Decimal("0"),
        source_service_id=snapshot.service_id,
        source_consultation_id=consultation_id,
    )


def ledger(
    payments: PaymentRepository,
    invoice: Invoice,
) -> tuple[tuple[Payment, ...], tuple[PaymentReversal, ...]]:
    """Load all payment and reversal records for one invoice.

    Args:
        payments: Transaction-scoped payment repository.
        invoice: Invoice whose ledger is being reconstructed.

    Returns:
        Posted payments and all reversals linked to those payments.
    """
    posted = payments.list_for_invoice(invoice.clinic_id, invoice.id)
    reversals = tuple(
        reversal
        for payment in posted
        for reversal in payments.list_reversals(invoice.clinic_id, payment.id)
    )
    return posted, reversals


def payment_by_id(
    payments: PaymentRepository,
    clinic_id: UUID,
    payment_id: UUID,
) -> Payment:
    """Find a payment through the adapter's structural lookup capability.

    Args:
        payments: Transaction-scoped payment repository.
        clinic_id: Trusted clinic identifier.
        payment_id: Payment identifier.

    Returns:
        The payment needed to discover its parent invoice.

    Raises:
        NotFoundError: If the payment is not visible in the clinic.
        DependencyUnavailableError: If the adapter lacks the lookup extension.
    """
    lookup = payment_lookup(payments)
    payment = lookup.get(clinic_id, payment_id)
    if payment is None:
        raise NotFoundError(code="NOT_FOUND", message_key="payment.not_found")
    return payment


def locked_payment(
    payments: PaymentRepository,
    clinic_id: UUID,
    payment_id: UUID,
) -> Payment:
    """Acquire the payment lock after the parent invoice lock.

    Args:
        payments: Transaction-scoped payment repository.
        clinic_id: Trusted clinic identifier.
        payment_id: Payment identifier.

    Returns:
        The locked payment.

    Raises:
        NotFoundError: If the payment is not visible in the clinic.
        DependencyUnavailableError: If the adapter lacks payment locking.
    """
    lookup = payment_lookup(payments)
    payment = lookup.get_for_update(clinic_id, payment_id)
    if payment is not None:
        return payment
    if lookup.get(clinic_id, payment_id) is not None:
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE",
            message_key="payment.locking.unavailable",
        )
    raise NotFoundError(code="NOT_FOUND", message_key="payment.not_found")


def payment_lookup(payments: PaymentRepository) -> PaymentLookup:
    """Require the reviewed adapter extension for payment reversals.

    Args:
        payments: Transaction-scoped payment repository.

    Returns:
        The adapter's structural lookup and locking surface.

    Raises:
        DependencyUnavailableError: If the extension is unavailable.
    """
    if not isinstance(payments, PaymentLookup):
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE",
            message_key="payment.locking.unavailable",
        )
    return payments


def advance_invoice_version(
    invoices: InvoiceRepository,
    invoice: Invoice,
    expected_version: int,
) -> None:
    """Advance the locked invoice version without changing domain state."""
    invoices.save(invoice, expected_version=expected_version)


def check_version(invoice: Invoice, expected_version: int) -> None:
    """Validate the expected aggregate version against the loaded invoice."""
    if type(expected_version) is not int or expected_version < 0:
        raise ValidationError(code="INVALID_VALUE", message_key="entity.version.invalid")
    if invoice.version != expected_version:
        raise InvalidTransitionError(code="STALE_VERSION", message_key="entity.version.stale")


def require_uuid_tuple(values: tuple[UUID, ...], message_key: str) -> None:
    """Validate a non-empty tuple of UUID service identifiers."""
    if not isinstance(values, tuple) or not values or any(
        not isinstance(value, UUID) for value in values
    ):
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)


def money_payload(value: Money) -> dict[str, str]:
    """Return canonical fixed-decimal money fields for request hashing."""
    if not isinstance(value, Money):
        raise ValidationError(code="INVALID_VALUE", message_key="money.invalid")
    return {"amount": format(value.amount, "f"), "currency": value.currency}


def digest(operation: str, payload: dict[str, object]) -> bytes:
    """Hash a deterministic operation and validated semantic payload."""
    body = json.dumps(
        {"operation": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(body).digest()
