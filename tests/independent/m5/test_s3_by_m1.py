"""Independent cashier acceptance against the panel, HTTP client and billing workflow."""

from dataclasses import replace
from decimal import Decimal
from tkinter import messagebox
from typing import cast
from uuid import UUID, uuid4

import pytest

from clinic_management.desktop.panels.billing import CashierPanel
from clinic_management.domain.access.enums import Permission, Role
from tests.unit.desktop.cashier_support import (
    DUE,
    SERVICES,
    VISIT,
    Host,
    Selection,
    Session,
    Transport,
    Widget,
    fake_widgets,
    mount_cashier,
)


def _open(
    patch: pytest.MonkeyPatch, wire: Transport, selection: Selection = VISIT
) -> tuple[CashierPanel, Host]:
    """Create an independent workstation sharing only the synthetic server."""
    assert wire.actor
    host = Host(Session(wire.actor, wire.client()), selection)
    panel = mount_cashier(fake_widgets(patch), host)
    host.jobs.drain()
    return panel, host


def _issued(patch: pytest.MonkeyPatch, wire: Transport) -> tuple[CashierPanel, Host, UUID]:
    """Create a fresh issued invoice through the actual button callbacks."""
    patch.setattr(messagebox, "askyesno", lambda *args, **kwargs: True)
    panel, host = _open(patch, wire)
    panel.draft(host.current())
    host.jobs.drain()
    panel._form.inputs["due"].set(DUE)
    panel._form.buttons["issue"].invoke()
    host.jobs.drain()
    invoice = host.current().invoice_id
    assert (
        invoice and panel._model.presentation and panel._model.presentation.total == "1,000.00 DZD"
    )
    return panel, host, invoice


def _enabled(panel: CashierPanel, action: str) -> bool:
    """Inspect the current headless button state."""
    return not cast("Widget", panel._form.buttons[action]).disabled


def _effects(wire: Transport) -> tuple[int, int, int, int]:
    """Count payments, receipts, audit records and outbox events."""
    s = wire.state
    return len(s.payments), len(s.receipts), len(s.audit), len(s.events)


@pytest.mark.parametrize("lost", [0, 408, 502, 503])
def test_two_views_and_one_intent(monkeypatch: pytest.MonkeyPatch, lost: int) -> None:
    """Keep one payment through repricing, response loss and a missing receipt."""
    wire = Transport()
    first, host, invoice = _issued(monkeypatch, wire)
    second, peer = _open(monkeypatch, wire, Selection(invoice_id=invoice))
    lines = wire.state.invoices[invoice].lines()
    wire.catalogue.prices[SERVICES[0]] = "950.00"
    wire.payment_loss = lost
    first.pay(Decimal("400"), "CASH")
    first.pay(Decimal("400"), "CASH")
    host.jobs.drain()
    assert first._pending
    key = first._pending.key
    wire.hide_receipts = True
    first.recover()
    host.jobs.drain()
    assert not _enabled(first, "pay")
    first.pay(Decimal("401"), "CARD")
    host.jobs.drain()
    wire.hide_receipts = False
    first.recover()
    host.jobs.drain()
    second.refresh(None)
    peer.jobs.drain()
    for panel in (first, second):
        view = panel._model.presentation
        assert view and (view.total, view.paid, view.outstanding) == (
            "1,000.00 DZD",
            "400.00 DZD",
            "600.00 DZD",
        )
    assert _effects(wire) == (1, 3, 3, 3)
    assert wire.state.invoices[invoice].lines() == lines
    assert [r.key for r in wire.requests if r.path.endswith("/payments")] == [str(key)]
    assert first._pending is None


def test_reopen_after_lost_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """Require a reconciliation path or payment hold after losing the local key."""
    wire = Transport()
    first, host, invoice = _issued(monkeypatch, wire)
    wire.payment_loss = 0
    first.pay(Decimal("400"), "CASH")
    host.jobs.drain()
    assert first._pending and not _enabled(first, "pay")
    first.close()
    fresh, _ = _open(monkeypatch, wire, Selection(invoice_id=invoice))
    assert fresh._model.presentation and fresh._model.presentation.outstanding == "600.00 DZD"
    assert _effects(wire) == (1, 3, 3, 3)
    assert (
        not _enabled(fresh, "pay")
        or _enabled(fresh, "recover")
        or fresh._form.inputs["receipt"].get()
    ), "No transaction evidence or hold after restart"


def test_reversal_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Show the reason and exact amount before reversing and honor cancellation."""
    wire = Transport()
    panel, host, _ = _issued(monkeypatch, wire)
    panel.pay(Decimal("400"), "CASH")
    host.jobs.drain()
    messages: list[str] = []

    def decline(_title: str, text: str, **_kwargs: object) -> bool:
        """Capture only synthetic confirmation text."""
        messages.append(text)
        return False

    monkeypatch.setattr(messagebox, "askyesno", decline)
    panel.reverse(UUID(panel._form.inputs["receipt"].get()), Decimal("100"), "Correct duplicate")
    host.jobs.drain()
    assert not wire.state.reversals
    assert "100.00 DZD" in messages[-1] and "Correct duplicate" in messages[-1]


def test_remaining_reversal_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject even a cent above the amount remaining on the receipt."""
    wire = Transport()
    panel, host, _ = _issued(monkeypatch, wire)
    panel.pay(Decimal("400"), "CASH")
    host.jobs.drain()
    receipt = UUID(panel._form.inputs["receipt"].get())
    for value in ("100", "300.01"):
        panel.reverse(receipt, Decimal(value), "Synthetic correction")
        host.jobs.drain()
    assert len(wire.state.reversals) == 1
    assert panel._model.presentation and panel._model.presentation.outstanding == "700.00 DZD"


@pytest.mark.parametrize("scenario", ["denied", "excess", "rollback"])
def test_rejection_is_atomic(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    """Ensure no durable payment effect survives a refusal or outbox failure."""
    wire = Transport(
        permissions=(Permission.BILLING_READ, Permission.BILLING_WRITE)
        if scenario == "denied"
        else None
    )
    panel, host, _ = _issued(monkeypatch, wire)
    wire.transactions.fail_event = scenario == "rollback"
    panel.pay(Decimal("1000.01" if scenario == "excess" else "400"), "CASH")
    host.jobs.drain()
    assert _effects(wire) == (0, 2, 2, 2)


def test_distinct_manager_reopens_and_corrects_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Share only the synthetic server between cashier and manager, then check the ledger."""
    wire = Transport(
        permissions=(Permission.BILLING_READ, Permission.BILLING_WRITE, Permission.PAYMENT_RECORD)
    )
    cashier, host, invoice = _issued(monkeypatch, wire)
    cashier.pay(Decimal("400"), "CASH")
    host.jobs.drain()
    assert not _enabled(cashier, "reverse")
    host.sign_out()
    assert wire.actor
    manager = replace(
        wire.actor,
        account_id=uuid4(),
        membership_id=uuid4(),
        staff_id=uuid4(),
        roles=frozenset({Role.MANAGER}),
    )
    peer = Host(Session(manager, wire.client(actor=manager)), Selection(invoice_id=invoice))
    panel = mount_cashier(fake_widgets(monkeypatch), peer)
    peer.jobs.drain()
    assert _enabled(panel, "reverse") and not _enabled(panel, "pay")
    payment = UUID(panel._form.inputs["receipt"].get())
    panel.reverse(payment, Decimal("100"), "Correction")
    peer.jobs.drain()
    panel.reverse(payment, Decimal("300.01"), "Excess")
    peer.jobs.drain()
    assert len(wire.state.reversals) == len(wire.state.payments) == 1
    reopened, _ = _open(monkeypatch, wire, Selection(invoice_id=invoice))
    assert reopened._model.presentation and reopened._model.presentation.outstanding == "700.00 DZD"
