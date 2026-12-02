"""Focused D1 tests for the synthetic billing snapshot fixture."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from clinic_management.domain.billing.enums import InvoiceStatus, SettlementStatus
from tests.support.billing_fixtures import (
    billing_snapshot,
    draft_from_snapshot,
    issued_invoice,
    line_sources,
    money,
    partial_balance,
    snapshot_prices,
    total_of_prices,
)


def test_snapshot_builds_ordered_immutable_invoice_lines() -> None:
    """Ordered service snapshots become ordered invoice lines with fixed prices."""
    snapshot = billing_snapshot()
    invoice = draft_from_snapshot(snapshot)

    assert invoice.status == InvoiceStatus.DRAFT
    assert line_sources(invoice) == (
        (snapshot.service_snapshots[0].service_id, "Consultation"),
        (snapshot.service_snapshots[1].service_id, "Diagnostic service"),
    )
    assert tuple(line.unit_price.amount for line in invoice.lines()) == (
        Decimal("700.00"),
        Decimal("300.00"),
    )
    assert invoice.total().amount == Decimal("1000.00")


def test_issued_invoice_keeps_snapshot_prices_after_source_price_edit() -> None:
    """Invoice lines retain their selected prices after a source tuple changes."""
    snapshot = billing_snapshot()
    invoice = issued_invoice(snapshot)
    original_prices = snapshot_prices(snapshot)
    changed_source = replace(
        snapshot.service_snapshots[0],
        unit_price=money("900.00"),
    )

    assert snapshot_prices(snapshot) == original_prices
    assert changed_source.unit_price.amount == Decimal("900.00")
    assert tuple(line.unit_price for line in invoice.lines()) == original_prices
    assert invoice.total().amount == Decimal("1000.00")
    assert InvoiceStatus.ISSUED == invoice.status


def test_partial_payment_fixture_has_expected_balance() -> None:
    """The shared synthetic fixture records 400 DZD paid and 600 DZD due."""
    balance = partial_balance()

    assert balance.total.amount == Decimal("1000.00")
    assert balance.net_paid.amount == Decimal("400.00")
    assert balance.outstanding.amount == Decimal("600.00")
    assert balance.settlement == SettlementStatus.PARTIAL


def test_price_sum_uses_exact_decimal_money() -> None:
    """The fixture total uses Money rather than floating-point arithmetic."""
    assert total_of_prices(snapshot_prices(billing_snapshot())).amount == Decimal("1000.00")
