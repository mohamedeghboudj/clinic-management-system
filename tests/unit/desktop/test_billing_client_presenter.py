"""Focused D4 tests for desktop payment recovery and presentation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest

from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.clients.billing import BillingClient, RecoveryState
from clinic_management.desktop.presenters.billing import BillingPresenter, format_money
from clinic_management.domain.billing.balance import BalanceSummary
from clinic_management.domain.billing.enums import InvoiceStatus, SettlementStatus
from clinic_management.domain.shared.errors import (
    DependencyUnavailableError,
    NotFoundError,
    ValidationError,
)
from tests.support.billing_fixtures import FIXED_TIME, money


class Transport:
    """Synthetic transport that returns a configured command receipt."""

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Return wire responses for recovery reads and reject payment reposts."""
        del body, version
        if method == "GET" and path.startswith("/commands/"):
            self.keys.append(UUID(path.removeprefix("/commands/")))
            if self.receipt is None:
                raise NotFoundError(code="NOT_FOUND", message_key="command.missing")
            return {
                "key": str(self.receipt.key),
                "operation": self.receipt.operation,
                "resource_id": str(self.receipt.resource_id),
                "resource_version": self.receipt.resource_version,
                "committed_at": self.receipt.committed_at.isoformat(),
            }
        if method == "GET" and path.endswith("/balance"):
            balance = self.invoice_balance(UUID(int=80))
            return {
                "invoice_id": str(balance.invoice_id),
                "total": {"amount": "1000.00", "currency": "DZD"},
                "net_paid": {"amount": "400.00", "currency": "DZD"},
                "outstanding": {"amount": "600.00", "currency": "DZD"},
                "settlement": balance.settlement.value,
            }
        if method == "GET":
            summary = self.invoice_summary(UUID(int=80))
            return {
                "invoice_id": str(summary.invoice_id),
                "patient_id": str(summary.patient_id),
                "number": summary.number,
                "status": summary.status.value,
                "total": {"amount": "1000.00", "currency": "DZD"},
                "outstanding": {"amount": "600.00", "currency": "DZD"},
                "due_on": summary.due_on.isoformat() if summary.due_on else None,
                "version": summary.version,
            }
        raise AssertionError("recovery test must not repost a payment")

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


def test_pay_delegates_to_keyed_visit_transport() -> None:
    """Payment writes retain the original key and version at the shared boundary."""

    class WritingTransport(Transport):
        """Capture a keyed payment request without issuing network traffic."""

        def __init__(self) -> None:
            """Initialize the request capture."""
            super().__init__(receipt())
            self.request_values: tuple[object, ...] | None = None

        async def request(
            self,
            method: str,
            path: str,
            *,
            body: dict[str, object] | None = None,
            key: UUID | None = None,
            version: int | None = None,
        ) -> dict[str, object]:
            """Capture the shared transport call."""
            self.request_values = (method, path, body, key, version)
            return {"key": str(key)}

    transport = WritingTransport()
    key = UUID(int=700)
    result = __import__("asyncio").run(
        BillingClient(transport).pay(
            invoice_id=UUID(int=80),
            amount={"amount": "400.00", "currency": "DZD"},
            method="CASH",
            key=key,
            version=1,
        )
    )

    assert result == {"key": str(key)}
    assert transport.request_values == (
        "POST",
        "/invoices/00000000-0000-0000-0000-000000000050/payments",
        {"amount": {"amount": "400.00", "currency": "DZD"}, "method": "CASH"},
        key,
        1,
    )


def test_recovery_budget_is_bounded() -> None:
    """Invalid recovery budgets fail without sending a command."""
    with pytest.raises(DependencyUnavailableError):
        asyncio.run(
            BillingClient(Transport(None)).recover_payment(
                key=UUID(int=700), invoice_id=UUID(int=80), attempts=0
            )
        )


def test_recovery_without_receipt_response_is_unknown() -> None:
    """A transport returning no status body stays unresolved without crashing."""

    class EmptyTransport(Transport):
        """Return no receipt body for status lookups."""

        async def request(
            self,
            method: str,
            path: str,
            *,
            body: dict[str, object] | None = None,
            key: UUID | None = None,
            version: int | None = None,
        ) -> dict[str, object]:
            """Return an empty status response."""
            if path.startswith("/commands/"):
                return {}
            return await super().request(method, path, body=body, key=key, version=version)

    result = asyncio.run(
        BillingClient(EmptyTransport(None)).recover_payment(
            key=UUID(int=700), invoice_id=UUID(int=80), attempts=1
        )
    )
    assert result.state is RecoveryState.UNKNOWN


def test_wire_projection_errors_are_safe() -> None:
    """Malformed receipt, summary and balance projections do not leak details."""

    class BadTransport(Transport):
        """Return malformed shared projections."""

        async def request(
            self,
            method: str,
            path: str,
            *,
            body: dict[str, object] | None = None,
            key: UUID | None = None,
            version: int | None = None,
        ) -> dict[str, object]:
            """Return a malformed response for every read."""
            del method, path, body, key, version
            return {"invalid": True}

    client = BillingClient(BadTransport(None))
    for action in (
        client.summary(UUID(int=80)),
        client.balance(UUID(int=80)),
        client.recover_payment(key=UUID(int=700), invoice_id=UUID(int=80), attempts=1),
    ):
        with pytest.raises(ValidationError):
            asyncio.run(action)


def test_required_text_rejects_empty_wire_values() -> None:
    """Required receipt text fields cannot be empty strings."""
    from clinic_management.desktop.clients.billing import _required_text

    with pytest.raises(ValidationError):
        _required_text({"operation": ""}, "operation")


def test_required_int_rejects_negative_and_boolean_values() -> None:
    """Receipt versions must be nonnegative integers, not booleans."""
    from clinic_management.desktop.clients.billing import _required_int

    for value in (-1, True):
        with pytest.raises(ValidationError):
            _required_int({"version": value}, "version")


def test_optional_text_rejects_wrong_type_and_optional_date_accepts_none() -> None:
    """Optional wire fields preserve null while rejecting wrong scalar types."""
    from clinic_management.desktop.clients.billing import _optional_date, _optional_text

    assert _optional_text({"number": None}, "number") is None
    assert _optional_date({"due_on": None}, "due_on") is None
    with pytest.raises(ValidationError):
        _optional_text({"number": 1}, "number")
    with pytest.raises(ValidationError):
        _optional_date({"due_on": 1}, "due_on")


def test_money_wire_decoder_rejects_non_objects_and_wrong_scalars() -> None:
    """Money decoding rejects malformed fields rather than accepting floats."""
    from clinic_management.desktop.clients.billing import _money_from_wire

    for value in (
        None,
        {"amount": 400, "currency": "DZD"},
        {"amount": "400.00", "currency": 1},
        {"amount": "0", "currency": "DZD"},
        {"amount": "", "currency": "DZD"},
        {"amount": "400.00"},
        {"amount": "400.00", "currency": "DZD"},
        {"amount": "0", "currency": "DZD"},
    ):
        if value in (
            {"amount": "400.00", "currency": "DZD"},
            {"amount": "0", "currency": "DZD"},
        ):
            assert _money_from_wire(value).currency == "DZD"
        else:
            with pytest.raises(ValidationError):
                _money_from_wire(value)


def test_draft_issue_and_reverse_delegate_to_shared_transport() -> None:
    """Billing facade exposes every M5 command through VisitClient.request."""

    class CommandTransport(Transport):
        """Capture successful billing commands."""

        async def request(
            self,
            method: str,
            path: str,
            *,
            body: dict[str, object] | None = None,
            key: UUID | None = None,
            version: int | None = None,
        ) -> dict[str, object]:
            """Record the request and return a synthetic receipt body."""
            self.keys.append(key or UUID(int=0))
            return {
                "operation": path,
                "method": method,
                "body": body or {},
                "version": version or 0,
            }

    transport = CommandTransport(None)
    client = BillingClient(transport)
    draft = asyncio.run(
        client.draft(
            patient_id=UUID(int=20),
            consultation_id=UUID(int=30),
            service_ids=(UUID(int=40), UUID(int=41)),
            key=UUID(int=700),
        )
    )
    issue = asyncio.run(
        client.issue(
            invoice_id=UUID(int=80),
            due_on=FIXED_TIME.date(),
            key=UUID(int=701),
            version=0,
        )
    )
    reversal = asyncio.run(
        client.reverse(
            payment_id=UUID(int=701),
            amount={"amount": "100.00", "currency": "DZD"},
            reason="Correction",
            key=UUID(int=702),
            version=2,
        )
    )

    assert draft["method"] == issue["method"] == reversal["method"] == "POST"
    assert isinstance(draft["body"], dict)
    assert draft["body"]["service_ids"] == [str(UUID(int=40)), str(UUID(int=41))]
    assert issue["body"] == {"due_on": FIXED_TIME.date().isoformat()}
    assert isinstance(reversal["body"], dict)
    assert reversal["body"]["reason"] == "Correction"
    assert transport.keys == [UUID(int=700), UUID(int=701), UUID(int=702)]


def test_unknown_recovery_retains_original_key_and_does_not_repost() -> None:
    """Unknown status remains unknown after a bounded lookup with the same key."""
    transport = Transport(None)
    client = BillingClient(transport)
    key = UUID(int=700)

    result = asyncio.run(client.recover_payment(key=key, invoice_id=UUID(int=80), attempts=3))

    assert result.state is RecoveryState.UNKNOWN
    assert result.receipt is None
    assert transport.keys == [key, key, key]


def test_completed_recovery_refreshes_summary_and_balance() -> None:
    """A found receipt triggers authorized summary and balance refreshes."""
    transport = Transport(receipt())
    result = asyncio.run(
        BillingClient(transport).recover_payment(
            key=UUID(int=700),
            invoice_id=UUID(int=80),
            attempts=1,
        )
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
    result = asyncio.run(
        client.recover_payment(key=UUID(int=700), invoice_id=UUID(int=80), attempts=1)
    )

    assert presenter.recovery_message(result) == "payment.recovery.unknown"
    completed = result.__class__(RecoveryState.COMPLETED, receipt(), None, None)
    assert presenter.recovery_message(completed) == "payment.recovery.completed"
