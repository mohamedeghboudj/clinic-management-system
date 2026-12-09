"""Behavioral tests for the M5-owned billing screen state coordinator."""

from __future__ import annotations

import asyncio
from datetime import date
from uuid import UUID

from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.clients.billing import BillingClient, RecoveryState
from clinic_management.desktop.presenters.billing import BillingPresenter
from clinic_management.desktop.views.billing import BillingView, BillingViewState
from clinic_management.domain.billing.enums import InvoiceStatus, SettlementStatus
from clinic_management.domain.shared.errors import (
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
)
from tests.support.billing_fixtures import FIXED_TIME


class ViewTransport:
    """Synthetic VisitClient-compatible transport for GUI behavior tests."""

    def __init__(self) -> None:
        """Initialize an issued 1,000 DZD invoice projection."""
        self.payment_outcome_unknown = False
        self.receipt = CommandReceipt(
            key=UUID(int=700),
            operation="BillingWorkflow.pay",
            resource_id=UUID(int=701),
            resource_version=2,
            committed_at=FIXED_TIME,
        )
        self.calls: list[tuple[str, str, object]] = []
        self.fail_next = False
        self.unknown = False

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Return synthetic wire DTOs and capture command headers/keys."""
        self.calls.append((method, path, (body, key, version)))
        if self.payment_outcome_unknown and method == "POST" and path.endswith("/payments"):
            self.payment_outcome_unknown = False
            raise DependencyUnavailableError(
                code="RETRY_EXHAUSTED", message_key="transport.retry.exhausted"
            )
        if self.fail_next:
            self.fail_next = False
            raise ConflictError(code="CONFLICT", message_key="invoice.version.stale")
        if path.startswith("/commands/"):
            if self.unknown:
                raise NotFoundError(code="NOT_FOUND", message_key="command.missing")
            return {
                "key": str(self.receipt.key),
                "operation": self.receipt.operation,
                "resource_id": str(self.receipt.resource_id),
                "resource_version": self.receipt.resource_version,
                "committed_at": self.receipt.committed_at.isoformat(),
            }
        if path.endswith("/balance"):
            return {
                "invoice_id": str(UUID(int=80)),
                "total": {"amount": "1000.00", "currency": "DZD"},
                "net_paid": {"amount": "400.00", "currency": "DZD"},
                "outstanding": {"amount": "600.00", "currency": "DZD"},
                "settlement": SettlementStatus.PARTIAL.value,
            }
        return {
            "invoice_id": str(UUID(int=80)),
            "patient_id": str(UUID(int=20)),
            "number": "INV-2026-0000001",
            "status": InvoiceStatus.ISSUED.value,
            "total": {"amount": "1000.00", "currency": "DZD"},
            "outstanding": {"amount": "600.00", "currency": "DZD"},
            "due_on": FIXED_TIME.date().isoformat(),
            "version": 2,
        }


def test_view_loads_invoice_summary_and_balance() -> None:
    """The ready state exposes total, status, settlement and outstanding balance."""
    transport = ViewTransport()
    view = BillingView(BillingClient(transport), BillingPresenter())

    model = asyncio.run(view.load(UUID(int=80), locale="fr_DZ"))

    assert model.state is BillingViewState.READY
    assert model.presentation is not None
    assert model.presentation.total == "1 000,00 DZD"
    assert model.presentation.outstanding == "600,00 DZD"
    assert model.presentation.settlement == SettlementStatus.PARTIAL.value


def test_view_model_property_and_issue_failure_state() -> None:
    """The view exposes its current model and maps issue failures safely."""
    transport = ViewTransport()
    transport.fail_next = True
    view = BillingView(BillingClient(transport), BillingPresenter())

    failed = asyncio.run(
        view.issue(
            UUID(int=80),
            due_on=date(2026, 12, 3),
            key=UUID(int=701),
            version=0,
        )
    )

    assert view.model is failed
    assert failed.state is BillingViewState.ERROR
    assert failed.error_message_key == "invoice.version.stale"


def test_view_issues_invoice_and_records_partial_payment() -> None:
    """Issue and payment actions retain keys/versions and refresh the screen."""
    transport = ViewTransport()
    view = BillingView(BillingClient(transport), BillingPresenter())

    issued = asyncio.run(
        view.issue(
            UUID(int=80),
            due_on=date(2026, 12, 3),
            key=UUID(int=701),
            version=0,
        )
    )
    paid = asyncio.run(
        view.pay(
            UUID(int=80),
            amount={"amount": "400.00", "currency": "DZD"},
            method="CASH",
            key=UUID(int=702),
            version=1,
        )
    )

    assert issued.state is BillingViewState.READY
    assert paid.presentation is not None
    assert paid.presentation.outstanding == "600.00 DZD"
    assert paid.pending_payment_key is None
    assert transport.calls[0][0:2] == (
        "POST",
        "/invoices/00000000-0000-0000-0000-000000000050/issue",
    )
    assert ("POST", "/invoices/00000000-0000-0000-0000-000000000050/payments") in [
        call[0:2] for call in transport.calls
    ]


def test_view_reverse_failure_maps_to_error_state() -> None:
    """Payment reversal errors are represented as safe view message keys."""
    transport = ViewTransport()
    transport.fail_next = True
    view = BillingView(BillingClient(transport), BillingPresenter())

    failed = asyncio.run(
        view.reverse(
            UUID(int=701),
            UUID(int=80),
            amount={"amount": "100.00", "currency": "DZD"},
            reason="Correction",
            key=UUID(int=703),
            version=2,
        )
    )

    assert failed.state is BillingViewState.ERROR
    assert failed.error_message_key == "invoice.version.stale"


def test_view_reverses_payment_and_reports_safe_errors() -> None:
    """Reversal uses the parent invoice version and failures become view keys."""
    transport = ViewTransport()
    view = BillingView(BillingClient(transport), BillingPresenter())

    reversed_model = asyncio.run(
        view.reverse(
            UUID(int=701),
            UUID(int=80),
            amount={"amount": "100.00", "currency": "DZD"},
            reason="Correction",
            key=UUID(int=703),
            version=2,
        )
    )
    transport.fail_next = True
    failed = asyncio.run(
        view.pay(
            UUID(int=80),
            amount={"amount": "400.00", "currency": "DZD"},
            method="CASH",
            key=UUID(int=704),
            version=2,
        )
    )

    assert reversed_model.state is BillingViewState.READY
    assert failed.state is BillingViewState.ERROR
    assert failed.error_message_key == "invoice.version.stale"


def test_view_recovery_failure_maps_to_error_state() -> None:
    """Recovery budget errors do not expose exceptions to the GUI."""
    transport = ViewTransport()
    view = BillingView(BillingClient(transport), BillingPresenter())

    failed = asyncio.run(view.recover(UUID(int=80), key=UUID(int=705), attempts=0))

    assert failed.state is BillingViewState.ERROR
    assert failed.error_message_key == "command.recovery.budget.invalid"


def test_view_recovery_completed_state_renders_projection() -> None:
    """A resolved payment outcome transitions the view to READY with receipt data."""
    transport = ViewTransport()
    view = BillingView(BillingClient(transport), BillingPresenter())

    model = asyncio.run(view.recover(UUID(int=80), key=UUID(int=700), attempts=1))

    assert model.state is BillingViewState.READY
    assert model.presentation is not None
    assert model.recovery is not None
    assert model.recovery.state is RecoveryState.COMPLETED


def test_view_recovery_keeps_unknown_payment_outcome_visible() -> None:
    """An unresolved command remains recoverable and never creates a replacement write."""
    transport = ViewTransport()
    transport.unknown = True
    view = BillingView(BillingClient(transport), BillingPresenter())

    model = asyncio.run(view.recover(UUID(int=80), key=UUID(int=705), attempts=1))

    assert model.state is BillingViewState.RECOVERING
    assert model.recovery is not None
    assert model.recovery.state is RecoveryState.UNKNOWN
    assert model.error_message_key == "payment.recovery.unknown"
    assert not any(method == "POST" for method, _path, _value in transport.calls)


def test_wire_decoders_reject_invalid_projection() -> None:
    """Malformed shared projections surface a safe validation error to the view."""
    transport = ViewTransport()
    transport.request = _bad_request  # type: ignore[method-assign]
    view = BillingView(BillingClient(transport), BillingPresenter())

    model = asyncio.run(view.load(UUID(int=80)))

    assert model.state is BillingViewState.ERROR
    assert model.error_message_key == "api.response.invalid"


async def _bad_request(
    method: str,
    path: str,
    *,
    body: dict[str, object] | None = None,
    key: UUID | None = None,
    version: int | None = None,
) -> dict[str, object]:
    """Return an invalid projection for decoder failure coverage."""
    del method, path, body, key, version
    return {"invalid": True}
