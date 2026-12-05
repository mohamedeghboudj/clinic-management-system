"""D3 edge tests for billing authorization, rollback and capability failures."""

from __future__ import annotations

from typing import cast
from uuid import UUID

import pytest

from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.domain.shared.errors import (
    ConflictError,
    DependencyUnavailableError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
    PersistenceError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money
from tests.support.billing_fixtures import (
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
    WorkflowPaymentRepository,
    WorkflowSource,
    WorkflowState,
)
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.unit.application.test_billing_workflow import context, policy, principal


def build_workflow(
    state: WorkflowState,
    permissions: tuple[Permission, ...],
    *,
    supports_payment_locking: bool = True,
) -> BillingWorkflowService:
    """Build a deterministic workflow for an edge-case scenario.

    Args:
        state: Mutable synthetic state used by the transaction fake.
        permissions: Explicit billing permissions granted to the principal.
        supports_payment_locking: Whether reversal locking is available.

    Returns:
        A billing workflow bound to synthetic collaborators.
    """
    snapshot = billing_snapshot()
    source = WorkflowSource({item.service_id: item for item in snapshot.service_snapshots})
    return BillingWorkflowService(
        WorkflowFactory(
            state,
            source,
            supports_payment_locking=supports_payment_locking,
        ),
        policy(*permissions),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 130))),
    )


def create_issued_invoice(workflow: BillingWorkflowService, key: int = 600) -> UUID:
    """Create and issue the standard synthetic invoice.

    Args:
        workflow: Billing workflow under test.
        key: Starting command key for draft and issue.

    Returns:
        The issued invoice identifier.
    """
    draft = workflow.draft(
        context(key),
        patient_id=PATIENT_ID,
        consultation_id=CONSULTATION_ID,
        service_ids=SERVICE_IDS,
    )
    workflow.issue(
        context(key + 2),
        invoice_id=draft.resource_id,
        expected_version=0,
        due_on=FIXED_TIME.date(),
    )
    return draft.resource_id


def test_overpayment_and_excessive_reversal_are_rejected() -> None:
    """Financial bounds reject invalid commands without adding ledger effects."""
    state = WorkflowState()
    workflow = build_workflow(
        state,
        (Permission.BILLING_WRITE, Permission.PAYMENT_RECORD, Permission.PAYMENT_REVERSE),
    )
    invoice_id = create_issued_invoice(workflow)

    with pytest.raises(ValidationError):
        workflow.pay(
            context(604),
            invoice_id=invoice_id,
            amount=money("1001"),
            method=PaymentMethod.CASH,
            expected_version=1,
        )
    paid = workflow.pay(
        context(606),
        invoice_id=invoice_id,
        amount=money("400"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )
    with pytest.raises(ValidationError):
        workflow.reverse(
            context(608),
            payment_id=paid.resource_id,
            amount=money("401"),
            reason="Too much",
            expected_version=2,
        )
    assert len(state.payments) == 1
    assert len(state.reversals) == 0


def test_unauthorized_commands_fail_before_receipt_or_business_write() -> None:
    """Deny-by-default authorization prevents billing mutations."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    workflow = BillingWorkflowService(
        WorkflowFactory(
            state,
            WorkflowSource({item.service_id: item for item in snapshot.service_snapshots}),
        ),
        AccessPolicy(grants=()),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 100))),
    )

    with pytest.raises(PermissionDeniedError):
        workflow.draft(
            context(610),
            patient_id=PATIENT_ID,
            consultation_id=CONSULTATION_ID,
            service_ids=SERVICE_IDS,
        )
    assert state.invoices == {}
    assert state.receipts == {}


def test_failed_outbox_staging_rolls_back_business_and_receipt_state() -> None:
    """A failure before commit restores invoice, receipt, audit and outbox state."""
    state = WorkflowState()
    snapshot = billing_snapshot()
    workflow = BillingWorkflowService(
        WorkflowFactory(
            state,
            WorkflowSource({item.service_id: item for item in snapshot.service_snapshots}),
            fail_event=True,
        ),
        policy(Permission.BILLING_WRITE),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 100))),
    )

    with pytest.raises(PersistenceError):
        workflow.draft(
            context(620),
            patient_id=PATIENT_ID,
            consultation_id=CONSULTATION_ID,
            service_ids=SERVICE_IDS,
        )
    assert state.invoices == {}
    assert state.receipts == {}
    assert state.audit == []
    assert state.events == []
    assert state.commits == 0


def test_workflow_rejects_malformed_command_inputs() -> None:
    """Malformed service tuples and money fail before business writes."""
    state = WorkflowState()
    workflow = build_workflow(state, (Permission.BILLING_WRITE, Permission.PAYMENT_RECORD))

    with pytest.raises(ValidationError):
        workflow.draft(
            context(630),
            patient_id=PATIENT_ID,
            consultation_id=CONSULTATION_ID,
            service_ids=(),
        )
    with pytest.raises(ValidationError):
        workflow.pay(
            context(632),
            invoice_id=UUID(int=999),
            amount=cast("Money", "400"),
            method=PaymentMethod.CASH,
            expected_version=0,
        )
    assert state.invoices == {}


def test_missing_invoice_and_stale_versions_are_rejected() -> None:
    """Issue, payment and read paths reject invisible or stale invoice versions."""
    state = WorkflowState()
    workflow = build_workflow(
        state,
        (Permission.BILLING_WRITE, Permission.BILLING_READ, Permission.PAYMENT_RECORD),
    )
    missing = UUID(int=999)

    with pytest.raises(NotFoundError):
        workflow.issue(
            context(650),
            invoice_id=missing,
            expected_version=0,
            due_on=FIXED_TIME.date(),
        )
    with pytest.raises(NotFoundError):
        workflow.balance(principal(), invoice_id=missing)

    invoice_id = create_issued_invoice(workflow, 652)
    with pytest.raises(ValidationError):
        workflow.pay(
            context(6540),
            invoice_id=invoice_id,
            amount=money("100"),
            method=PaymentMethod.CASH,
            expected_version=-1,
        )
    with pytest.raises(InvalidTransitionError):
        workflow.pay(
            context(6560),
            invoice_id=invoice_id,
            amount=money("100"),
            method=PaymentMethod.CASH,
            expected_version=99,
        )


def test_payment_lookup_and_summary_paths_handle_empty_state() -> None:
    """Read projections and payment lookup reject missing resources safely."""
    state = WorkflowState()
    workflow = build_workflow(
        state,
        (Permission.BILLING_WRITE, Permission.BILLING_READ, Permission.PAYMENT_RECORD),
    )
    missing = UUID(int=999)

    with pytest.raises(NotFoundError):
        workflow.summary(principal(), invoice_id=missing)
    with pytest.raises(NotFoundError):
        workflow.issue(
            context(660),
            invoice_id=missing,
            expected_version=0,
            due_on=FIXED_TIME.date(),
        )
    with pytest.raises(NotFoundError):
        workflow.pay(
            context(662),
            invoice_id=missing,
            amount=money("100"),
            method=PaymentMethod.CASH,
            expected_version=0,
        )


def test_fake_repositories_reject_duplicate_rows_and_support_empty_protocol_page() -> None:
    """The test repositories cover duplicate protection and empty paging behavior."""
    state = WorkflowState()
    workflow = build_workflow(state, (Permission.BILLING_WRITE, Permission.PAYMENT_RECORD))
    invoice_id = create_issued_invoice(workflow, 680)
    transaction = WorkflowFactory(
        state,
        WorkflowSource({item.service_id: item for item in billing_snapshot().service_snapshots}),
    )(clinic_id=CLINIC_ID)
    with transaction:
        invoice = transaction.invoices.get(CLINIC_ID, invoice_id)
        assert invoice is not None
        with pytest.raises(ConflictError):
            transaction.invoices.add(invoice)
        assert (
            transaction.invoices.list_for_patient(
                CLINIC_ID,
                PATIENT_ID,
                PageRequest(limit=1),
            ).items
            == ()
        )
        payment = workflow.pay(
            context(6820),
            invoice_id=invoice_id,
            amount=money("100"),
            method=PaymentMethod.CASH,
            expected_version=1,
        )
        payment_value = WorkflowPaymentRepository(state).get(CLINIC_ID, payment.resource_id)
        assert payment_value is not None
        with pytest.raises(ConflictError):
            transaction.payments.add(payment_value)
        reversal = PaymentReversal(
            id=UUID(int=999),
            clinic_id=CLINIC_ID,
            payment_id=payment_value.id,
            amount=money("10"),
            reason="Synthetic",
            reversed_at=FIXED_TIME,
            reversed_by=UUID(int=52),
            idempotency_key=UUID(int=998),
        )
        transaction.payments.add_reversal(reversal)
        with pytest.raises(ConflictError):
            transaction.payments.add_reversal(reversal)


def test_missing_invoice_and_empty_summary_paths_are_rejected() -> None:
    """Issue, payment and summary paths reject missing invoice state."""
    state = WorkflowState()
    workflow = build_workflow(
        state,
        (Permission.BILLING_WRITE, Permission.BILLING_READ, Permission.PAYMENT_RECORD),
    )
    missing = UUID(int=999)

    with pytest.raises(NotFoundError):
        workflow.summary(principal(), invoice_id=missing)
    with pytest.raises(NotFoundError):
        workflow.issue(
            context(660),
            invoice_id=missing,
            expected_version=0,
            due_on=FIXED_TIME.date(),
        )


def test_reversal_requires_payment_lock_capability() -> None:
    """Reversal fails safely when the injected adapter lacks payment locking."""
    state = WorkflowState()
    workflow = build_workflow(
        state,
        (
            Permission.BILLING_WRITE,
            Permission.BILLING_READ,
            Permission.PAYMENT_RECORD,
            Permission.PAYMENT_REVERSE,
        ),
        supports_payment_locking=False,
    )
    invoice_id = create_issued_invoice(workflow, 640)
    paid = workflow.pay(
        context(644),
        invoice_id=invoice_id,
        amount=money("400"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )

    with pytest.raises(DependencyUnavailableError):
        workflow.reverse(
            context(646),
            payment_id=paid.resource_id,
            amount=money("100"),
            reason="Synthetic correction",
            expected_version=2,
        )
    assert state.reversals == {}
