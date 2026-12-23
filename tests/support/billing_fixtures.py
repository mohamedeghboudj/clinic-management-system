"""Synthetic billing fixtures shared by focused M5 tests."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from clinic_management.application.contracts.visit import ServiceSnapshot
from clinic_management.domain.billing.balance import BalanceSummary, calculate_balance
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.billing.invoice_line import InvoiceLine
from clinic_management.domain.billing.payment import Payment
from clinic_management.domain.shared.money import Money

FIXED_TIME = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
CLINIC_ID = UUID(int=10)
PATIENT_ID = UUID(int=20)
CONSULTATION_ID = UUID(int=30)
SERVICE_IDS = (UUID(int=40), UUID(int=41))
CASHIER_ID = UUID(int=50)
PAYMENT_ID = UUID(int=60)
PAYMENT_KEY = UUID(int=70)


@dataclass(frozen=True, slots=True)
class BillingSnapshotFixture:
    """Hold a synthetic finalized-visit billing snapshot."""

    clinic_id: UUID
    patient_id: UUID
    consultation_id: UUID
    service_snapshots: tuple[ServiceSnapshot, ...]


def money(value: str, currency: str = "DZD") -> Money:
    """Create an exact-decimal synthetic money value.

    Args:
        value: Decimal text for the fixture amount.
        currency: Supported fixture currency.

    Returns:
        A validated Money value.
    """
    return Money(amount=Decimal(value), currency=currency)


def service_snapshot(
    service_id: UUID,
    description: str,
    price: str,
) -> ServiceSnapshot:
    """Create one synthetic billable service snapshot.

    Args:
        service_id: Synthetic catalogue service identifier.
        description: Immutable synthetic service description.
        price: Exact-decimal catalogue price at selection time.

    Returns:
        A shared visit-contract service snapshot.
    """
    return ServiceSnapshot(
        service_id=service_id,
        description=description,
        unit_price=money(price),
    )


def billing_snapshot() -> BillingSnapshotFixture:
    """Return an ordered two-service snapshot totalling 1,000 DZD.

    Returns:
        Synthetic billing facts for one finalized consultation.
    """
    return BillingSnapshotFixture(
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_snapshots=(
            service_snapshot(SERVICE_IDS[0], "Consultation", "700.00"),
            service_snapshot(SERVICE_IDS[1], "Diagnostic service", "300.00"),
        ),
    )


def draft_from_snapshot(snapshot: BillingSnapshotFixture) -> Invoice:
    """Build a draft invoice from ordered immutable service snapshots.

    Args:
        snapshot: Synthetic finalized-visit billing projection.

    Returns:
        A draft invoice whose lines retain the selected prices and order.
    """
    invoice = Invoice(
        id=UUID(int=80),
        clinic_id=snapshot.clinic_id,
        patient_id=snapshot.patient_id,
        currency="DZD",
    )
    for position, service in enumerate(snapshot.service_snapshots):
        invoice.add_line(
            InvoiceLine(
                line_id=UUID(int=81 + position),
                description=service.description,
                quantity=Decimal("1"),
                unit_price=service.unit_price,
                discount_amount=money("0.00"),
                tax_rate=Decimal("0"),
                source_service_id=service.service_id,
                source_consultation_id=snapshot.consultation_id,
            )
        )
    return invoice


def issued_invoice(snapshot: BillingSnapshotFixture | None = None) -> Invoice:
    """Return a synthetic issued 1,000 DZD invoice.

    Args:
        snapshot: Optional billing snapshot; defaults to the standard fixture.

    Returns:
        An issued invoice suitable for payment tests.
    """
    invoice = draft_from_snapshot(snapshot or billing_snapshot())
    invoice.issue("SYN-2026-0001", at=FIXED_TIME, due_on=FIXED_TIME.date())
    return invoice


def payment(invoice: Invoice | None = None) -> Payment:
    """Return a synthetic 400 DZD cash payment for the standard invoice.

    Args:
        invoice: Optional invoice whose IDs and clinic are used.

    Returns:
        An immutable synthetic payment.
    """
    target = invoice or issued_invoice()
    return Payment(
        id=PAYMENT_ID,
        clinic_id=target.clinic_id,
        invoice_id=target.id,
        amount=money("400.00"),
        method=PaymentMethod.CASH,
        received_at=FIXED_TIME,
        received_by=CASHIER_ID,
        idempotency_key=PAYMENT_KEY,
    )


def partial_balance(invoice: Invoice | None = None) -> BalanceSummary:
    """Calculate the standard 1,000/400/600 DZD fixture balance.

    Args:
        invoice: Optional invoice whose ledger is calculated.

    Returns:
        A partial BalanceSummary with 600 DZD outstanding.
    """
    target = invoice or issued_invoice()
    return calculate_balance(target, (payment(target),), ())


def line_sources(invoice: Invoice) -> tuple[tuple[UUID | None, str], ...]:
    """Return source IDs and descriptions in persisted invoice order.

    Args:
        invoice: Invoice whose immutable lines are inspected.

    Returns:
        Ordered source/service description pairs.
    """
    return tuple((line.source_service_id, line.description) for line in invoice.lines())


def snapshot_prices(snapshot: BillingSnapshotFixture) -> tuple[Money, ...]:
    """Return the selected prices without exposing mutable catalogue objects.

    Args:
        snapshot: Synthetic billing snapshot.

    Returns:
        Ordered immutable prices.
    """
    return tuple(service.unit_price for service in snapshot.service_snapshots)


def total_of_prices(prices: Sequence[Money]) -> Money:
    """Sum ordered fixture prices using exact Money arithmetic.

    Args:
        prices: Exact-decimal service prices.

    Returns:
        The exact DZD total.
    """
    total = money("0.00")
    for price in prices:
        total = total.add(price)
    return total


__all__ = [
    "BillingSnapshotFixture",
    "CASHIER_ID",
    "CLINIC_ID",
    "CONSULTATION_ID",
    "FIXED_TIME",
    "PATIENT_ID",
    "PAYMENT_ID",
    "PAYMENT_KEY",
    "SERVICE_IDS",
    "billing_snapshot",
    "draft_from_snapshot",
    "issued_invoice",
    "line_sources",
    "money",
    "partial_balance",
    "payment",
    "service_snapshot",
    "snapshot_prices",
    "total_of_prices",
]
