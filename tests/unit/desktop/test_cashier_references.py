"""Exercise versioned invoice and finalized visit references across desktop sessions."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from functools import partial
from tkinter import messagebox
from uuid import UUID, uuid4

import pytest

from clinic_management.desktop.panels._cashier_command import Failure, resolve
from clinic_management.desktop.panels.billing import CashierPanel
from clinic_management.domain.access.enums import Permission, Role
from clinic_management.domain.access.principal import Principal
from tests.support.billing_fixtures import CONSULTATION_ID, PATIENT_ID
from tests.unit.application.test_billing_workflow import principal
from tests.unit.desktop.cashier_references import APPOINTMENT
from tests.unit.desktop.cashier_support import (
    SERVICES,
    VISIT,
    Host,
    Selection,
    Session,
    Transport,
    fake_widgets,
    mount_cashier,
)
from tests.unit.desktop.test_cashier_panel import _enabled, _invoke, _issued, _pay, _setup


def _actor(role: Role) -> Principal:
    """Create distinct synthetic accounts, memberships and staff identities."""
    return replace(
        principal(),
        account_id=uuid4(),
        staff_id=uuid4(),
        membership_id=uuid4(),
        roles=frozenset({role}),
    )


def _open(
    patch: pytest.MonkeyPatch, server: Transport, actor: Principal, selection: Selection
) -> tuple[CashierPanel, Host]:
    """Mount a new authenticated workstation against only the shared synthetic server."""
    host = Host(Session(actor, server.client(actor=actor)), selection)
    panel = mount_cashier(fake_widgets(patch), host)
    host.jobs.drain()
    return panel, host


def test_manager_reverses_across_workstations_and_owner_only_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the deployed role split on separate accounts while preserving the reference case."""
    server = Transport(
        permissions=(Permission.BILLING_READ, Permission.BILLING_WRITE, Permission.PAYMENT_RECORD)
    )
    monkeypatch.setattr(messagebox, "askyesno", lambda *_args, **_opts: True)
    cashier = _actor(Role.SECRETARY)
    first, first_host = _open(monkeypatch, server, cashier, VISIT)
    baseline = _issued(first, first_host)
    _pay(first)
    first_host.jobs.drain()
    first_host.select(VISIT)
    second = _issued(first, first_host)
    _pay(first)
    first_host.jobs.drain()
    receipt = UUID(first._form.inputs["receipt"].get())
    assert not _enabled(first, "reverse")
    first.reverse(receipt, Decimal("100"), "Cashier cannot reverse")
    assert not first_host.jobs.waiting
    first_host.sign_out()

    selection = Selection(invoice_id=second)
    manager, manager_host = _open(monkeypatch, server, _actor(Role.MANAGER), selection)
    owner, owner_host = _open(monkeypatch, server, _actor(Role.OWNER), selection)
    assert _enabled(manager, "reverse") and not _enabled(manager, "pay")
    assert all(not _enabled(owner, action) for action in ("issue", "pay", "reverse"))
    assert (
        manager._form.inputs["receipt"].get() == owner._form.inputs["receipt"].get() == str(receipt)
    )
    owner.pay(Decimal("50"), "CASH")
    owner.reverse(receipt, Decimal("100"), "Owner cannot reverse")
    assert not owner_host.jobs.waiting
    manager.reverse(receipt, Decimal("100"), "Approved correction")
    manager_host.jobs.drain()
    manager.reverse(receipt, Decimal("300.01"), "Exceeds remaining")
    assert not manager_host.jobs.waiting
    fresh, fresh_host = _open(monkeypatch, server, cashier, selection)
    for panel in (manager, fresh):
        assert panel._model.presentation and panel._model.presentation.outstanding == "700.00 DZD"
        assert panel._ledger and panel._ledger.payments[0].remaining == Decimal("300.00")
    assert _enabled(fresh, "review_ledger") and not _enabled(fresh, "reverse")
    fresh_host.select(Selection(invoice_id=baseline))
    fresh_host.jobs.drain()
    assert fresh._model.presentation and fresh._model.presentation.outstanding == "600.00 DZD"
    assert len(server.state.payments) == 2 and len(server.state.reversals) == 1
    assert len(server.state.receipts) == len(server.state.audit) == len(server.state.events) == 7
    assert sum(r.path.endswith("/reversals") for r in server.requests) == 1
    assert (
        next(iter(server.state.reversals.values())).reversed_by
        == manager_host.adapter.session.principal.account_id
    )


def test_owner_cannot_issue_draft_and_foreign_clinic_cannot_read_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce the server flags on a draft and independently check the cross-clinic read."""
    cashier, host, server, _ = _setup(monkeypatch)
    cashier.draft()
    host.jobs.drain()
    invoice = host.current().invoice_id
    assert invoice is not None
    owner, owner_host = _open(
        monkeypatch, server, _actor(Role.OWNER), Selection(invoice_id=invoice)
    )
    assert owner._ledger and not _enabled(owner, "issue")
    owner.issue(date(2027, 1, 20))
    assert not owner_host.jobs.waiting
    outsider = replace(_actor(Role.MANAGER), clinic_id=uuid4())
    denied, foreign = _open(monkeypatch, server, outsider, Selection(invoice_id=invoice))
    assert denied._ledger is None and not denied._form.inputs["receipt"].get()
    assert denied._references is not None
    failures: list[object] = []
    foreign.jobs.submit(
        partial(resolve, partial(denied._references.payments, invoice)),
        failures.append,
        failures.append,
    )
    foreign.jobs.drain()
    assert failures == [Failure.DENIED]
    assert server.references.calls[-1][:2] == (
        outsider.account_id,
        f"/api/v1/invoices/{invoice}/payments",
    )


def _many_payments(panel: CashierPanel, host: Host, server: Transport, invoice: UUID) -> None:
    """Seed two ledger pages through the existing payment command."""
    session = host.adapter.session
    for _ in range(51):
        version = server.state.invoices[invoice].version
        response = server.api.handle(
            "POST",
            f"/api/v1/invoices/{invoice}/payments",
            principal=session.principal,
            headers=session.client.headers()
            | {"Idempotency-Key": str(uuid4()), "If-Match": f'"{version}"'},
            body={"amount": {"amount": "1.00", "currency": "DZD"}, "method": "CASH"},
        )
        assert response.status == 200
    assert panel._ledger and not panel._ledger.payments


def test_ledger_pagination_restarts_on_mixed_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discard the first mixed view and replay pagination with a clean authorized revision."""
    panel, host, server, _ = _setup(monkeypatch)
    invoice = _issued(panel, host)
    _many_payments(panel, host, server, invoice)
    server.references.page_overrides.extend(({}, {"version": 999}))
    manager, second = _open(
        monkeypatch, server, _actor(Role.MANAGER), Selection(invoice_id=invoice)
    )
    queries = [query for _, _, query in server.references.calls[-4:]]
    assert queries[0] == queries[2] == {} and queries[1] == queries[3]
    assert queries[1] == {"after": str(sorted(server.state.payments)[49])}
    ledger = manager._ledger
    assert ledger and len(ledger.payments) == 51
    assert ledger.invoice.version == server.state.invoices[invoice].version
    assert ledger.payments[-1].payment_id == sorted(server.state.payments)[-1]
    assert _enabled(manager, "reverse")
    manager.refresh(None)
    job = second.jobs.waiting.pop()
    late = job.run()
    second.select(Selection())
    late()
    assert manager._ledger is None and not manager._form.inputs["receipt"].get()


@pytest.mark.parametrize("problem", [403, 404, 503, "invalid", "changed", "empty"])
def test_unverified_ledger_cannot_unlock_payment(
    monkeypatch: pytest.MonkeyPatch, problem: int | str
) -> None:
    """Keep writes blocked for unavailable, inconsistent or ambiguous reconciliation evidence."""
    panel, host, server, _ = _setup(monkeypatch)
    invoice = _issued(panel, host)
    _pay(panel)
    host.jobs.drain()
    cases: dict[int | str, dict[str, object] | int] = {
        403: 403,
        404: 404,
        503: 503,
        "invalid": {"can_record": "yes"},
        "changed": {"version": 999},
        "empty": {"items": []},
    }
    server.references.page_overrides.extend(
        (cases[problem], cases[problem]) if problem == "changed" else (cases[problem],)
    )
    opened, new_host = _open(monkeypatch, server, principal(), Selection(invoice_id=invoice))
    assert all(not _enabled(opened, action) for action in ("pay", "reverse", "review_ledger"))
    assert not opened._form.inputs["receipt"].get()
    opened.confirm_ledger_review()
    opened.pay(Decimal("50"), "CASH")
    assert not new_host.jobs.waiting and len(server.state.payments) == 1


def test_blank_cashier_loads_finalized_visit_and_drafts_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Send only approved references and keep draft creation as a separate action."""
    panel, host, server, _ = _setup(monkeypatch, Selection())
    panel._form.inputs["consultation_ref"].set(str(CONSULTATION_ID))
    panel._form.inputs["service_refs"].set(", ".join(map(str, SERVICES)))
    _invoke(panel, "load_visit")
    host.jobs.drain()
    assert host.current() == Selection(
        patient_id=PATIENT_ID,
        appointment_id=APPOINTMENT,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICES,
    )
    assert not server.requests and not server.state.invoices
    _invoke(panel, "draft")
    host.jobs.drain()
    draft = next(r for r in server.requests if r.method == "POST")
    assert draft.body == {
        "patient_id": str(PATIENT_ID),
        "consultation_id": str(CONSULTATION_ID),
        "service_ids": list(map(str, SERVICES)),
    }


def test_invalid_denied_and_late_visit_references_clear_the_prior_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clear an existing visit and never publish an obsolete or unfinalized lookup."""
    panel, host, server, _ = _setup(monkeypatch)
    panel.open_visit(CONSULTATION_ID, (SERVICES[0], SERVICES[0]))
    assert host.current() == Selection() and not host.jobs.waiting
    panel.open_visit(CONSULTATION_ID, SERVICES)
    job = host.jobs.waiting.pop()
    late = job.run()
    server.references.finalized.clear()
    panel.open_visit(CONSULTATION_ID, SERVICES)
    late()
    host.jobs.drain()
    assert host.current() == Selection() and "unavailable" in panel._form.status.get()
    server.references.finalized.add(CONSULTATION_ID)
    owner, other = _open(monkeypatch, server, _actor(Role.OWNER), Selection())
    owner.open_visit(CONSULTATION_ID, SERVICES)
    other.jobs.drain()
    assert other.current() == Selection() and "unavailable" in owner._form.status.get()
    assert not server.state.invoices


@pytest.mark.parametrize("status", [403, 404])
def test_denied_payment_replay_preserves_lost_intent(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A missing receipt followed by replay denial keeps the original pending payment."""
    panel, host, server, _ = _setup(monkeypatch, attempts=2)
    _issued(panel, host)
    server.payment_loss, server.hide_receipts, server.replay_rejection = 503, True, status
    _pay(panel)
    host.jobs.drain()
    assert (
        panel._model.pending_payment_key
        and len(server.state.payments) == 1
        and not _enabled(panel, "pay")
    )
    panel.pay(Decimal("400"), "CASH")
    assert not host.jobs.waiting
    attempts = [item for item in server.requests if item.path.endswith("/payments")]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    server.hide_receipts = False
    panel.recover()
    host.jobs.drain()
    assert panel._pending is None and panel._model.presentation
    assert panel._model.presentation.outstanding == "600.00 DZD"
