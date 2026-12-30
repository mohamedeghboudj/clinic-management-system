"""Deterministic cashier panel, recovery, lifecycle and financial safety scenarios."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from threading import get_ident
from tkinter import messagebox
from typing import cast
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.panels.billing import CashierPanel
from clinic_management.desktop.views.billing import BillingViewState
from clinic_management.domain.access.enums import Role
from tests.support.billing_fixtures import PATIENT_ID, money
from tests.unit.application.test_billing_workflow import principal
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


@pytest.fixture
def patch(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Provide a scoped monkeypatch for the deterministic cashier harness."""
    return monkeypatch


def _setup(
    patch: pytest.MonkeyPatch,
    selection: Selection = VISIT,
    *,
    transport: Transport | None = None,
    attempts: int = 1,
) -> tuple[CashierPanel, Host, Transport, list[tuple[str, str]]]:
    """Mount the real panel using the test-local host and fake HTTP/Tk."""
    transport = transport or Transport()
    confirmations: list[tuple[str, str]] = []

    def confirm(title: str, text: str, **_: object) -> bool:
        """Record a cashier's affirmative modal decision."""
        confirmations.append((title, text))
        return True

    patch.setattr(messagebox, "askyesno", confirm)
    parent = fake_widgets(patch)
    actor = transport.actor or principal()
    host = Host(
        Session(actor, transport.client(clinic_id=actor.clinic_id, attempts=attempts)), selection
    )
    return mount_cashier(parent, host), host, transport, confirmations


def _invoke(panel: CashierPanel, action: str) -> None:
    """Use the mounted widget callback for a cashier action."""
    panel._form.buttons[action].invoke()


def _enabled(panel: CashierPanel, action: str) -> bool:
    """Report whether the headless form enabled the requested action."""
    return not cast("Widget", panel._form.buttons[action]).disabled


def _set(panel: CashierPanel, field: str, value: str) -> None:
    """Enter synthetic form text through the bound variable."""
    panel._form.inputs[field].set(value)


def _issued(panel: CashierPanel, host: Host) -> UUID:
    """Draft and issue via the real panel's button entry points."""
    _invoke(panel, "draft")
    host.jobs.drain()
    _set(panel, "due", DUE)
    _invoke(panel, "issue")
    host.jobs.drain()
    invoice_id = host.current().invoice_id
    assert isinstance(invoice_id, UUID)
    assert panel._model.presentation is not None
    assert panel._model.presentation.status == "ISSUED"
    return invoice_id


def _pay(panel: CashierPanel, amount: str = "400", method: str = "CASH") -> None:
    """Enter a payment and invoke the visible Pay action."""
    _set(panel, "amount", amount)
    _set(panel, "method", method)
    _invoke(panel, "pay")


def _lose_payment(panel: CashierPanel, host: Host, transport: Transport) -> UUID:
    """Commit a payment whose response is dropped before the UI can see it."""
    transport.payment_loss = 0
    _pay(panel)
    assert panel._model.state is BillingViewState.SAVING
    host.jobs.drain()
    assert "may already exist" in panel._form.status.get()
    assert not _enabled(panel, "pay")
    assert panel._pending is not None
    return panel._pending.key


def _reconciled(panel: CashierPanel) -> None:
    """Verify the original command is resolved before another payment can be entered."""
    assert panel._pending is None and _enabled(panel, "pay")
    assert panel._model.presentation and panel._model.presentation.outstanding == "600.00 DZD"


def test_empty_mount_and_invalid_visit_references(patch: pytest.MonkeyPatch) -> None:
    """Empty, invalid and mismatched selections cannot silently create invoices."""
    panel, host, transport, _ = _setup(patch, Selection())
    assert "Select a visit" in panel._form.status.get()
    assert transport.requests == []
    _invoke(panel, "draft")
    assert "distinct service references" in panel._form.status.get()
    for selection in (
        replace(VISIT, patient_id=UUID(int=0)),
        replace(VISIT, service_ids=(SERVICES[0], SERVICES[0])),
        replace(VISIT, service_ids=()),
    ):
        host.select(selection)
        _invoke(panel, "draft")
    _set(panel, "invoice", "invalid reference")
    _invoke(panel, "open")
    assert "valid invoice reference" in panel._form.status.get()
    assert transport.requests == []
    host.select(replace(VISIT, consultation_id=UUID(int=999)))
    _invoke(panel, "draft")
    host.jobs.drain()
    assert not transport.state.invoices
    assert "unavailable" in panel._form.status.get()


def test_draft_issue_and_exact_partial_payment(patch: pytest.MonkeyPatch) -> None:
    """Use observed versions and fresh keys for draft, issue and one 400 DZD payment."""
    panel, host, transport, confirmations = _setup(patch)
    invoice_id = _issued(panel, host)
    presentation = panel._model.presentation
    assert presentation is not None
    assert (presentation.patient_id, presentation.due_on) == (str(PATIENT_ID), DUE)
    assert presentation.number and presentation.total == "1,000.00 DZD"
    assert presentation.settlement == "UNPAID"
    _pay(panel, "400,00", "CARD")
    _invoke(panel, "pay")
    panel.pay(Decimal("450.00"), "CASH")
    assert not _enabled(panel, "pay")
    assert len(host.jobs.waiting) == 1
    host.jobs.drain()
    assert confirmations == [
        ("Confirm issue", f"Issue this 1,000.00 DZD invoice due {DUE}?"),
        ("Confirm payment", "Record a payment of 400.00 DZD?"),
    ]
    assert len(transport.state.payments) == 1
    current = panel._model.presentation
    assert current is not None
    assert (current.paid, current.outstanding, current.settlement) == (
        "400.00 DZD",
        "600.00 DZD",
        "PARTIAL",
    )
    posts = [request for request in transport.requests if request.method == "POST"]
    assert len({post.key for post in posts}) == len(posts) == 3
    assert posts[1].version == f'"{presentation.version - 1}"'
    assert posts[-1].version == f'"{presentation.version}"'
    assert posts[-1].path == f"/api/v1/invoices/{invoice_id}/payments"
    assert posts[-1].body == {"amount": {"amount": "400.00", "currency": "DZD"}, "method": "CARD"}
    assert get_ident() not in transport.worker_threads
    assert panel._form.inputs["amount"].get() == ""


def test_snapshot_survives_catalogue_repricing(patch: pytest.MonkeyPatch) -> None:
    """A server-side price change affects a new draft and preserves the original lines."""
    panel, host, transport, _ = _setup(patch)
    original = _issued(panel, host)
    lines = transport.state.invoices[original].lines()
    assert tuple(line.unit_price for line in lines) == (money("700"), money("300"))
    transport.catalogue.prices[SERVICES[0]] = "950.00"
    panel.refresh(None)
    host.jobs.drain()
    assert panel._model.presentation and panel._model.presentation.total == "1,000.00 DZD"
    assert transport.state.invoices[original].lines() == lines
    host.select(VISIT)
    assert _issued(panel, host) != original
    assert panel._model.presentation and panel._model.presentation.total == "1,250.00 DZD"


def test_lost_payment_recovers_original_receipt_and_reloads(patch: pytest.MonkeyPatch) -> None:
    """Recover the committed payment with status, summary and balance reads only."""
    panel, host, transport, _ = _setup(patch)
    invoice_id = _issued(panel, host)
    key = _lose_payment(panel, host, transport)
    assert panel._pending and panel._pending.amount == "400.00"
    original = next(
        row.receipt for row in transport.state.receipts.values() if row.receipt.key == key
    )
    assert (
        len(transport.state.payments),
        len(transport.state.audit),
        len(transport.state.events),
    ) == (
        1,
        3,
        3,
    )
    start = len(transport.requests)
    _invoke(panel, "recover")
    host.jobs.drain()
    assert [request.path for request in transport.requests[start:]] == [
        f"/api/v1/commands/{key}",
        f"/api/v1/invoices/{invoice_id}",
        f"/api/v1/invoices/{invoice_id}/balance",
    ]
    assert panel._form.inputs["receipt"].get() == str(original.resource_id)
    _reconciled(panel)
    assert len(transport.state.payments) == 1


def test_unknown_keeps_pay_disabled_after_exhaustion_and_selection_change(
    patch: pytest.MonkeyPatch,
) -> None:
    """Keep the original key across navigation, failed lookup and attempted new payloads."""
    panel, host, transport, _ = _setup(patch)
    invoice_id = _issued(panel, host)
    initial = host.current()
    key = _lose_payment(panel, host, transport)
    transport.hide_receipts = True
    _invoke(panel, "recover")
    host.jobs.drain()
    assert [request.path for request in transport.requests[-3:]] == [f"/api/v1/commands/{key}"] * 3
    assert panel._model.state is BillingViewState.RECOVERING
    assert not _enabled(panel, "pay")
    host.select(VISIT)
    assert not _enabled(panel, "draft")
    assert "original invoice or visit" in panel._form.status.get()
    host.select(initial)
    host.jobs.drain()
    panel.pay(Decimal("500"), "CARD")
    assert panel._pending and panel._pending.key == key
    assert panel._pending.amount == "400.00"
    original = next(request for request in transport.requests if request.key == str(key))
    assert original.path.endswith(f"{invoice_id}/payments")
    assert (
        transport.api.handle(
            "POST",
            original.path,
            principal=transport.actor,
            headers=transport.client().headers()
            | {
                "Idempotency-Key": str(key),
                "If-Match": str(original.version),
            },
            body={"amount": {"amount": "500.00", "currency": "DZD"}, "method": "CARD"},
        ).status
        == 409
    )
    assert len(transport.state.payments) == 1
    transport.hide_receipts = False
    panel.refresh(None)
    host.jobs.drain()
    _reconciled(panel)


@pytest.mark.parametrize("wrong_receipt", [False, True])
def test_reconciliation_requires_matching_receipt_and_authorized_balance(
    patch: pytest.MonkeyPatch, wrong_receipt: bool
) -> None:
    """A bad receipt or balance outage cannot unlock another payment."""
    panel, host, transport, _ = _setup(patch)
    _issued(panel, host)
    key = _lose_payment(panel, host, transport)
    transport.offline_balance = not wrong_receipt
    transport.bad_receipt = "BillingWorkflow.issue" if wrong_receipt else None
    _invoke(panel, "recover")
    host.jobs.drain()
    assert panel._pending and panel._pending.key == key and not _enabled(panel, "pay")
    transport.offline_balance = False
    transport.bad_receipt = None
    _invoke(panel, "recover")
    host.jobs.drain()
    _reconciled(panel)
    assert len(transport.state.payments) == 1


def test_gateway_failure_and_lookup_resume_same_key(patch: pytest.MonkeyPatch) -> None:
    """A post-commit 502 followed by a hidden receipt replays the identical command."""
    panel, host, transport, _ = _setup(patch, attempts=2)
    _issued(panel, host)
    transport.payment_loss = 502
    transport.hide_receipts = True
    _pay(panel, "400.00", "BANK_TRANSFER")
    host.jobs.drain()
    payments = [request for request in transport.requests if request.path.endswith("/payments")]
    assert len(payments) == 2 and payments[0] == payments[1]
    assert len(transport.state.payments) == 1
    assert panel._model.presentation and panel._model.presentation.outstanding == "600.00 DZD"


def test_excess_and_invalid_money_do_not_change_ledger(patch: pytest.MonkeyPatch) -> None:
    """Validate local syntax and let the server reject overpayment authoritatively."""
    panel, host, transport, _ = _setup(patch)
    _issued(panel, host)
    for invalid in ("Infinity", "1.002", "1e2", "0.00"):
        _pay(panel, invalid)
    panel.pay(Decimal("NaN"), "CASH")
    panel.pay(Decimal("1.00"), "UNSUPPORTED")
    assert not host.jobs.waiting
    assert "positive DZD" in panel._form.status.get()
    _pay(panel, "1000.01")
    host.jobs.drain()
    assert "rejected" in panel._form.status.get()
    assert _enabled(panel, "pay") and panel._pending is None
    assert not transport.state.payments and len(transport.state.receipts) == 2
    assert panel._model.presentation and panel._model.presentation.outstanding == "1,000.00 DZD"


def test_denied_payment_and_cross_clinic_read_clear_details(patch: pytest.MonkeyPatch) -> None:
    """A denied cashier write or out-of-clinic invoice cannot retain private projections."""
    transport = Transport()
    panel, host, _, _ = _setup(patch, transport=transport)
    invoice_id = _issued(panel, host)
    transport.actor = replace(principal(), roles=frozenset({Role.OWNER}))
    _pay(panel)
    host.jobs.drain()
    assert "unavailable" in panel._form.status.get()
    assert panel._model.presentation is None and not _enabled(panel, "pay")
    assert panel._form.inputs["amount"].get() == ""
    assert not transport.state.payments
    transport.actor = replace(principal(), clinic_id=UUID(int=855))
    other, second, _, _ = _setup(patch, Selection(invoice_id=invoice_id), transport=transport)
    second.jobs.drain()
    assert "unavailable" in other._form.status.get() and other._model.presentation is None


def test_conflict_refreshes_before_an_explicit_new_payment(patch: pytest.MonkeyPatch) -> None:
    """Two authorized panels see the current balance without silently retrying a stale write."""
    panel, host, transport, _ = _setup(patch)
    _issued(panel, host)
    peer, peer_host, _, _ = _setup(patch, host.current(), transport=transport)
    peer_host.jobs.drain()
    _pay(peer)
    peer_host.jobs.drain()
    _pay(panel, "100.00")
    host.jobs.drain()
    assert "invoice changed" in panel._form.status.get()
    assert panel._form.inputs["amount"].get() == "100.00"
    assert len(transport.state.payments) == 1
    assert panel._model.presentation and panel._model.presentation.outstanding == "600.00 DZD"
    assert not _enabled(panel, "pay")
    _invoke(panel, "review_ledger")
    _pay(panel, "100.00")
    host.jobs.drain()
    peer.refresh(None)
    peer_host.jobs.drain()
    assert len(transport.state.payments) == 2
    assert peer._model.presentation and peer._model.presentation.outstanding == "500.00 DZD"


def test_reversal_is_separate_confirmed_and_bounded(patch: pytest.MonkeyPatch) -> None:
    """Reverse 100 DZD on a separate invoice and reject an excess reversal."""
    panel, host, transport, confirmations = _setup(patch)
    primary = _issued(panel, host)
    _pay(panel)
    host.jobs.drain()
    primary_receipt = panel._form.inputs["receipt"].get()
    host.select(VISIT)
    second = _issued(panel, host)
    _pay(panel)
    host.jobs.drain()
    panel.reverse(UUID(primary_receipt), Decimal("100"), "Synthetic reason")
    assert not host.jobs.waiting
    _set(panel, "reversal", "100")
    _set(panel, "reason", "  Synthetic reason  ")
    _invoke(panel, "reverse")
    host.jobs.drain()
    receipt = panel._form.inputs["receipt"].get()
    assert confirmations[-1] == (
        "Confirm reversal",
        f"Reverse 100.00 DZD?\n\nReceipt {receipt}\nReason: Synthetic reason",
    )
    reversal_request = next(r for r in transport.requests if r.path.endswith("/reversals"))
    assert reversal_request.body == {
        "amount": {"amount": "100.00", "currency": "DZD"},
        "reason": "Synthetic reason",
    }
    _set(panel, "reversal", "300.01")
    _set(panel, "reason", "Synthetic correction")
    _invoke(panel, "reverse")
    host.jobs.drain()
    assert len(transport.state.reversals) == 1 and second != primary
    assert "rejected" in panel._form.status.get()
    assert panel._model.presentation and panel._model.presentation.outstanding == "700.00 DZD"
    host.select(Selection(invoice_id=primary))
    host.jobs.drain()
    assert panel._model.presentation and panel._model.presentation.outstanding == "600.00 DZD"


def test_rollback_does_not_render_success(patch: pytest.MonkeyPatch) -> None:
    """A failure during outbox staging rolls back the write and leaves outcome unknown."""
    panel, host, transport, _ = _setup(patch)
    _issued(panel, host)
    transport.transactions.fail_event = True
    _pay(panel)
    host.jobs.drain()
    _invoke(panel, "recover")
    host.jobs.drain()
    assert not transport.state.payments and len(transport.state.receipts) == 2
    assert (len(transport.state.audit), len(transport.state.events)) == (2, 2)
    assert "unknown" in panel._form.status.get() and not _enabled(panel, "pay")


@pytest.mark.parametrize("change", ["selection", "clinic", "epoch", "sign-out"])
def test_stale_callbacks_and_idempotent_close(patch: pytest.MonkeyPatch, change: str) -> None:
    """Deliberately deliver a stale result after the selected job was invalidated."""
    panel, host, transport, _ = _setup(patch)
    invoice_id = _issued(panel, host)
    panel.refresh(None)
    job = host.jobs.waiting.pop()
    late: Callable[[], None] = job.run()
    frame = cast("Widget", panel._form.frame)
    if change == "selection":
        host.select(VISIT)
        host.select(Selection(invoice_id=invoice_id))
    elif change == "sign-out":
        host.sign_out()
    elif change == "clinic":
        host.adapter.session = replace(
            host.adapter.session, principal=replace(principal(), clinic_id=UUID(int=876))
        )
    else:
        host.adapter.session = replace(host.adapter.session, epoch=2)
    late()
    assert job.cancelled or change in {"clinic", "epoch"}
    assert panel._model.presentation is None
    panel.close()
    panel.close()
    late()
    assert frame.destroyed == 1
    assert not transport.state.payments


def test_signout_during_payment_and_expired_auth(patch: pytest.MonkeyPatch) -> None:
    """An old committed payment cannot publish UI state to the signed-out session."""
    panel, host, transport, _ = _setup(patch)
    invoice_id = _issued(panel, host)
    _pay(panel)
    job = host.jobs.waiting.pop()
    late = job.run()
    host.sign_out()
    late()
    assert job.cancelled and panel._pending is None
    assert panel._model.presentation is None and len(transport.state.payments) == 1
    expired, other, _, _ = _setup(patch, Selection(invoice_id=invoice_id), transport=transport)
    transport.actor = None
    other.jobs.drain()
    assert other.expirations == 1 and other.signed_out
    assert expired._model.presentation is None


def test_reconnect_and_relevant_hints_coalesce_reads(patch: pytest.MonkeyPatch) -> None:
    """Ignore foreign hints and refetch once more for overlapping authorized changes."""
    panel, host, transport, _ = _setup(patch)
    invoice_id = _issued(panel, host)
    hint = ChangeHint(
        event_id=uuid4(), event_type="INVOICE_ISSUED", entity_id=invoice_id, entity_version=10
    )
    panel.refresh(replace(hint, event_type="PATIENT_UPDATED"))
    panel.refresh(replace(hint, entity_id=uuid4()))
    assert not host.jobs.waiting
    before = len(transport.requests)
    panel.refresh(None)
    panel.refresh(hint)
    panel.refresh(replace(hint, event_type="PAYMENT_RECORDED", entity_id=uuid4()))
    assert len(host.jobs.waiting) == 1
    host.jobs.drain()
    assert len(transport.requests) - before == 4
    assert panel._model.presentation and panel._model.presentation.total == "1,000.00 DZD"
