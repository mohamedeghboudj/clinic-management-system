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
    ConcurrencyError,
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
    """Identify an approved disposable synthetic clinic and its cashier."""

    def __init__(self, database: Database, clinic_id: UUID) -> None:
        """Load the synthetic actor and patient identifiers from the fixture."""
        self.database = database
        with database.session(clinic_id) as connection:
            row = connection.execute(
                "SELECT m.id,m.account_id,p.id AS patient_id "
                "FROM clinic_app.clinic c "
                "JOIN clinic_app.membership m ON m.clinic_id=c.id "
                "JOIN clinic_app.patient p ON p.clinic_id=c.id "
                "WHERE c.id=%s AND c.name=%s LIMIT 1",
                (clinic_id, f"platform-test-{clinic_id}"),
            ).fetchone()
        if row is None:
            raise AssertionError("billing workflow requires a disposable synthetic clinic")
        self.principal = Principal(
            account_id=row["account_id"],
            clinic_id=clinic_id,
            membership_id=row["id"],
            staff_id=None,
            patient_id=None,
            roles=frozenset({Role.SECRETARY}),
            auth_version=1,
        )
        self.patient_id = row["patient_id"]

    def new_invoice(self) -> UUID:
        """Commit a unique 1,000 DZD issued invoice for one scenario."""
        clinic_id = self.principal.clinic_id
        invoice_id = uuid4()
        with self.database.session(clinic_id) as connection:
            connection.execute(
                "INSERT INTO clinic_app.invoice (clinic_id,id,patient_id,currency,status,"
                "number,issued_at,due_on) VALUES (%s,%s,%s,'DZD','ISSUED',%s,now(),CURRENT_DATE+1)",
                (clinic_id, invoice_id, self.patient_id, f"workflow-{invoice_id}"),
            )
            connection.execute(
                "INSERT INTO clinic_app.invoice_line (clinic_id,id,invoice_id,position,"
                "description,quantity,unit_price,discount_amount,tax_rate) "
                "VALUES (%s,%s,%s,0,'Synthetic visit',1,1000,0,0)",
                (clinic_id, uuid4(), invoice_id),
            )
            connection.commit()
        return invoice_id

    def state(self, invoice_id: UUID) -> tuple[int, ...]:
        """Capture version and clinic-scoped business and effect counts."""
        clinic_id = self.principal.clinic_id
        with self.database.session(clinic_id) as connection:
            row = connection.execute(
                "SELECT i.version,"
                "(SELECT count(*) FROM clinic_app.payment WHERE clinic_id=%s AND invoice_id=i.id) "
                "AS payments,"
                "(SELECT count(*) FROM clinic_app.payment_reversal r "
                "JOIN clinic_app.payment p ON p.clinic_id=r.clinic_id AND p.id=r.payment_id "
                "WHERE p.clinic_id=%s AND p.invoice_id=i.id) AS reversals,"
                "(SELECT count(*) FROM clinic_app.command_receipt WHERE clinic_id=%s) AS receipts,"
                "(SELECT count(*) FROM clinic_app.audit_entry WHERE clinic_id=%s) AS audits,"
                "(SELECT count(*) FROM clinic_app.outbox_event WHERE clinic_id=%s) AS events "
                "FROM clinic_app.invoice i WHERE i.clinic_id=%s AND i.id=%s",
                (clinic_id, clinic_id, clinic_id, clinic_id, clinic_id, clinic_id, invoice_id),
            ).fetchone()
        assert row is not None
        return tuple(
            row[name]
            for name in ("version", "payments", "reversals", "receipts", "audits", "events")
        )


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
    invoice_id = isolated_fixture.new_invoice()
    key = uuid4()
    first, second = race(
        service_value,
        isolated_fixture.principal,
        invoice_id,
        key,
    )

    assert first == second
    assert service_value.balance(
        isolated_fixture.principal, invoice_id=invoice_id
    ).outstanding.amount == Decimal("600.00")
    with pytest.raises(ConflictError):
        service_value.pay(
            context(isolated_fixture.principal, key),
            invoice_id=invoice_id,
            amount=Money(amount=Decimal("401"), currency="DZD"),
            method=PaymentMethod.CASH,
            expected_version=0,
        )


def test_actual_workflow_reversal_rollback_and_cross_clinic_isolation(
    isolated_fixture: Fixture,
) -> None:
    """Verify reversal, invalid rollback and tenant isolation through the actual workflow."""
    service_value = workflow(isolated_fixture.database, isolated_fixture.principal.clinic_id)
    invoice_id = isolated_fixture.new_invoice()
    paid = service_value.pay(
        context(isolated_fixture.principal, uuid4()),
        invoice_id=invoice_id,
        amount=Money(amount=Decimal("400"), currency="DZD"),
        method=PaymentMethod.CASH,
        expected_version=0,
    )
    reversal_key = uuid4()
    reversed_receipt = service_value.reverse(
        context(isolated_fixture.principal, reversal_key),
        payment_id=paid.resource_id,
        amount=Money(amount=Decimal("100"), currency="DZD"),
        reason="Synthetic correction",
        expected_version=1,
    )
    assert reversed_receipt.resource_version == 2
    assert (
        service_value.reverse(
            context(isolated_fixture.principal, reversal_key),
            payment_id=paid.resource_id,
            amount=Money(amount=Decimal("100"), currency="DZD"),
            reason="Synthetic correction",
            expected_version=1,
        )
        == reversed_receipt
    )
    assert service_value.balance(
        isolated_fixture.principal, invoice_id=invoice_id
    ).outstanding.amount == Decimal("700.00")
    before = isolated_fixture.state(invoice_id)
    with pytest.raises(ValidationError) as rejected:
        service_value.pay(
            context(isolated_fixture.principal, uuid4()),
            invoice_id=invoice_id,
            amount=Money(amount=Decimal("9999"), currency="DZD"),
            method=PaymentMethod.CASH,
            expected_version=2,
        )
    assert rejected.value.code == "PAYMENT_EXCEEDS_BALANCE"
    assert isolated_fixture.state(invoice_id) == before
    assert service_value.balance(
        isolated_fixture.principal, invoice_id=invoice_id
    ).outstanding.amount == Decimal("700.00")
    with pytest.raises(ValidationError) as rejected_reversal:
        service_value.reverse(
            context(isolated_fixture.principal, uuid4()),
            payment_id=paid.resource_id,
            amount=Money(amount=Decimal("301"), currency="DZD"),
            reason="Exceeds remaining payment",
            expected_version=2,
        )
    assert rejected_reversal.value.message_key == "reversal.exceeds_payment"
    assert isolated_fixture.state(invoice_id) == before
    assert service_value.balance(
        isolated_fixture.principal, invoice_id=invoice_id
    ).outstanding.amount == Decimal("700.00")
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
        service_value.balance(foreign, invoice_id=invoice_id)


def test_competing_reversals_cannot_exceed_remaining_payment(isolated_fixture: Fixture) -> None:
    """Two PostgreSQL sessions serialize reversals through their parent invoice."""
    invoice_id = isolated_fixture.new_invoice()
    service_value = workflow(isolated_fixture.database, isolated_fixture.principal.clinic_id)
    paid = service_value.pay(
        context(isolated_fixture.principal, uuid4()),
        invoice_id=invoice_id,
        amount=Money(amount=Decimal("400"), currency="DZD"),
        method=PaymentMethod.CASH,
        expected_version=0,
    )
    barrier = Barrier(2)

    def reverse_once() -> CommandReceipt | ConcurrencyError:
        """Submit a distinct 250 DZD reversal at the same invoice version."""
        barrier.wait(timeout=30)
        try:
            return service_value.reverse(
                context(isolated_fixture.principal, uuid4()),
                payment_id=paid.resource_id,
                amount=Money(amount=Decimal("250"), currency="DZD"),
                reason="Synthetic competing correction",
                expected_version=1,
            )
        except ConcurrencyError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            future.result(timeout=60)
            for future in (pool.submit(reverse_once), pool.submit(reverse_once))
        ]
    assert sum(isinstance(item, CommandReceipt) for item in results) == 1
    assert [item.code for item in results if isinstance(item, ConcurrencyError)] == [
        "STALE_VERSION"
    ]
    assert service_value.balance(
        isolated_fixture.principal, invoice_id=invoice_id
    ).outstanding.amount == Decimal("850.00")
    before = isolated_fixture.state(invoice_id)
    assert before[:3] == (2, 1, 1)
    with pytest.raises(ValidationError) as exceeds:
        service_value.reverse(
            context(isolated_fixture.principal, uuid4()),
            payment_id=paid.resource_id,
            amount=Money(amount=Decimal("250"), currency="DZD"),
            reason="Exceeds remaining payment",
            expected_version=2,
        )
    assert exceeds.value.message_key == "reversal.exceeds_payment"
    assert isolated_fixture.state(invoice_id) == before
