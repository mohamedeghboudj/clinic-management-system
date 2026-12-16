"""Composed M4/M5 clinical-to-payment recovery evidence."""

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
from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.clinical import ClinicalService
from clinic_management.application.contracts.visit import CommandContext
from clinic_management.application.retry import RetryPolicy
from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.billing import BillingClient, RecoveryState
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.shared.errors import DependencyUnavailableError
from clinic_management.domain.shared.money import Money
from tests.support.clinical_transaction import memory_patient_assigned_staff
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.store import MemoryStore
from tests.unit.application.clinical_payment_recovery_fixtures import (
    APPOINTMENT_ID,
    CASHIER_ACCOUNT,
    CASHIER_MEMBERSHIP,
    CLINIC_ID,
    COMMAND_KEY,
    FIXED_AT,
    PATIENT_ID,
    SERVICE_ID,
    STAFF_ID,
    ApiFixture,
    ReceiptReader,
    application,
    billing_policy,
    cashier_principal,
    doctor_principal,
    seed_clinic,
    transaction_factory,
)


def _context(principal: Principal, key: UUID) -> CommandContext:
    """Create deterministic command metadata for the composed workflow."""
    return CommandContext(principal=principal, key=key, correlation_id=UUID(int=7000))


def _services(store: MemoryStore) -> tuple[ClinicalService, BillingWorkflowService]:
    """Build actual M4 and M5 application services over one transaction factory."""
    transactions = transaction_factory(store)
    ids = SequenceIdGenerator(tuple(UUID(int=value) for value in range(7001, 7040)))
    clock = FrozenClock(current=FIXED_AT)
    return (
        ClinicalService(
            transactions, clock=clock, ids=ids, assigned_staff=memory_patient_assigned_staff
        ),
        BillingWorkflowService(transactions, billing_policy(), clock, ids),
    )


def test_actual_clinical_to_billing_path_uses_finalized_source_and_replays_once() -> None:
    """Finalize, bill, recover by key and replay without duplicating the payment."""
    store = MemoryStore()
    seed_clinic(store)
    clinical, billing = _services(store)
    doctor = doctor_principal()
    cashier = cashier_principal()

    started = clinical.start(
        _context(doctor, UUID(int=7100)), appointment_id=APPOINTMENT_ID, note="Synthetic final note"
    )
    finalized = clinical.finalize(
        _context(doctor, UUID(int=7101)), consultation_id=started.resource_id, expected_version=0
    )
    drafted = billing.draft(
        _context(cashier, UUID(int=7102)),
        patient_id=PATIENT_ID,
        consultation_id=finalized.resource_id,
        service_ids=(SERVICE_ID,),
    )
    billing.issue(
        _context(cashier, UUID(int=7103)),
        invoice_id=drafted.resource_id,
        expected_version=0,
        due_on=date(2026, 12, 4),
    )
    paid = billing.pay(
        _context(cashier, COMMAND_KEY),
        invoice_id=drafted.resource_id,
        amount=Money(amount=Decimal("400.00"), currency="DZD"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )

    balance = billing.balance(cashier, invoice_id=drafted.resource_id)
    replay = billing.pay(
        _context(cashier, COMMAND_KEY),
        invoice_id=drafted.resource_id,
        amount=Money(amount=Decimal("400.00"), currency="DZD"),
        method=PaymentMethod.CASH,
        expected_version=1,
    )
    snapshot = store.snapshot()

    assert paid.resource_id != drafted.resource_id
    assert replay == paid
    assert balance.total.amount == Decimal("1000.00")
    assert balance.net_paid.amount == Decimal("400.00")
    assert balance.outstanding.amount == Decimal("600.00")
    assert len(snapshot.collections.get("payments", {})) == 1
    assert len(snapshot.collections.get("command_receipts", {})) == 5
    invoice = cast("Invoice", snapshot.collections["invoices"][drafted.resource_id])
    assert invoice.version == 2
    assert snapshot.collections["command_receipts"]
    assert paid.key == COMMAND_KEY
    assert doctor.staff_id == STAFF_ID
    assert cashier.account_id == CASHIER_ACCOUNT
    assert cashier.membership_id == CASHIER_MEMBERSHIP
    assert cashier.clinic_id == CLINIC_ID


def test_actual_http_payment_response_loss_recovers_through_shared_status() -> None:
    """The desktop transport recovers a committed payment without a second write."""
    store = MemoryStore()
    seed_clinic(store)
    clinical, billing = _services(store)
    doctor = doctor_principal()
    cashier = cashier_principal()
    started = clinical.start(
        _context(doctor, UUID(int=7100)), appointment_id=APPOINTMENT_ID, note="Synthetic final note"
    )
    finalized = clinical.finalize(
        _context(doctor, UUID(int=7101)), consultation_id=started.resource_id, expected_version=0
    )
    reader = ReceiptReader(store)
    fixture = ApiFixture(lose_response=True)
    identifiers = SequenceIdGenerator(tuple(UUID(int=value) for value in range(8000, 8040)))
    api = BillingApi(billing, reader, identifiers)
    app = application(api, cashier, reader, fixture)

    async def run() -> None:
        """Exercise real M1 HTTP middleware, M5 routes and shared desktop recovery."""
        async with TestServer(app) as server, ClientSession() as session:
            settings = DesktopSettings(
                api_base_url=str(server.make_url("/api/v1")),
                request_timeout_seconds=2,
                locale="en_US",
                allow_insecure_localhost=True,
            )
            transport = VisitClient(
                settings,
                session,
                lambda: "synthetic-token",
                CLINIC_ID,
                RetryPolicy(max_attempts=1, base_delay_seconds=0.001),
            )
            client = BillingClient(transport)
            draft = await client.draft(
                patient_id=PATIENT_ID,
                consultation_id=finalized.resource_id,
                service_ids=(SERVICE_ID,),
                key=UUID(int=7102),
            )
            invoice_id = UUID(str(draft["resource_id"]))
            await client.issue(
                invoice_id=invoice_id,
                due_on=date(2026, 12, 4),
                key=UUID(int=7103),
                version=0,
            )
            with pytest.raises(DependencyUnavailableError):
                await client.pay(
                    invoice_id=invoice_id,
                    amount={"amount": "400.00", "currency": "DZD"},
                    method="CASH",
                    key=COMMAND_KEY,
                    version=1,
                )
            recovered = await client.recover_payment(
                key=COMMAND_KEY,
                invoice_id=invoice_id,
                attempts=1,
            )
            assert recovered.state is RecoveryState.COMPLETED
            assert recovered.receipt is not None
            assert recovered.receipt.key == COMMAND_KEY
            assert recovered.summary is not None
            assert recovered.balance is not None
            assert recovered.summary.total.amount == Decimal("1000.00")
            assert recovered.balance.net_paid.amount == Decimal("400.00")
            assert recovered.balance.outstanding.amount == Decimal("600.00")
            replay = await client.pay(
                invoice_id=invoice_id,
                amount={"amount": "400.00", "currency": "DZD"},
                method="CASH",
                key=COMMAND_KEY,
                version=1,
            )
            assert replay["resource_id"] == str(recovered.receipt.resource_id)

    asyncio.run(run())
    snapshot = store.snapshot()
    assert fixture.payment_keys == [str(COMMAND_KEY), str(COMMAND_KEY)]
    assert len(snapshot.collections.get("payments", {})) == 1
    assert len(snapshot.collections.get("invoices", {})) == 1
    invoice = cast("Invoice", next(iter(snapshot.collections["invoices"].values())))
    assert invoice.version == 2
