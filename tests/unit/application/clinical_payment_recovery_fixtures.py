"""Synthetic shared M4/M5 transaction and HTTP fixtures for payment recovery."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Self, cast
from uuid import UUID

from aiohttp import web

from clinic_management.api.billing import BillingApi
from clinic_management.api.platform import make_app
from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.application.ports.billing import (
    InvoiceNumberGenerator,
    InvoiceRepository,
    PaymentRepository,
)
from clinic_management.application.ports.clinical import (
    ClinicalRepository,
    ServiceCatalogRepository,
)
from clinic_management.application.ports.scheduling import AppointmentRepository
from clinic_management.application.ports.visit_transaction import (
    BillableVisitSource,
    ReceiptRepository,
    TransactionFactory,
    VisitTransaction,
)
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.billing.payment import Payment
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.entity import Entity
from clinic_management.domain.shared.errors import ConcurrencyError
from clinic_management.domain.shared.money import Money
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.clinical_fakes import (
    InMemoryBillableVisitSource,
    InMemoryClinicalRepository,
    InMemoryServiceCatalogRepository,
)
from tests.support.clinical_transaction import (
    InMemoryAppointmentRepository,
    InMemoryReceiptRepository,
    InMemoryStaffRepository,
)
from tests.support.store import MemoryStore
from tests.support.unit_of_work import MemoryUnitOfWork

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000601")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000602")
DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000603")
STAFF_ID = UUID("00000000-0000-0000-0000-000000000604")
APPOINTMENT_ID = UUID("00000000-0000-0000-0000-000000000605")
SERVICE_ID = UUID("00000000-0000-0000-0000-000000000606")
DOCTOR_ACCOUNT = UUID("00000000-0000-0000-0000-000000000607")
CASHIER_ACCOUNT = UUID("00000000-0000-0000-0000-000000000608")
CASHIER_MEMBERSHIP = UUID("00000000-0000-0000-0000-000000000609")
COMMAND_KEY = UUID("00000000-0000-0000-0000-000000000610")
FIXED_AT = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


@dataclass(kw_only=True)
class _Counter(Entity):
    """Store one rollback-safe synthetic invoice-number counter."""

    id: UUID
    value: int


@dataclass
class ApiFixture:
    """Control the deterministic API response-loss simulation."""

    lose_response: bool = True
    payment_keys: list[str] = field(default_factory=list)


class InvoiceRepositoryFake(InvoiceRepository):
    """Clinic-scoped invoice repository backed by the shared synthetic store."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind the repository to one shared transaction store."""
        self.store = store

    def get(self, clinic_id: UUID, invoice_id: UUID) -> Invoice | None:
        """Return a detached invoice visible in the requested clinic."""
        item = self.store.read_collection("invoices").get(invoice_id)
        return deepcopy(item) if isinstance(item, Invoice) and item.clinic_id == clinic_id else None

    def get_for_update(self, clinic_id: UUID, invoice_id: UUID) -> Invoice | None:
        """Return the invoice for the synthetic transaction's lock boundary."""
        return self.get(clinic_id, invoice_id)

    def add(self, invoice: Invoice) -> None:
        """Persist a detached invoice aggregate in the active fake transaction."""
        rows = self.store.read_collection("invoices")
        rows[invoice.id] = deepcopy(invoice)
        self.store.replace_collection("invoices", rows)

    def save(self, invoice: Invoice, *, expected_version: int) -> None:
        """Apply an optimistic invoice version update through ``MemoryStore``."""
        current = self.get(invoice.clinic_id, invoice.id)
        if current is None:
            raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
        if current.version != expected_version or invoice.version != expected_version:
            raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
        self.store.save_versioned("invoices", invoice, expected_version=expected_version)

    def list_for_patient(
        self, clinic_id: UUID, patient_id: UUID, page: PageRequest
    ) -> Page[InvoiceSummary]:
        """Return an unused empty invoice page for protocol completeness."""
        del clinic_id, patient_id, page
        return Page(items=(), next_cursor=None)


class PaymentRepositoryFake(PaymentRepository):
    """Clinic-scoped payment and reversal repository on the shared store."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind the repository to one shared transaction store."""
        self.store = store

    def list_for_invoice(self, clinic_id: UUID, invoice_id: UUID) -> tuple[Payment, ...]:
        """Return detached payments linked to the requested invoice."""
        return tuple(
            deepcopy(item)
            for item in self.store.read_collection("payments").values()
            if isinstance(item, Payment)
            and item.clinic_id == clinic_id
            and item.invoice_id == invoice_id
        )

    def list_reversals(self, clinic_id: UUID, payment_id: UUID) -> tuple[PaymentReversal, ...]:
        """Return detached reversals linked to the requested payment."""
        return tuple(
            deepcopy(item)
            for item in self.store.read_collection("reversals").values()
            if isinstance(item, PaymentReversal)
            and item.clinic_id == clinic_id
            and item.payment_id == payment_id
        )

    def add(self, payment: Payment) -> None:
        """Append one immutable payment record."""
        rows = self.store.read_collection("payments")
        rows[payment.id] = deepcopy(payment)
        self.store.replace_collection("payments", rows)

    def add_reversal(self, reversal: PaymentReversal) -> None:
        """Append one immutable reversal record."""
        rows = self.store.read_collection("reversals")
        rows[reversal.id] = deepcopy(reversal)
        self.store.replace_collection("reversals", rows)

    def get_by_key(self, clinic_id: UUID, actor_id: UUID, key: UUID) -> Payment | None:
        """Return the payment recorded by an actor under an idempotency key."""
        return next(
            (
                deepcopy(item)
                for item in self.store.read_collection("payments").values()
                if isinstance(item, Payment)
                and item.clinic_id == clinic_id
                and item.received_by == actor_id
                and item.idempotency_key == key
            ),
            None,
        )

    def get(self, clinic_id: UUID, payment_id: UUID) -> Payment | None:
        """Return one clinic-scoped payment without a lock."""
        item = self.store.read_collection("payments").get(payment_id)
        return deepcopy(item) if isinstance(item, Payment) and item.clinic_id == clinic_id else None

    def get_reversal(self, clinic_id: UUID, reversal_id: UUID) -> PaymentReversal | None:
        """Return a detached reversal visible within the requested clinic."""
        item = self.store.read_collection("reversals").get(reversal_id)
        return (
            deepcopy(item)
            if isinstance(item, PaymentReversal) and item.clinic_id == clinic_id
            else None
        )


class NumberGeneratorFake(InvoiceNumberGenerator):
    """Rollback-safe clinic/year invoice numbering for the composed test."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind numbering to the shared synthetic store."""
        self.store = store

    def next_number(self, clinic_id: UUID, year: int) -> str:
        """Allocate the next deterministic clinic/year invoice number."""
        from uuid import NAMESPACE_URL, uuid5

        counter_id = uuid5(NAMESPACE_URL, f"clinic:{clinic_id}:invoice:{year}")
        rows = self.store.read_collection("counters")
        current = rows.get(counter_id)
        value = current.value + 1 if isinstance(current, _Counter) else 1
        rows[counter_id] = _Counter(id=counter_id, value=value)
        self.store.replace_collection("counters", rows)
        return f"INV-{year:04d}-{value:07d}"


class ConnectedTransaction(MemoryUnitOfWork):
    """One synthetic transaction exposing both M4 and M5 repository surfaces."""

    def __init__(self, store: MemoryStore, clinic_id: UUID) -> None:
        """Bind clinical and billing repositories to the same store."""
        super().__init__(store)
        self.clinic_id = clinic_id
        clinical = InMemoryClinicalRepository(store)
        catalog = InMemoryServiceCatalogRepository(store)
        self._clinical = clinical
        self._catalog = catalog
        self._billing_source: BillableVisitSource = InMemoryBillableVisitSource(clinical, catalog)
        self._appointments = InMemoryAppointmentRepository(store)
        self._staff = InMemoryStaffRepository(store)
        self._receipts: ReceiptRepository = InMemoryReceiptRepository(store, clinic_id)
        self._invoices: InvoiceRepository = InvoiceRepositoryFake(store)
        self._payments: PaymentRepository = PaymentRepositoryFake(store)
        self._numbers: InvoiceNumberGenerator = NumberGeneratorFake(store)

    def __enter__(self) -> Self:
        """Open one rollback-capable transaction for either workflow."""
        super().__enter__()
        self._receipts = InMemoryReceiptRepository(self.store, self.clinic_id)
        return self

    @property
    def clinical(self) -> ClinicalRepository:
        """Return the shared M4 clinical repository."""
        return self._clinical

    @property
    def catalog(self) -> ServiceCatalogRepository:
        """Return the shared M4 service catalogue repository."""
        return self._catalog

    @property
    def billing_source(self) -> BillableVisitSource:
        """Return the M4 billable projection over the same store."""
        return self._billing_source

    @property
    def appointments(self) -> AppointmentRepository:
        """Return the shared appointment repository."""
        return self._appointments

    @property
    def staff(self) -> object:
        """Return the shared staff repository."""
        return self._staff

    @property
    def receipts(self) -> ReceiptRepository:
        """Return the actor/clinic-scoped shared receipt repository."""
        return self._receipts

    @property
    def invoices(self) -> InvoiceRepository:
        """Return the shared invoice repository."""
        return self._invoices

    @property
    def payments(self) -> PaymentRepository:
        """Return the shared payment repository."""
        return self._payments

    @property
    def numbers(self) -> InvoiceNumberGenerator:
        """Return the shared invoice-number generator."""
        return self._numbers


def transaction_factory(store: MemoryStore) -> TransactionFactory:
    """Return a typed transaction factory for both actual application services."""

    def create(*, clinic_id: UUID) -> VisitTransaction:
        """Create one combined M4/M5 transaction over the shared store."""
        return cast("VisitTransaction", ConnectedTransaction(store, clinic_id))

    return create


class ReceiptReader:
    """Expose the shared command-status lookup used by the billing API."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind status lookup to the same receipt collection as the workflow."""
        self.store = store
        self.calls: list[UUID] = []

    def command_status(self, principal: Principal, key: UUID) -> CommandReceipt | None:
        """Return the actor-scoped committed receipt for a recovery lookup."""
        self.calls.append(key)
        return InMemoryReceiptRepository(self.store, principal.clinic_id).lookup(
            principal.clinic_id, principal.account_id, key
        )


def doctor_principal() -> Principal:
    """Build the authorized synthetic doctor principal."""
    return Principal(
        account_id=DOCTOR_ACCOUNT,
        clinic_id=CLINIC_ID,
        membership_id=UUID(int=611),
        staff_id=STAFF_ID,
        patient_id=None,
        roles=frozenset({Role.DOCTOR}),
        auth_version=1,
    )


def cashier_principal() -> Principal:
    """Build the authorized synthetic billing principal."""
    return Principal(
        account_id=CASHIER_ACCOUNT,
        clinic_id=CLINIC_ID,
        membership_id=CASHIER_MEMBERSHIP,
        staff_id=None,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )


def billing_policy() -> AccessPolicy:
    """Build explicit clinic grants for the billing application service."""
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
            )
        )
    )


def seed_clinic(store: MemoryStore) -> None:
    """Seed a checked-in appointment, assigned doctor and active 1,000 DZD service."""
    staff = InMemoryStaffRepository(store)
    appointments = InMemoryAppointmentRepository(store)
    catalog = InMemoryServiceCatalogRepository(store)
    staff.add_doctor(
        DoctorProfile(
            id=DOCTOR_ID,
            clinic_id=CLINIC_ID,
            staff_id=STAFF_ID,
            specialty="General",
            licence_number="SYN-DOCTOR-601",
        )
    )
    appointment = Appointment(
        id=APPOINTMENT_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        room_id=UUID(int=612),
        slot=TimeSlot(start=FIXED_AT, end=FIXED_AT + timedelta(minutes=30)),
        updated_at=FIXED_AT,
    )
    appointment.check_in(at=FIXED_AT)
    appointments.add(appointment)
    catalog.add(
        ServiceCatalogItem(
            id=SERVICE_ID,
            clinic_id=CLINIC_ID,
            code="CONSULT-601",
            description="Synthetic consultation",
            price=Money(amount=Decimal("1000.00"), currency="DZD"),
            duration_minutes=30,
        )
    )


def application(
    app_api: BillingApi,
    principal: Principal,
    reader: ReceiptReader,
    fixture: ApiFixture,
) -> web.Application:
    """Build actual M1 platform and M5 billing routes for the test server."""
    identity = _Identity(principal)
    healthy = ComponentHealth(
        component="backend", status=HealthStatus.OK, checked_at=FIXED_AT, code=None
    )
    gateway = ConnectedGateway(
        lambda: healthy,
        reader.command_status,
        lambda _principal, _operation, _entity: True,
        lambda _clinic: 0,
        lambda _clinic, _after: [],
    )
    command = app_api.command_route()
    query = app_api.query_route()

    async def lost_payment(request: web.Request) -> web.StreamResponse:
        """Close the first payment response after the payment has committed."""
        fixture.payment_keys.append(request.headers["Idempotency-Key"])
        response = await command(request)
        if fixture.lose_response and response.status == 200:
            fixture.lose_response = False
            if request.transport is not None:
                request.transport.close()
        return response

    features = (
        web.post("/api/v1/invoices", command),
        web.post("/api/v1/invoices/{invoice_id}/issue", command),
        web.post("/api/v1/invoices/{invoice_id}/payments", lost_payment),
        web.post("/api/v1/payments/{payment_id}/reversals", command),
        web.get("/api/v1/invoices/{invoice_id}/balance", query),
        web.get("/api/v1/invoices/{invoice_id}", query),
    )
    return make_app(gateway, identity, features)


class _Identity:
    """Synthetic identity resolver returning one approved principal."""

    def __init__(self, principal: Principal) -> None:
        """Bind the principal used by the isolated test server."""
        self.principal = principal

    def resolve_principal(self, access_token: str, *, clinic_id: UUID, at: datetime) -> Principal:
        """Return the synthetic principal after validating the requested clinic."""
        del access_token, at
        if clinic_id != self.principal.clinic_id:
            raise ValueError("unexpected clinic")
        return self.principal
