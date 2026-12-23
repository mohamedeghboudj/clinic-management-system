"""Tests for the runnable synthetic Tk billing demonstration."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tkinter as tk
from decimal import Decimal
from uuid import UUID

import pytest

from clinic_management.desktop.clients.billing import BillingClient
from clinic_management.desktop.presenters.billing import BillingPresenter
from clinic_management.desktop.views.billing import BillingView, BillingViewState
from clinic_management.domain.shared.errors import DependencyUnavailableError, NotFoundError
from scripts.billing_gui_demo import BillingDemoWindow, DemoState, DemoTransport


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

    with pytest.raises(DependencyUnavailableError):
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


def test_demo_view_distinguishes_normal_and_lost_response_paths() -> None:
    """The view exposes recovery state for loss and ready state for normal response."""
    normal_state = DemoState(response_lost=False)
    normal_view = BillingView(BillingClient(DemoTransport(normal_state)), BillingPresenter())
    normal = asyncio.run(
        normal_view.pay(
            UUID(int=80),
            amount={"amount": "400.00", "currency": "DZD"},
            method="CASH",
            key=UUID(int=700),
            version=1,
        )
    )
    assert normal.state is BillingViewState.READY
    assert normal.presentation is not None
    assert normal.presentation.paid == "400.00 DZD"
    assert normal.presentation.outstanding == "600.00 DZD"

    lost_state = DemoState(response_lost=True)
    lost_view = BillingView(BillingClient(DemoTransport(lost_state)), BillingPresenter())
    unknown = asyncio.run(
        lost_view.pay(
            UUID(int=80),
            amount={"amount": "400.00", "currency": "DZD"},
            method="CASH",
            key=UUID(int=700),
            version=1,
        )
    )
    assert unknown.state is BillingViewState.RECOVERING
    assert unknown.error_message_key == "payment.outcome.unknown"
    assert unknown.pending_payment_key == UUID(int=700)
    recovered = asyncio.run(lost_view.recover(UUID(int=80), key=UUID(int=700)))
    assert recovered.state is BillingViewState.READY
    assert recovered.presentation is not None
    assert recovered.presentation.paid == "400.00 DZD"
    assert recovered.presentation.outstanding == "600.00 DZD"


def test_demo_transport_hides_unavailable_receipt() -> None:
    """The demo status lookup reports an unresolved command safely."""
    transport = DemoTransport(DemoState(recovery_available=False))

    with pytest.raises(NotFoundError):
        asyncio.run(transport.request("GET", "/commands/" + str(UUID(int=700))))


@pytest.mark.parametrize("lost", [False, True])
def test_bound_payment_and_recovery_buttons(lost: bool) -> None:
    """Invoke actual Tk buttons on a hidden window for both synthetic scenarios."""
    # Tcl keeps process-global interpreter state. Give each real window its own event loop.
    result = subprocess.run(  # noqa: S603 -- local test module and synthetic scenario only
        [sys.executable, "-m", "tests.unit.test_billing_gui_demo", str(lost)],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    if result.returncode == 77:
        pytest.skip("Tk button integration requires a graphical display")
    assert result.returncode == 0, result.stderr


def exercise_window(lost: bool) -> None:
    """Exercise the demo on a fresh Tcl interpreter."""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" not in str(exc).lower():
            raise
        raise SystemExit(77) from exc
    try:
        root.withdraw()
        window = BillingDemoWindow(root)
        if not lost:
            window.scenario.current(0)
            window.scenario.event_generate("<<ComboboxSelected>>")
            root.update()
        assert window.pay_button.instate(["!disabled"])
        assert window.recover_button.instate(["disabled"])
        window.pay_button.invoke()
        if lost:
            assert "may already have been recorded" in window.message.cget("text")
            assert window.view.model.pending_payment_key in window.transport.receipts
            assert window.pay_button.instate(["disabled"])
            assert window.recover_button.instate(["!disabled"])
            window.pay_button.invoke()
            window.recover_button.invoke()
        assert window.paid.cget("text") == "Paid: 400.00 DZD"
        assert window.outstanding.cget("text") == "Outstanding: 600.00 DZD"
        assert "Command key:" in window.receipt.cget("text")
        assert window.view.model.pending_payment_key is None
        assert window.recover_button.instate(["disabled"])
        assert window.pay_button.instate(["!disabled"])
        window.amount.delete(0, tk.END)
        window.amount.insert(0, "600.00")
        window.pay_button.invoke()
        assert len(window.transport.receipts) == 2
        assert window.outstanding.cget("text") == "Outstanding: 0.00 DZD"
        assert window.pay_button.instate(["disabled"])
    finally:
        root.destroy()


if __name__ == "__main__":
    exercise_window(sys.argv[1] == "True")
