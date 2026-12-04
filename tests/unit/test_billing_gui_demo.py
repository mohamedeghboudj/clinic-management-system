"""Tests for the runnable synthetic Tk billing demonstration."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from uuid import UUID

import pytest

from clinic_management.domain.shared.errors import NotFoundError
from scripts.billing_gui_demo import DemoState, DemoTransport


def test_demo_transport_records_400_and_returns_600_balance() -> None:
    """The demo transport models the required 1,000/400/600 scenario."""
    state = DemoState()
    transport = DemoTransport(state)

    response = asyncio.run(
        transport.request(
            "POST",
            "/invoices/00000000-0000-0000-0000-000000000050/payments",
            body={"amount": {"amount": "400.00", "currency": "DZD"}, "method": "CASH"},
            key=UUID(int=700),
        )
    )
    balance = asyncio.run(
        transport.request(
            "GET",
            "/invoices/00000000-0000-0000-0000-000000000050/balance",
        )
    )

    assert response["operation"] == "BillingWorkflow.pay"
    assert balance["outstanding"] == {"amount": "600.00", "currency": "DZD"}
    assert state.payment_recorded is True


def test_demo_transport_lost_response_is_recoverable_without_duplicate_payment() -> None:
    """A lost response leaves one payment and the original receipt available."""
    state = DemoState(response_lost=True)
    transport = DemoTransport(state)
    key = UUID(int=700)

    with pytest.raises(ConnectionError):
        asyncio.run(
            transport.request(
                "POST",
                "/invoices/00000000-0000-0000-0000-000000000050/payments",
                body={"amount": {"amount": "400.00", "currency": "DZD"}, "method": "CASH"},
                key=key,
            )
        )
    recovered = asyncio.run(transport.request("GET", "/commands/" + str(key)))
    replay = asyncio.run(
        transport.request(
            "POST",
            "/invoices/00000000-0000-0000-0000-000000000050/payments",
            body={"amount": {"amount": "400.00", "currency": "DZD"}, "method": "CASH"},
            key=key,
        )
    )

    assert recovered == replay
    assert state.paid == Decimal("400.00")
    assert state.total - state.paid == Decimal("600.00")
    assert state.version == 2


def test_demo_transport_hides_unavailable_receipt() -> None:
    """The demo status lookup reports an unresolved command safely."""
    transport = DemoTransport(DemoState(recovery_available=False))

    with pytest.raises(NotFoundError):
        asyncio.run(transport.request("GET", "/commands/" + str(UUID(int=700))))
