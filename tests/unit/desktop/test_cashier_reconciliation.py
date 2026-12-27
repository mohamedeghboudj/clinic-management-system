"""Cashier behavior when transport and authorization change during reconciliation."""

from dataclasses import replace
from decimal import Decimal
from tkinter import messagebox
from uuid import UUID

import pytest

from tests.unit.desktop.cashier_support import VISIT, Selection
from tests.unit.desktop.test_cashier_panel import (
    _enabled,
    _invoke,
    _issued,
    _lose_payment,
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


def test_reopen_requires_ledger_review_and_a_separate_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Protect the original effects through restart, cancellation and a distinct payment."""
    first, original_host, transport, _ = _setup(monkeypatch)
    invoice_id = _issued(first, original_host)
    original_key = _lose_payment(first, original_host, transport)
    original_host.sign_out()
    first.close()
    assert first._pending is None and first._model.presentation is None
    reopened, host, _, confirmations = _setup(
        monkeypatch, Selection(invoice_id=invoice_id), transport=transport
    )
    host.jobs.drain()
    assert reopened._model.presentation and reopened._model.presentation.outstanding == "600.00 DZD"
    assert _enabled(reopened, "review_ledger") and not _enabled(reopened, "recover")
    assert not _enabled(reopened, "pay") and "approved ledger" in reopened._form.status.get()
    assert reopened._form.inputs["receipt"].get() == str(next(iter(transport.state.payments)))
    reopened.pay(Decimal("400"), "CASH")

    def cancel(_title: str, message: str, **options: object) -> bool:
        """Check the authorized-ledger prompt and leave the hold in place."""
        assert "approved ledger" in message and "still uncertain" in message
        assert options["default"] == messagebox.NO
        return False

    with monkeypatch.context() as modal:
        modal.setattr(messagebox, "askyesno", cancel)
        _invoke(reopened, "review_ledger")
    assert not _enabled(reopened, "pay")
    receipts = tuple(transport.state.receipts.values())
    original_effects = receipts, tuple(transport.state.audit), tuple(transport.state.events)
    assert (len(transport.state.payments), *map(len, original_effects)) == (1, 3, 3, 3)
    assert sum(entry.receipt.key == original_key for entry in receipts) == 1

    _invoke(reopened, "review_ledger")
    assert _enabled(reopened, "pay") and not _enabled(reopened, "review_ledger")
    assert not host.jobs.waiting
    assert len(transport.state.payments) == 1
    with monkeypatch.context() as modal:
        modal.setattr(messagebox, "askyesno", lambda *_args, **_options: False)
        _pay(reopened, "100")
    assert not host.jobs.waiting
    _pay(reopened, "100")
    host.jobs.drain()
    assert confirmations[-1] == ("Confirm payment", "Record a separate new payment of 100.00 DZD?")
    payments = [r for r in transport.requests if r.path.endswith("/payments")]
    assert len(payments) == 2 and payments[0].key == str(original_key) != payments[1].key
    assert len(transport.state.payments) == 2
    assert reopened._model.presentation and reopened._model.presentation.outstanding == "500.00 DZD"
    assert tuple(transport.state.receipts.values())[:-1] == original_effects[0]
    assert tuple(transport.state.audit)[:-1] == original_effects[1]
    assert tuple(transport.state.events)[:-1] == original_effects[2]


@pytest.mark.parametrize("change", ["patient", "invoice", "sign-out", "denied", "version"])
def test_ledger_review_is_bound_to_authorized_context(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Invalidate the ledger attestation when authorization or the invoice changes during Tk."""
    original, first, transport, _ = _setup(monkeypatch)
    invoice_id = _issued(original, first)
    _pay(original)
    first.jobs.drain()
    selected = Selection(invoice_id=invoice_id)
    reopened, host, _, _ = _setup(monkeypatch, selected, transport=transport)
    host.jobs.drain()
    if change == "version":
        original.pay(Decimal("50"), "CASH")
        first.jobs.drain()

    def change_context(*_args: object, **_options: object) -> bool:
        """Deliver a selection or server change before the modal returns Yes."""
        if change == "sign-out":
            host.sign_out()
        elif change == "patient":
            host.select(replace(selected, patient_id=UUID(int=999)))
        elif change == "invoice":
            host.select(VISIT)
        else:
            if change == "denied":
                assert transport.actor is not None
                transport.actor = replace(transport.actor, clinic_id=UUID(int=888))
            reopened.refresh(None)
        host.jobs.drain()
        return True

    monkeypatch.setattr(messagebox, "askyesno", change_context)
    _invoke(reopened, "review_ledger")
    assert reopened._reviewed_payment_version is None
    assert len(transport.state.payments) == (2 if change == "version" else 1)
    if change in {"sign-out", "denied"}:
        assert reopened._model.presentation is None
        assert host.signed_out == (change == "sign-out")
    else:
        host.select(selected)
        host.jobs.drain()
        assert not _enabled(reopened, "pay") and _enabled(reopened, "review_ledger")


@pytest.mark.parametrize("change", ["cancel", "receipt", "invoice", "epoch", "projection"])
def test_reversal_modal_rechecks_context(monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    """Submit zero reversal requests when the confirmation is cancelled or superseded."""
    panel, host, transport, _ = _setup(monkeypatch)
    _issued(panel, host)
    _pay(panel)
    host.jobs.drain()
    receipt = panel._form.inputs["receipt"].get()

    def confirm(_title: str, message: str, **options: object) -> bool:
        """Verify the prompt and simulate events dispatched by the nested Tk loop."""
        assert message == f"Reverse 100.00 DZD?\n\nReceipt {receipt}\nReason: Correct duplicate"
        assert options["default"] == messagebox.NO
        if change == "receipt":
            panel._form.inputs["receipt"].set(str(UUID(int=999)))
        elif change == "invoice":
            host.select(VISIT)
        elif change == "epoch":
            host.adapter.session = replace(host.adapter.session, epoch=2)
        elif change == "projection":
            panel.refresh(None)
            host.jobs.drain()
        return change != "cancel"

    monkeypatch.setattr(messagebox, "askyesno", confirm)
    panel.reverse(UUID(receipt), Decimal("100"), " Correct duplicate ")
    host.jobs.drain()
    assert not any(request.path.endswith("/reversals") for request in transport.requests)


def test_stale_reversal_reloads_and_needs_a_new_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject the stale write, then confirm again using the refreshed invoice version."""
    panel, host, transport, _ = _setup(monkeypatch)
    invoice_id = _issued(panel, host)
    _pay(panel)
    host.jobs.drain()
    receipt = UUID(panel._form.inputs["receipt"].get())
    peer, second, _, confirmations = _setup(
        monkeypatch, Selection(invoice_id=invoice_id), transport=transport
    )
    second.jobs.drain()
    _invoke(peer, "review_ledger")
    _pay(peer, "100")
    second.jobs.drain()

    for amount, reason in (
        ("NaN", "Reason"),
        ("Infinity", "Reason"),
        ("1.001", "Reason"),
        ("1", " "),
    ):
        panel.reverse(receipt, Decimal(amount), reason)
    assert not host.jobs.waiting
    panel.reverse(receipt, Decimal("100"), "Synthetic correction")
    host.jobs.drain()
    assert not transport.state.reversals
    assert "invoice changed" in panel._form.status.get()
    assert panel._model.presentation and panel._model.presentation.outstanding == "500.00 DZD"
    panel.reverse(receipt, Decimal("100"), "Synthetic correction")
    host.jobs.drain()
    attempts = [r for r in transport.requests if r.path.endswith("/reversals")]
    assert [r.version for r in attempts] == ['"2"', '"3"']
    assert attempts[0].key != attempts[1].key
    assert [title for title, _ in confirmations].count("Confirm reversal") == 2
    assert len(transport.state.reversals) == 1
    assert panel._model.presentation and panel._model.presentation.outstanding == "600.00 DZD"


def test_reopened_invoice_with_fully_reversed_payment_still_needs_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the hold even when a reversal returned net paid to zero."""
    panel, host, transport, _ = _setup(monkeypatch)
    invoice_id = _issued(panel, host)
    _pay(panel)
    host.jobs.drain()
    receipt = UUID(panel._form.inputs["receipt"].get())
    panel.reverse(receipt, Decimal("400"), "Synthetic correction")
    host.jobs.drain()
    host.sign_out()
    reopened, fresh, _, _ = _setup(
        monkeypatch, Selection(invoice_id=invoice_id), transport=transport
    )
    fresh.jobs.drain()
    assert reopened._model.presentation and reopened._model.presentation.paid == "0.00 DZD"
    assert _enabled(reopened, "review_ledger") and not _enabled(reopened, "pay")
