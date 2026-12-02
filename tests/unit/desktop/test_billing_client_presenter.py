"""Focused D4 tests for desktop payment recovery and presentation."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.clients.billing import BillingClient, RecoveryState
from clinic_management.desktop.presenters.billing import BillingPresenter, format_money
from clinic_management.domain.billing.balance import BalanceSummary
from clinic_management.domain.billing.enums import InvoiceStatus, SettlementStatus
from tests.support.billing_fixtures import FIXED_TIME, money


class Transport:
    """Synthetic transport that returns a configured command receipt."""

    def __init__(self, receipt: CommandReceipt | None) -> None:
        """Bind the optional receipt and fixed projections."""
        self.receipt = receipt
        self.keys: list[UUID] = []
        self.invoice_id = UUID(int=80)

    def command_status(self, key: UUID) -> CommandReceipt | None:
        """Record the original key and return the configured result."""
        self.keys.append(key)
        return self.receipt

    def invoice_summary(self, invoice_id: UUID) -> InvoiceSummary:
        """Return a synthetic authorized summary."""
        return InvoiceSummary(
            invoice_id=invoice_id,
            patient_id=UUID(int=20),
            number="INV-2026-0000001",
            status=InvoiceStatus.ISSUED,
            total=money("1000"),
            outstanding=money("600"),
            due_on=FIXED_TIME.date(),
            version=2,
        )

    def invoice_balance(self, invoice_id: UUID) -> BalanceSummary:
        """Return a synthetic authorized balance."""
        return BalanceSummary(
            invoice_id=invoice_id,
            total=money("1000"),
            net_paid=money("400"),
            outstanding=money("600"),
            settlement=SettlementStatus.PARTIAL,
        )


def receipt() -> CommandReceipt:
    """Build a synthetic committed payment receipt."""
    return CommandReceipt(
        key=UUID(int=700),
        operation="BillingWorkflow.pay",
        resource_id=UUID(int=701),
        resource_version=2,
        committed_at=datetime(2026, 11, 1, tzinfo=UTC),
    )


def test_unknown_recovery_retains_original_key_and_does_not_repost() -> None:
    """Unknown status remains unknown after a bounded lookup with the same key."""
    transport = Transport(None)
    client = BillingClient(transport)
    key = UUID(int=700)

    result = client.recover_payment(key=key, invoice_id=UUID(int=80), attempts=3)

    assert result.state is RecoveryState.UNKNOWN
    assert result.receipt is None
    assert transport.keys == [key, key, key]


def test_completed_recovery_refreshes_summary_and_balance() -> None:
    """A found receipt triggers authorized summary and balance refreshes."""
    transport = Transport(receipt())
    result = BillingClient(transport).recover_payment(
        key=UUID(int=700),
        invoice_id=UUID(int=80),
        attempts=1,
    )

    assert result.state is RecoveryState.COMPLETED
    assert result.receipt == receipt()
    assert result.summary is not None
    assert result.balance is not None
    assert result.balance.outstanding.amount == money("600").amount


def test_presenter_formats_money_without_reusing_display_text_for_math() -> None:
    """Presenter formats exact Money for en_US and fr_DZ display locales."""
    assert format_money(money("1000"), "en_US") == "1,000.00 DZD"
    assert format_money(money("1000"), "fr_DZ") == "1 000,00 DZD"

    summary = Transport(receipt()).invoice_summary(UUID(int=80))
    balance = Transport(receipt()).invoice_balance(UUID(int=80))
    presentation = BillingPresenter().present(summary, balance, locale="fr_DZ")

    assert presentation.total == "1 000,00 DZD"
    assert presentation.outstanding == "600,00 DZD"
    assert presentation.version == 2


def test_presenter_exposes_recovery_message_keys() -> None:
    """Recovery states map to stable resource keys rather than raw errors."""
    presenter = BillingPresenter()
    client = BillingClient(Transport(None))
    result = client.recover_payment(key=UUID(int=700), invoice_id=UUID(int=80), attempts=1)

    assert presenter.recovery_message(result) == "payment.recovery.unknown"
    completed = result.__class__(RecoveryState.COMPLETED, receipt(), None, None)
    assert presenter.recovery_message(completed) == "payment.recovery.completed"
