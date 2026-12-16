"""M4 review regressions for reversal authorization and event visibility."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from clinic_management.api.billing import BillingApi
from clinic_management.application.billing._helpers import find_payment
from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.clinical.queries import ClinicalQueries
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.billing import PaymentRepository
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
)
from clinic_management.domain.shared.money import Money
from tests.support.clinical_transaction import memory_patient_assigned_staff
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.store import MemoryStore
from tests.unit.application.clinical_payment_recovery_fixtures import (
    APPOINTMENT_ID,
    CLINIC_ID,
    FIXED_AT,
    PATIENT_ID,
    SERVICE_ID,
    ApiFixture,
    PaymentRepositoryFake,
    ReceiptReader,
    application,
    billing_policy,
    cashier_principal,
    doctor_principal,
    seed_clinic,
    transaction_factory,
)
from tests.unit.application.test_clinical_payment_recovery_integration import _context, _services


def reversal_policy() -> AccessPolicy:
    """Add a clinic-scoped reversal grant only to this synthetic cashier fixture."""
    return AccessPolicy(
        grants=(
            *billing_policy().grants,
            RoleGrant(
                role=Role.SECRETARY,
                permission=Permission.PAYMENT_REVERSE,
                scope=AccessScope.CLINIC,
                fields=frozenset(),
            ),
        )
    )


def context(principal: Principal, key: int) -> CommandContext:
    """Create distinct deterministic command metadata."""
    return _context(principal, UUID(int=key))


def scenario() -> tuple[MemoryStore, BillingWorkflowService, UUID, CommandReceipt]:
    """Finalize a visit, issue a 1,000 DZD invoice and record 400 DZD."""
    store = MemoryStore()
    seed_clinic(store)
    clinical, _ = _services(store)
    cashier = cashier_principal()
    doctor = doctor_principal()
    billing = BillingWorkflowService(
        transaction_factory(store),
        reversal_policy(),
        FrozenClock(current=FIXED_AT),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(9000, 9040))),
    )
    started = clinical.start(context(doctor, 9200), appointment_id=APPOINTMENT_ID, note="Final")
    finalized = clinical.finalize(
        context(doctor, 9201), consultation_id=started.resource_id, expected_version=0
    )
    drafted = billing.draft(
        context(cashier, 9202),
        patient_id=PATIENT_ID,
        consultation_id=finalized.resource_id,
        service_ids=(SERVICE_ID,),
    )
    billing.issue(
        context(cashier, 9203),
        invoice_id=drafted.resource_id,
        expected_version=0,
        due_on=date(2026, 12, 4),
    )
    paid = billing.pay(
        context(cashier, 9204),
        invoice_id=drafted.resource_id,
        amount=Money(amount=Decimal("400"), currency="DZD"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )
    return store, billing, drafted.resource_id, paid


def reverse(
    billing: BillingWorkflowService, principal: Principal, payment_id: UUID, key: int, version: int
) -> CommandReceipt:
    """Submit a 100 DZD correction through the actual billing service."""
    return billing.reverse(
        context(principal, key),
        payment_id=payment_id,
        amount=Money(amount=Decimal("100"), currency="DZD"),
        reason="Synthetic correction",
        expected_version=version,
    )


def state(store: MemoryStore, billing: BillingWorkflowService, invoice_id: UUID) -> tuple[int, ...]:
    """Capture version, balance, ledger, receipt, audit and outbox effects."""
    snapshot = store.snapshot()
    invoice = cast("Invoice", snapshot.collections["invoices"][invoice_id])
    outstanding = billing.balance(cashier_principal(), invoice_id=invoice_id).outstanding.amount
    return (
        invoice.version,
        int(outstanding),
        len(snapshot.collections.get("payments", {})),
        len(snapshot.collections.get("reversals", {})),
        len(snapshot.collections.get("command_receipts", {})),
        len(snapshot.audit_entries),
        len(snapshot.outbox_events),
    )


def test_reversal_authorization_has_no_payment_existence_oracle() -> None:
    """Denial precedes absence and replay; denied calls leave every effect unchanged."""
    store, billing, invoice_id, paid = scenario()
    cashier, doctor = cashier_principal(), doctor_principal()
    before = state(store, billing, invoice_id)
    for payment_id in (paid.resource_id, UUID(int=99999)):
        with pytest.raises(PermissionDeniedError) as denied:
            reverse(billing, doctor, payment_id, 9300, 2)
        assert denied.value.code == "PERMISSION_DENIED"
        assert state(store, billing, invoice_id) == before
    with pytest.raises(NotFoundError) as missing:
        reverse(billing, cashier, UUID(int=99999), 9301, 2)
    assert missing.value.code == "NOT_FOUND"
    assert state(store, billing, invoice_id) == before

    receipt = reverse(billing, cashier, paid.resource_id, 9302, 2)
    assert reverse(billing, cashier, paid.resource_id, 9302, 2) == receipt
    revoked = Principal(
        account_id=cashier.account_id,
        clinic_id=cashier.clinic_id,
        membership_id=cashier.membership_id,
        staff_id=doctor.staff_id,
        patient_id=None,
        roles=frozenset({Role.DOCTOR}),
        auth_version=2,
    )
    with pytest.raises(PermissionDeniedError):
        reverse(billing, revoked, paid.resource_id, 9302, 2)
    with pytest.raises(ConcurrencyError) as stale:
        reverse(billing, cashier, paid.resource_id, 9303, 2)
    assert stale.value.code == "STALE_VERSION"
    after = state(store, billing, invoice_id)
    assert after[:4] == (3, 700, 1, 1)
    assert after[4:] == tuple(count + 1 for count in before[4:])

    foreign = Principal(
        account_id=UUID(int=9400),
        clinic_id=UUID(int=9401),
        membership_id=UUID(int=9402),
        staff_id=None,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    with pytest.raises(NotFoundError):
        reverse(billing, foreign, paid.resource_id, 9304, 2)
    assert state(store, billing, invoice_id) == after


def test_patient_scoped_reversal_uses_real_invoice_and_missing_lookup_fails_safely() -> None:
    """An own-scope grant sees the real patient; an absent adapter fails closed."""
    store, billing, invoice_id, paid = scenario()
    cashier = cashier_principal()
    patient_actor = Principal(
        account_id=cashier.account_id,
        clinic_id=cashier.clinic_id,
        membership_id=cashier.membership_id,
        staff_id=None,
        patient_id=PATIENT_ID,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    scoped = BillingWorkflowService(
        transaction_factory(store),
        AccessPolicy(
            grants=(
                RoleGrant(
                    role=Role.SECRETARY,
                    permission=Permission.PAYMENT_REVERSE,
                    scope=AccessScope.OWN,
                    fields=frozenset(),
                ),
            )
        ),
        FrozenClock(current=FIXED_AT),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(9700, 9720))),
    )
    assert reverse(scoped, patient_actor, paid.resource_id, 9305, 2).resource_version == 3
    assert state(store, billing, invoice_id)[:4] == (3, 700, 1, 1)
    with pytest.raises(DependencyUnavailableError) as unavailable:
        find_payment(cast("PaymentRepository", object()), CLINIC_ID, paid.resource_id)
    assert unavailable.value.code == "DEPENDENCY_UNAVAILABLE"


def test_reversal_visibility_uses_real_clinic_scoped_repository() -> None:
    """Actual query policy resolves reversal, payment and invoice before visibility."""
    store, billing, invoice_id, paid = scenario()
    cashier, doctor = cashier_principal(), doctor_principal()
    assert billing.balance(cashier, invoice_id=invoice_id).outstanding.amount == 600
    receipt = reverse(billing, cashier, paid.resource_id, 9302, 2)
    assert billing.balance(cashier, invoice_id=invoice_id).outstanding.amount == 700
    snapshot = store.snapshot()
    assert len(snapshot.collections["reversals"]) == 1
    reversal = cast("PaymentReversal", snapshot.collections["reversals"][receipt.resource_id])
    assert reversal.payment_id == paid.resource_id
    assert snapshot.audit_entries[-1].resource_id == receipt.resource_id
    assert snapshot.outbox_events[-1].event_type == "PAYMENT_REVERSED"
    assert snapshot.outbox_events[-1].entity_id == receipt.resource_id
    repository = PaymentRepositoryFake(store)
    assert repository.get_reversal(CLINIC_ID, receipt.resource_id) is not reversal
    assert repository.get_reversal(UUID(int=9401), receipt.resource_id) is None
    assert repository.get_reversal(CLINIC_ID, UUID(int=99999)) is None

    queries = ClinicalQueries(
        transaction_factory(store),
        policy=reversal_policy(),
        assigned_staff=memory_patient_assigned_staff,
    )
    for operation in ("BillingWorkflow.reverse", "PAYMENT_REVERSED"):
        assert queries.is_visible(cashier, operation, receipt.resource_id)
        assert not queries.is_visible(doctor, operation, receipt.resource_id)
        assert not queries.is_visible(cashier, operation, UUID(int=99999))
    foreign = Principal(
        account_id=UUID(int=9400),
        clinic_id=UUID(int=9401),
        membership_id=UUID(int=9402),
        staff_id=None,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    assert not queries.is_visible(foreign, "PAYMENT_REVERSED", receipt.resource_id)


def test_shared_http_boundary_hides_payment_existence() -> None:
    """Actual M1 middleware and M5 route return uniform denial to the doctor."""
    store, billing, invoice_id, paid = scenario()
    reader = ReceiptReader(store)
    api = BillingApi(
        billing, reader, SequenceIdGenerator(tuple(UUID(int=value) for value in range(9500, 9540)))
    )
    before = state(store, billing, invoice_id)

    async def run() -> None:
        """Send reversal requests through real aiohttp middleware and routes."""
        headers = {
            "Authorization": "Bearer synthetic-token",
            "X-Clinic-ID": str(CLINIC_ID),
            "Idempotency-Key": str(UUID(int=9600)),
            "If-Match": '"2"',
        }
        body = {
            "amount": {"amount": "100.00", "currency": "DZD"},
            "reason": "Synthetic correction",
        }
        doctor_app = application(api, doctor_principal(), reader, ApiFixture(lose_response=False))
        async with TestServer(doctor_app) as server, ClientSession() as session:
            responses = []
            for payment_id in (paid.resource_id, UUID(int=99999)):
                response = await session.post(
                    server.make_url(f"/api/v1/payments/{payment_id}/reversals"),
                    headers=headers,
                    json=body,
                )
                responses.append((response.status, (await response.json())["code"]))
            assert responses == [(403, "PERMISSION_DENIED")] * 2
        cashier_app = application(api, cashier_principal(), reader, ApiFixture(lose_response=False))
        async with TestServer(cashier_app) as server, ClientSession() as session:
            response = await session.post(
                server.make_url(f"/api/v1/payments/{UUID(int=99999)}/reversals"),
                headers=headers,
                json=body,
            )
            assert response.status == 404
            assert (await response.json())["code"] == "NOT_FOUND"

    asyncio.run(run())
    assert state(store, billing, invoice_id) == before
