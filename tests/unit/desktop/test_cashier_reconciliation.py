"""Cashier behavior when transport and authorization change during reconciliation."""

from dataclasses import replace
from decimal import Decimal
from tkinter import messagebox
from uuid import UUID

import pytest

from tests.unit.desktop.cashier_support import VISIT
from tests.unit.desktop.test_cashier_panel import (
    _enabled,
    _invoke,
    _issued,
    _pay,
    _reconciled,
    _setup,
)


def test_deny_receipt_after_response_loss_keeps_original_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Temporarily denied status hides details without making another charge safe."""
    panel, host, transport, _ = _setup(monkeypatch, attempts=2)
    _issued(panel, host)
    transport.payment_loss = 0
    transport.deny_receipts = True
    _pay(panel)
    host.jobs.drain()
    assert panel._pending is not None and not _enabled(panel, "pay")
    assert panel._model.presentation is None and "unavailable" in panel._form.status.get()
    key = panel._pending.key
    transport.deny_receipts = False
    panel.refresh(None)
    host.jobs.drain()
    _reconciled(panel)
    assert len(transport.state.payments) == 1
    assert transport.requests[-3].path.endswith(str(key))


def test_reconnect_during_write_reconciles_when_the_write_becomes_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep a queued reconnect stronger than a deferred invoice-only refresh."""
    panel, host, transport, _ = _setup(monkeypatch)
    _issued(panel, host)
    transport.payment_loss = 0
    _pay(panel)
    panel.refresh(None)
    assert len(host.jobs.waiting) == 1
    host.jobs.drain()
    _reconciled(panel)
    assert len(transport.state.payments) == 1


def test_reopening_and_patient_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject a mismatched patient projection, then reopen by exact invoice reference."""
    panel, host, transport, _ = _setup(monkeypatch)
    invoice_id = _issued(panel, host)
    host.select(replace(VISIT, invoice_id=invoice_id, patient_id=UUID(int=999)))
    host.jobs.drain()
    denied = panel._model.presentation
    assert denied is None
    host.select(VISIT)
    panel._form.inputs["invoice"].set(str(invoice_id))
    _invoke(panel, "open")
    host.jobs.drain()
    assert host.current().patient_id is None
    assert panel._model.presentation and panel._model.presentation.invoice_id == str(invoice_id)
    assert len(transport.state.invoices) == 1


def test_confirmation_decline_and_selection_switch_do_not_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never send a payment after a cancelled confirmation or stale modal intent."""
    panel, host, transport, _ = _setup(monkeypatch)
    _issued(panel, host)
    monkeypatch.setattr(messagebox, "askyesno", lambda *_args, **_kw: False)
    panel.pay(Decimal("400"), "CASH")
    assert not host.jobs.waiting

    def switch_selection(*_args: object, **_kw: object) -> bool:
        """Change selection while Tk runs the confirmation dialog's event loop."""
        host.select(VISIT)
        return True

    monkeypatch.setattr(messagebox, "askyesno", switch_selection)
    panel.pay(Decimal("400"), "CASH")
    host.jobs.drain()
    assert not transport.state.payments
