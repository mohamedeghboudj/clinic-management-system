"""Opt-in workflow-level PostgreSQL verification for the M5 billing adapter."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from typing import cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.billing import (
    InvoiceNumberGenerator,
    InvoiceRepository,
    PaymentRepository,
)
from clinic_management.application.ports.clinical import (
    ClinicalRepository,
    ServiceCatalogRepository,
)
from clinic_management.application.ports.facilities import ClinicRepository, RoomRepository
from clinic_management.application.ports.people import (
    PatientRepository,
    PersonRepository,
    StaffRepository,
)
from clinic_management.application.ports.scheduling import AppointmentRepository
from clinic_management.application.ports.visit_transaction import BillableVisitSource
from clinic_management.config.server import load_server_settings
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.shared.errors import (
    ClinicError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money
from clinic_management.infrastructure.clock import SystemClock
from clinic_management.infrastructure.identity_ids import UuidGenerator
from clinic_management.infrastructure.persistence.billing.platform import bind_billing_repositories
from clinic_management.infrastructure.persistence.postgres import Database, Session, database
from clinic_management.infrastructure.persistence.transaction import Repositories

pytestmark = pytest.mark.integration


class Fixture:
    """Identify an approved isolated fixture and its existing issued invoice."""

    def __init__(self, database: Database, clinic_id: UUID) -> None:
        """Load the synthetic actor and invoice identifiers from the fixture."""
        self.database = database
        with database.session(clinic_id) as connection:
            row = connection.execute(
                "SELECT m.id,m.account_id,i.id AS invoice_id "
                "FROM clinic_app.membership m "
                "JOIN clinic_app.invoice i ON i.clinic_id=m.clinic_id "
                "WHERE m.clinic_id=%s AND i.status='ISSUED' "
                "ORDER BY i.id LIMIT 1",
                (clinic_id,),
            ).fetchone()
        if row is None:
            raise AssertionError("billing workflow fixture has no issued invoice")
        self.principal = Principal(
            account_id=row["account_id"],
            clinic_id=clinic_id,
            membership_id=row["id"],
            staff_id=None,
            patient_id=None,
            roles=frozenset({Role.SECRETARY}),
            auth_version=1,
        )
        self.invoice_id = row["invoice_id"]


def policy() -> AccessPolicy:
    """Build explicit synthetic cashier grants for all billing operations."""
    return AccessPolicy(
        grants=tuple(
            RoleGrant(
                role=Role.SECRETARY,
                permission=permission,
                scope=AccessScope.CLINIC,
                fields=frozenset(),
            )
            for permission in (
                Permission.BILLING_READ,
                Permission.BILLING_WRITE,
                Permission.PAYMENT_RECORD,
                Permission.PAYMENT_REVERSE,
            )
        )
    )


def peer_bind(_connection: Session, _clinic_id: UUID) -> Repositories:
    """Provide contract-compliant non-M5 peers for the actual M1 transaction."""
    return Repositories(
        persons=cast("PersonRepository", Mock()),
        patients=cast("PatientRepository", Mock()),
        staff=cast("StaffRepository", Mock()),
        clinics=cast("ClinicRepository", Mock()),
        rooms=cast("RoomRepository", Mock()),
        appointments=cast("AppointmentRepository", Mock()),
        clinical=cast("ClinicalRepository", Mock()),
        catalog=cast("ServiceCatalogRepository", Mock()),
        invoices=cast("InvoiceRepository", Mock()),
        payments=cast("PaymentRepository", Mock()),
        numbers=cast("InvoiceNumberGenerator", Mock()),
        billing_source=cast("BillableVisitSource", Mock()),
    )


def workflow(database_value: Database, clinic_id: UUID) -> BillingWorkflowService:
    """Construct a workflow using the actual PostgresTransactions factory."""
    transactions = __import__(
        "clinic_management.infrastructure.persistence.transaction",
        fromlist=["PostgresTransactions"],
    ).PostgresTransactions(
        database_value,
        bind_billing_repositories(peer_bind),
    )
    return BillingWorkflowService(transactions, policy(), SystemClock(), UuidGenerator())


def context(principal: Principal, key: UUID) -> CommandContext:
    """Create an authenticated command context for the isolated fixture."""
    return CommandContext(principal=principal, key=key, correlation_id=uuid4())


def race(
    service_value: BillingWorkflowService,
    principal: Principal,
    invoice_id: UUID,
    key: UUID,
) -> tuple[CommandReceipt, CommandReceipt]:
    """Race two actual M5 workflow calls with the same command key."""
    barrier = Barrier(2)

    def attempt() -> CommandReceipt:
        """Run one actual payment workflow after both workers are ready."""
        barrier.wait(timeout=30)
        return service_value.pay(
            context(principal, key),
            invoice_id=invoice_id,
            amount=Money(amount=Decimal("400"), currency="DZD"),
            method=PaymentMethod.CASH,
            expected_version=0,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (pool.submit(attempt), pool.submit(attempt))
        first, second = [future.result(timeout=60) for future in futures]
    return first, second


@pytest.fixture
def isolated_fixture() -> Fixture:
    """Require explicit approval and environment for the synthetic PostgreSQL target."""
    if os.getenv("CLINIC_TEST_BILLING_WORKFLOW") != "1":
        pytest.skip("Requires an explicitly approved isolated billing workflow fixture")
    clinic_value = os.getenv("CLINIC_TEST_CLINIC")
    if not clinic_value:
        pytest.skip("Requires CLINIC_TEST_CLINIC for the isolated billing workflow fixture")
    runtime = database(load_server_settings(os.environ))
    return Fixture(runtime, UUID(clinic_value))


def test_actual_workflow_payment_race_and_recovery(isolated_fixture: Fixture) -> None:
    """Verify one real payment, replay, 600 DZD balance and changed-key conflict."""
    service_value = workflow(isolated_fixture.database, isolated_fixture.principal.clinic_id)
    first, second = race(
        service_value,
        isolated_fixture.principal,
        isolated_fixture.invoice_id,
        UUID(int=9001),
    )

    assert first == second
    assert service_value.balance(
        isolated_fixture.principal, invoice_id=isolated_fixture.invoice_id
    ).outstanding.amount == Decimal("600.00")
    with pytest.raises(ConflictError):
        service_value.pay(
            context(isolated_fixture.principal, UUID(int=9001)),
            invoice_id=isolated_fixture.invoice_id,
            amount=Money(amount=Decimal("401"), currency="DZD"),
            method=PaymentMethod.CASH,
            expected_version=0,
        )


def test_actual_workflow_reversal_rollback_and_cross_clinic_isolation(
    isolated_fixture: Fixture,
) -> None:
    """Verify reversal, invalid rollback and tenant isolation through the actual workflow."""
    service_value = workflow(isolated_fixture.database, isolated_fixture.principal.clinic_id)
    paid = service_value.pay(
        context(isolated_fixture.principal, UUID(int=9002)),
        invoice_id=isolated_fixture.invoice_id,
        amount=Money(amount=Decimal("400"), currency="DZD"),
        method=PaymentMethod.CASH,
        expected_version=0,
    )
    reversed_receipt = service_value.reverse(
        context(isolated_fixture.principal, UUID(int=9003)),
        payment_id=paid.resource_id,
        amount=Money(amount=Decimal("100"), currency="DZD"),
        reason="Synthetic correction",
        expected_version=1,
    )
    assert reversed_receipt.resource_version == 2
    assert service_value.balance(
        isolated_fixture.principal, invoice_id=isolated_fixture.invoice_id
    ).outstanding.amount == Decimal("700.00")
    with pytest.raises((ValidationError, ClinicError)):
        service_value.pay(
            context(isolated_fixture.principal, UUID(int=9004)),
            invoice_id=isolated_fixture.invoice_id,
            amount=Money(amount=Decimal("9999"), currency="DZD"),
            method=PaymentMethod.CASH,
            expected_version=2,
        )
    foreign = Principal(
        account_id=uuid4(),
        clinic_id=uuid4(),
        membership_id=uuid4(),
        staff_id=None,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )
    with pytest.raises(NotFoundError):
        service_value.balance(foreign, invoice_id=isolated_fixture.invoice_id)
