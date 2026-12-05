"""Focused D3 tests for billing commands, replay and atomic effects."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from clinic_management.application.billing.platform import (
    canonical_digest,
    require_platform_receipt_code,
    transaction_factory,
)
from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.contracts.visit import CommandContext
from clinic_management.application.ports.visit_transaction import VisitTransaction
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.enums import InvoiceStatus, PaymentMethod, SettlementStatus
from clinic_management.domain.shared.errors import (
    ConflictError,
)
from tests.support.billing_fixtures import (
    CASHIER_ID,
    CLINIC_ID,
    CONSULTATION_ID,
    FIXED_TIME,
    PATIENT_ID,
    SERVICE_IDS,
    billing_snapshot,
    money,
)
from tests.support.billing_workflow import (
    WorkflowFactory,
    WorkflowReceiptRepository,
    WorkflowSource,
    WorkflowState,
)
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator

ACCOUNT_ID = CASHIER_ID
MEMBERSHIP_ID = UUID(int=51)
INVOICE_ID = UUID(int=80)


def principal() -> Principal:
    """Create a synthetic cashier principal for workflow tests."""
    return Principal(
        account_id=ACCOUNT_ID,
        clinic_id=CLINIC_ID,
        membership_id=MEMBERSHIP_ID,
        staff_id=UUID(int=52),
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )


def policy(*permissions: Permission) -> AccessPolicy:
    """Create explicit clinic-scoped grants for the selected billing actions."""
    return AccessPolicy(
        grants=tuple(
            RoleGrant(
                role=Role.SECRETARY,
                permission=item,
                scope=AccessScope.CLINIC,
                fields=frozenset(),
            )
            for item in permissions
        )
    )


def service() -> BillingWorkflowService:
    """Build a workflow with deterministic state, clock and identifiers."""
    state = WorkflowState()
    source_fixture = billing_snapshot()
    source = WorkflowSource({item.service_id: item for item in source_fixture.service_snapshots})
    factory = WorkflowFactory(state, source)
    identifiers = SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 100)))
    return BillingWorkflowService(
        factory,
        policy(
            Permission.BILLING_WRITE,
            Permission.BILLING_READ,
            Permission.PAYMENT_RECORD,
            Permission.PAYMENT_REVERSE,
        ),
        FrozenClock(current=FIXED_TIME),
        identifiers,
    )


def context(key: int = 500) -> CommandContext:
    """Build a command context with a deterministic key and correlation ID."""
    return CommandContext(
        principal=principal(),
        key=UUID(int=key),
        correlation_id=UUID(int=key + 1),
    )


def test_platform_bridges_cover_digest_conflicts_and_transaction_factory() -> None:
    """Platform helpers preserve canonical digests and keyword transaction ports."""
    target = UUID(int=80)
    body: dict[str, object] = {"amount": "400.00"}
    expected = digest_factory("BillingWorkflow.pay", str(target), 1, body)
    assert canonical_digest(digest_factory, "BillingWorkflow.pay", target, 1, body) == expected
    legacy = ConflictError(code="IDEMPOTENCY_KEY_REUSED", message_key="old.conflict")
    normalized = require_platform_receipt_code(legacy)
    assert normalized.code == "COMMAND_CONFLICT"
    current = ConflictError(code="COMMAND_CONFLICT", message_key="command.key.conflict")
    assert require_platform_receipt_code(current) is current
    calls: list[UUID] = []

    def make_transaction(clinic_id: UUID) -> object:
        """Record the positional transaction factory invocation."""
        calls.append(clinic_id)
        return object()

    factory = transaction_factory(cast("Callable[[UUID], VisitTransaction]", make_transaction))
    result = factory(clinic_id=CLINIC_ID)
    assert result is not None
    assert calls == [CLINIC_ID]


def digest_factory(
    operation: str, target: str, version: int | None, body: dict[str, object]
) -> bytes:
    """Provide a deterministic digest factory for platform bridge coverage."""
    from clinic_management.application.contracts.commands import command_digest

    return command_digest(operation, target, version, body)


def test_draft_and_issue_stage_snapshot_and_effects() -> None:
    """Draft and issue preserve snapshots, number the invoice and stage effects."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    workflow = BillingWorkflowService(
        WorkflowFactory(
            state,
            WorkflowSource({item.service_id: item for item in snapshot.service_snapshots}),
        ),
        policy(Permission.BILLING_WRITE),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 100))),
    )

    draft_receipt = workflow.draft(
        context(),
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )
    issue_receipt = workflow.issue(
        context(502),
        invoice_id=draft_receipt.resource_id,
        expected_version=0,
        due_on=FIXED_TIME.date(),
    )

    invoice = state.invoices[draft_receipt.resource_id]
    assert invoice.status == InvoiceStatus.ISSUED
    assert invoice.number == "INV-2026-0000001"
    assert invoice.total().amount == Decimal("1000.00")
    assert issue_receipt.resource_version == 1
    assert [event.event_type for event in state.events] == [
        "INVOICE_DRAFTED",
        "INVOICE_ISSUED",
    ]
    assert len(state.audit) == 2


def test_draft_replay_returns_same_receipt() -> None:
    """An identical draft replay returns its stored receipt without another invoice."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    workflow = BillingWorkflowService(
        WorkflowFactory(
            state,
            WorkflowSource({item.service_id: item for item in snapshot.service_snapshots}),
        ),
        policy(Permission.BILLING_WRITE),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 100))),
    )
    command = context(506)
    first = workflow.draft(
        command,
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )
    replay = workflow.draft(
        command,
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )

    assert replay == first
    assert len(state.invoices) == 1


def test_payment_replay_returns_same_receipt_and_one_effect() -> None:
    """An identical authorized payment replay does not duplicate financial effects."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    source = WorkflowSource({item.service_id: item for item in snapshot.service_snapshots})
    factory = WorkflowFactory(state, source)
    workflow = BillingWorkflowService(
        factory,
        policy(Permission.BILLING_WRITE, Permission.PAYMENT_RECORD),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 110))),
    )
    draft = workflow.draft(
        context(510),
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )
    workflow.issue(
        context(512),
        invoice_id=draft.resource_id,
        expected_version=0,
        due_on=FIXED_TIME.date(),
    )
    payment_context = context(514)
    first = workflow.pay(
        payment_context,
        invoice_id=draft.resource_id,
        amount=money("400"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )
    replay = workflow.pay(
        payment_context,
        invoice_id=draft.resource_id,
        amount=money("400"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )

    assert replay == first
    assert len(state.payments) == 1
    assert len(state.audit) == 3
    assert len(state.events) == 3
    assert state.invoices[draft.resource_id].version == 2


def test_issue_and_payment_replay_return_same_receipts() -> None:
    """Identical issue and payment retries return the original receipts."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    workflow = BillingWorkflowService(
        WorkflowFactory(
            state,
            WorkflowSource({item.service_id: item for item in snapshot.service_snapshots}),
        ),
        policy(Permission.BILLING_WRITE, Permission.PAYMENT_RECORD),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 110))),
    )
    draft = workflow.draft(
        context(516),
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )
    issue_context = context(518)
    first_issue = workflow.issue(
        issue_context,
        invoice_id=draft.resource_id,
        expected_version=0,
        due_on=FIXED_TIME.date(),
    )
    replay_issue = workflow.issue(
        issue_context,
        invoice_id=draft.resource_id,
        expected_version=0,
        due_on=FIXED_TIME.date(),
    )
    payment_context = context(519)
    first_payment = workflow.pay(
        payment_context,
        invoice_id=draft.resource_id,
        amount=money("100"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )
    replay_payment = workflow.pay(
        payment_context,
        invoice_id=draft.resource_id,
        amount=money("100"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )

    assert replay_issue == first_issue
    assert replay_payment == first_payment
    assert len(state.payments) == 1


def test_changed_payload_same_key_is_rejected_before_business_write() -> None:
    """Reusing a key with a changed amount is a conflict and keeps one payment."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    source = WorkflowSource({item.service_id: item for item in snapshot.service_snapshots})
    workflow = BillingWorkflowService(
        WorkflowFactory(state, source),
        policy(Permission.BILLING_WRITE, Permission.PAYMENT_RECORD),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 110))),
    )
    draft = workflow.draft(
        context(520),
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )
    workflow.issue(
        context(522),
        invoice_id=draft.resource_id,
        expected_version=0,
        due_on=FIXED_TIME.date(),
    )
    payment_context = context(524)
    workflow.pay(
        payment_context,
        invoice_id=draft.resource_id,
        amount=money("400"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )

    with pytest.raises(ConflictError):
        workflow.pay(
            payment_context,
            invoice_id=draft.resource_id,
            amount=money("401"),
            method=PaymentMethod.CASH,
            expected_version=1,
        )
    assert len(state.payments) == 1


def test_payment_balance_and_reversal_advance_invoice_version() -> None:
    """Partial payment leaves 600 due and a valid reversal advances the version."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    source = WorkflowSource({item.service_id: item for item in snapshot.service_snapshots})
    workflow = BillingWorkflowService(
        WorkflowFactory(state, source),
        policy(
            Permission.BILLING_WRITE,
            Permission.BILLING_READ,
            Permission.PAYMENT_RECORD,
            Permission.PAYMENT_REVERSE,
        ),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 120))),
    )
    draft = workflow.draft(
        context(530),
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )
    workflow.issue(
        context(532),
        invoice_id=draft.resource_id,
        expected_version=0,
        due_on=FIXED_TIME.date(),
    )
    paid = workflow.pay(
        context(534),
        invoice_id=draft.resource_id,
        amount=money("400"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )
    balance = workflow.balance(principal(), invoice_id=draft.resource_id)
    reversed_receipt = workflow.reverse(
        context(536),
        payment_id=paid.resource_id,
        amount=money("100"),
        reason="Synthetic correction",
        expected_version=2,
    )
    after = workflow.balance(principal(), invoice_id=draft.resource_id)

    assert balance.outstanding.amount == Decimal("600.00")
    assert balance.settlement == SettlementStatus.PARTIAL
    assert reversed_receipt.resource_version == 3
    assert after.net_paid.amount == Decimal("300.00")
    assert after.outstanding.amount == Decimal("700.00")
    assert state.lock_sequence[-2:] == ["invoice", "payment"]


def test_draft_normalizes_legacy_receipt_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    """A legacy receipt port rejects changed payload through the production workflow."""
    workflow = service()
    args = context()
    first = workflow.draft(
        args,
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )

    def legacy(*_args: object, **_kwargs: object) -> None:
        """Model the historical receipt adapter rejecting the changed digest."""
        raise ConflictError(code="IDEMPOTENCY_KEY_REUSED", message_key="old.conflict")

    with monkeypatch.context() as patch:
        patch.setattr(WorkflowReceiptRepository, "lock_and_find", legacy)
        with pytest.raises(ConflictError) as rejected:
            workflow.draft(
                args,
                patient_id=PATIENT_ID,
                consultation_id=CONSULTATION_ID,
                service_ids=tuple(reversed(SERVICE_IDS)),
            )
        assert rejected.value.code == "COMMAND_CONFLICT"
    assert (
        workflow.draft(
            args,
            patient_id=PATIENT_ID,
            consultation_id=CONSULTATION_ID,
            service_ids=SERVICE_IDS,
        )
        == first
    )
