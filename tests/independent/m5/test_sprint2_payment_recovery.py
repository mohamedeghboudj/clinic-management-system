"""Independent Sprint 2 acceptance checks for billing commands and payment recovery."""

from dataclasses import replace
from uuid import UUID

import pytest

from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    PersistenceError,
)
from tests.support.billing_fixtures import (
    CLINIC_ID,
    FIXED_TIME,
    billing_snapshot,
    issued_invoice,
    money,
)
from tests.support.billing_workflow import WorkflowFactory, WorkflowSource, WorkflowState
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator


@pytest.fixture
def ledger() -> tuple[BillingWorkflowService, WorkflowFactory, UUID, int]:
    """Start each scenario with its own issued invoice for 1,000 DZD."""
    invoice = issued_invoice()
    factory = WorkflowFactory(WorkflowState(invoices={invoice.id: invoice}), WorkflowSource({}))
    permissions = (
        Permission.PAYMENT_RECORD,
        Permission.PAYMENT_REVERSE,
        Permission.BILLING_READ,
        Permission.BILLING_WRITE,
    )
    policy = AccessPolicy(
        grants=tuple(
            RoleGrant(
                role=Role.SECRETARY, permission=p, scope=AccessScope.CLINIC, fields=frozenset()
            )
            for p in permissions
        )
    )
    workflow = BillingWorkflowService(
        factory,
        policy,
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=i) for i in range(1000, 1050))),
    )
    return workflow, factory, invoice.id, invoice.version


type Ledger = tuple[BillingWorkflowService, WorkflowFactory, UUID, int]


def command(key: int, *, actor: int = 810) -> CommandContext:
    """Create a synthetic cashier command with an actor-specific membership."""
    principal = Principal(
        account_id=UUID(int=actor),
        clinic_id=CLINIC_ID,
        membership_id=UUID(int=actor + 10),
        staff_id=UUID(int=actor + 20),
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    return CommandContext(principal=principal, key=UUID(int=key), correlation_id=UUID(int=key + 1))


def pay(
    workflow: BillingWorkflowService,
    ctx: CommandContext,
    invoice: UUID,
    version: int,
    amount: str = "400.00",
) -> CommandReceipt:
    """Submit a cash payment using the displayed invoice version."""
    return workflow.pay(
        ctx,
        invoice_id=invoice,
        method=PaymentMethod.CASH,
        amount=money(amount),
        expected_version=version,
    )


def test_lost_response_and_actor_scoped_key(ledger: Ledger) -> None:
    """Replay once after response loss, then allow another cashier to use the same UUID."""
    workflow, factory, invoice, version = ledger
    first = command(900)
    receipt = pay(workflow, first, invoice, version)
    retry = replace(first, correlation_id=UUID(int=999))
    assert pay(workflow, retry, invoice, version) == receipt
    assert workflow.balance(first.principal, invoice_id=invoice).outstanding == money("600")
    with pytest.raises(ConflictError) as changed:
        pay(workflow, retry, invoice, version, "401")
    assert changed.value.code == "COMMAND_CONFLICT"
    other = command(900, actor=811)
    second = pay(workflow, other, invoice, receipt.resource_version, "100")
    assert receipt.resource_id != second.resource_id
    assert workflow.balance(other.principal, invoice_id=invoice).outstanding == money("500")
    state = factory.state
    assert len(state.payments) == len(state.receipts) == len(state.events) == len(state.audit) == 2


def test_issued_invoice_preserves_original_catalogue_prices(ledger: Ledger) -> None:
    """Changing the catalogue between drafting and issuance preserves the quoted price."""
    workflow, factory, _, _ = ledger
    visit = billing_snapshot()
    items = {item.service_id: item for item in visit.service_snapshots}
    factory.source = WorkflowSource(items)
    ctx = command(920)
    draft = workflow.draft(
        ctx,
        patient_id=visit.patient_id,
        consultation_id=visit.consultation_id,
        service_ids=tuple(items),
    )
    factory.source = WorkflowSource(
        {key: replace(item, unit_price=money("2000")) for key, item in items.items()}
    )
    workflow.issue(
        command(921),
        invoice_id=draft.resource_id,
        expected_version=draft.resource_version,
        due_on=FIXED_TIME.date(),
    )
    assert workflow.summary(ctx.principal, invoice_id=draft.resource_id).total == money("1000")


def test_rollback_then_retry_and_replay_reversal(ledger: Ledger) -> None:
    """A staging failure rolls everything back; retry and reversal each commit exactly once."""
    workflow, factory, invoice, version = ledger
    ctx = command(901)
    factory.fail_event = True
    with pytest.raises(PersistenceError):
        pay(workflow, ctx, invoice, version)
    state = factory.state
    assert not (state.payments or state.receipts or state.events or state.audit)
    assert workflow.summary(ctx.principal, invoice_id=invoice).version == version
    assert workflow.balance(ctx.principal, invoice_id=invoice).outstanding == money("1000")
    factory.fail_event = False
    payment = pay(workflow, ctx, invoice, version)
    undo = command(903)
    for _ in range(2):
        reversal = workflow.reverse(
            undo,
            payment_id=payment.resource_id,
            amount=money("150"),
            reason="Correction",
            expected_version=payment.resource_version,
        )
        assert reversal.resource_version == version + 2
    assert workflow.balance(ctx.principal, invoice_id=invoice).outstanding == money("750")
    assert len(state.reversals) == len(state.payments) == 1
    assert len(state.receipts) == len(state.audit) == len(state.events) == 2


def test_stale_cashier_gets_typed_concurrency_error(ledger: Ledger) -> None:
    """A second cashier can distinguish a stale invoice from an invalid lifecycle transition."""
    workflow, factory, invoice, version = ledger
    pay(workflow, command(910), invoice, version)
    second = command(911, actor=811)
    with pytest.raises(ConcurrencyError) as stale:
        pay(workflow, second, invoice, version, "100")
    assert stale.value.code == "STALE_VERSION"
    assert workflow.balance(second.principal, invoice_id=invoice).outstanding == money("600")
    assert len(factory.state.payments) == len(factory.state.receipts) == 1
