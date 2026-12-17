"""Focused integration tests for finalized clinical snapshots and billing invoices."""

from __future__ import annotations

from decimal import Decimal
from typing import cast
from unittest.mock import Mock
from uuid import UUID

import pytest

from clinic_management.application.billing.visibility import BillingVisibility
from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.visit import CommandContext
from clinic_management.application.ports.visit_transaction import TransactionFactory
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.shared.errors import InvalidTransitionError, NotFoundError
from clinic_management.domain.shared.money import Money
from tests.independent.m4.clinical_fixtures import (
    ACTIVE_SERVICE_ID,
    CLINIC_ID,
    DRAFT_CONSULTATION_ID,
    FINAL_CONSULTATION_ID,
    FIXED_AT,
    PATIENT_ID,
    billable_visit_fixture,
)
from tests.support.billing_fixtures import issued_invoice, payment
from tests.support.billing_workflow import WorkflowFactory, WorkflowState
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.store import MemoryStore


def _cashier() -> Principal:
    """Build a synthetic clinic cashier with billing permissions."""
    return Principal(
        account_id=UUID(int=800),
        clinic_id=CLINIC_ID,
        membership_id=UUID(int=801),
        staff_id=None,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )


def _billing_policy() -> AccessPolicy:
    """Build explicit clinic grants for the billing integration scenario."""
    return AccessPolicy(
        grants=tuple(
            RoleGrant(
                role=Role.SECRETARY,
                permission=permission,
                scope=AccessScope.CLINIC,
                fields=frozenset(),
            )
            for permission in (
                Permission.BILLING_WRITE,
                Permission.BILLING_READ,
                Permission.PAYMENT_RECORD,
            )
        )
    )


def _context() -> CommandContext:
    """Build a deterministic billing command context."""
    return CommandContext(principal=_cashier(), key=UUID(int=802), correlation_id=UUID(int=803))


def test_finalized_clinical_snapshot_becomes_immutable_billing_line() -> None:
    """A finalized M4 source supplies the exact 1,000 DZD invoice total."""
    _, catalog, source = billable_visit_fixture()
    state = WorkflowState()
    workflow = BillingWorkflowService(
        WorkflowFactory(state, source),
        _billing_policy(),
        FrozenClock(current=FIXED_AT),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(900, 920))),
    )

    receipt = workflow.draft(
        _context(),
        patient_id=PATIENT_ID,
        consultation_id=FINAL_CONSULTATION_ID,
        service_ids=(ACTIVE_SERVICE_ID,),
    )

    invoice = state.invoices[receipt.resource_id]
    assert invoice.total().amount == Decimal("1000.00")
    catalog_item = catalog.get(CLINIC_ID, ACTIVE_SERVICE_ID)
    assert catalog_item is not None
    catalog_item.change_price(Money(amount=Decimal("1250.00"), currency="DZD"))
    catalog.save(catalog_item, expected_version=0)
    assert invoice.lines()[0].unit_price.amount == Decimal("1000.00")


def test_unfinalized_or_foreign_clinical_source_cannot_create_invoice() -> None:
    """The M4 source rejects draft and cross-clinic snapshots before billing writes."""
    _, _, source = billable_visit_fixture()
    with pytest.raises(InvalidTransitionError):
        source.snapshot(CLINIC_ID, PATIENT_ID, DRAFT_CONSULTATION_ID, ACTIVE_SERVICE_ID)
    with pytest.raises(NotFoundError):
        source.snapshot(UUID(int=499), PATIENT_ID, FINAL_CONSULTATION_ID, ACTIVE_SERVICE_ID)


def test_clinical_visibility_and_services_remain_separate_from_billing_projection() -> None:
    """Clinical query authorization does not expose narrative through billing snapshots."""
    _, _, source = billable_visit_fixture()
    snapshot = source.snapshot(CLINIC_ID, PATIENT_ID, FINAL_CONSULTATION_ID, ACTIVE_SERVICE_ID)
    assert not hasattr(snapshot, "note")
    assert snapshot.description == "Synthetic General Consultation"


def test_clinical_query_visibility_composes_billing_receipt_authorization() -> None:
    """The composed clinical query recognizes invoice and payment visibility safely."""
    store = MemoryStore()
    fixture = issued_invoice()
    invoice = Invoice(
        id=fixture.id,
        clinic_id=CLINIC_ID,
        patient_id=fixture.patient_id,
        currency=fixture.currency,
        lines=fixture.lines(),
        status=fixture.status,
        number=fixture.number,
        issued_at=fixture.issued_at,
        due_on=fixture.due_on,
        version=fixture.version,
    )
    store.replace_collection("invoices", {invoice.id: invoice})
    store.replace_collection("payments", {UUID(int=60): payment(invoice)})
    invoice_repository = Mock()
    invoice_repository.get.side_effect = lambda clinic_id, invoice_id: (
        invoice if clinic_id == CLINIC_ID and invoice_id == invoice.id else None
    )
    payment_repository = Mock()
    payment_repository.get.side_effect = lambda clinic_id, payment_id: (
        payment(invoice) if clinic_id == CLINIC_ID and payment_id == UUID(int=60) else None
    )
    payment_repository.get_reversal.return_value = None

    class BillingTransaction:
        """Expose the minimum transaction surface used by visibility checks."""

        def __enter__(self) -> BillingTransaction:
            """Start the synthetic transaction."""
            return self

        def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
            """Close the synthetic transaction without committing."""
            del exc_type, exc, traceback

        @property
        def invoices(self) -> Mock:
            """Return a clinic-scoped invoice repository for visibility checks."""
            return invoice_repository

        @property
        def payments(self) -> Mock:
            """Return a clinic-scoped payment repository for visibility checks."""
            return payment_repository

    class BillingRepositoryFactory:
        """Construct the extended transaction used by the query test."""

        def __call__(self, *, clinic_id: UUID) -> BillingTransaction:
            """Return one synthetic billing-aware transaction."""
            del clinic_id
            return BillingTransaction()

    queries = BillingVisibility(
        cast("TransactionFactory", BillingRepositoryFactory()),
        policy=_billing_policy(),
    )
    secretary = _cashier()
    assert queries.is_visible(secretary, "INVOICE_DRAFTED", invoice.id)
    assert not queries.is_visible(secretary, "INVOICE_DRAFTED", UUID(int=999))
    assert not queries.is_visible(secretary, "UNKNOWN", invoice.id)
    assert queries.is_visible(secretary, "PAYMENT_RECORDED", UUID(int=60))
    assert not queries.is_visible(secretary, "PAYMENT_RECORDED", UUID(int=999))
    assert not queries.is_visible(secretary, "PAYMENT_REVERSED", UUID(int=999))
    assert PageRequest(limit=1).limit == 1
