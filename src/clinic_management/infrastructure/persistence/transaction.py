"""One explicitly committed transaction for feature, audit, replay and outbox writes."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from types import TracebackType
from typing import Self
from uuid import UUID

from clinic_management.application.ports.audit import AuditRecord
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
from clinic_management.domain.shared.events import DomainEvent
from clinic_management.infrastructure.persistence.postgres import Database, Session
from clinic_management.infrastructure.persistence.receipts import PostgresReceiptRepository


@dataclass(frozen=True, kw_only=True)
class Repositories:
    """Feature-owned repository adapters constructed on the caller's connection."""

    persons: PersonRepository
    patients: PatientRepository
    staff: StaffRepository
    clinics: ClinicRepository
    rooms: RoomRepository
    appointments: AppointmentRepository
    clinical: ClinicalRepository
    catalog: ServiceCatalogRepository
    invoices: InvoiceRepository
    payments: PaymentRepository
    numbers: InvoiceNumberGenerator
    billing_source: BillableVisitSource


type Bind = Callable[[Session, UUID], Repositories]


class PostgresTransaction:
    """Close the connection on commit, rollback or abandoned work."""

    def __init__(self, db: Database, bind: Bind, clinic_id: UUID) -> None:
        """Create a single-use transaction without acquiring a connection."""
        self._lease: AbstractContextManager[Session] = db.session(clinic_id)
        self._bind = bind
        self._clinic = clinic_id
        self._conn: Session | None = None
        self._used = False

    def __enter__(self) -> Self:
        """Acquire the connection and bind every adapter before returning."""
        if self._used:
            raise RuntimeError("Transaction already used")
        self._used = True
        self._conn = self._lease.__enter__()
        try:
            self._repos = self._bind(self._conn, self._clinic)
            self.receipts = PostgresReceiptRepository(self._conn, self._clinic)
        except BaseException:
            self.rollback()
            raise
        return self

    @property
    def connection(self) -> Session:
        """Require an active transaction."""
        if self._conn is None:
            raise RuntimeError("Transaction is inactive")
        return self._conn

    @property
    def persons(self) -> PersonRepository:
        """Return the transaction-bound persons adapter."""
        return self._repos.persons

    @property
    def patients(self) -> PatientRepository:
        """Return the transaction-bound patients adapter."""
        return self._repos.patients

    @property
    def staff(self) -> StaffRepository:
        """Return the transaction-bound staff adapter."""
        return self._repos.staff

    @property
    def clinics(self) -> ClinicRepository:
        """Return the transaction-bound clinics adapter."""
        return self._repos.clinics

    @property
    def rooms(self) -> RoomRepository:
        """Return the transaction-bound rooms adapter."""
        return self._repos.rooms

    @property
    def appointments(self) -> AppointmentRepository:
        """Return the transaction-bound appointments adapter."""
        return self._repos.appointments

    @property
    def clinical(self) -> ClinicalRepository:
        """Return the transaction-bound clinical adapter."""
        return self._repos.clinical

    @property
    def catalog(self) -> ServiceCatalogRepository:
        """Return the transaction-bound catalog adapter."""
        return self._repos.catalog

    @property
    def invoices(self) -> InvoiceRepository:
        """Return the transaction-bound invoices adapter."""
        return self._repos.invoices

    @property
    def payments(self) -> PaymentRepository:
        """Return the transaction-bound payments adapter."""
        return self._repos.payments

    @property
    def numbers(self) -> InvoiceNumberGenerator:
        """Return the transaction-bound numbers adapter."""
        return self._repos.numbers

    @property
    def billing_source(self) -> BillableVisitSource:
        """Return the transaction-bound billing_source adapter."""
        return self._repos.billing_source

    def stage_audit(self, entry: AuditRecord) -> None:
        """Persist an immutable audit fact alongside business changes."""
        if entry.clinic_id != self._clinic:
            raise ValueError("Audit clinic mismatch")
        self.connection.execute(
            "INSERT INTO clinic_app.audit_entry "
            "(id,clinic_id,actor_id,action,resource_type,resource_id,outcome,occurred_at,"
            "correlation_id,reason_code) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                entry.id,
                entry.clinic_id,
                entry.actor_id,
                entry.action,
                entry.resource_type,
                entry.resource_id,
                entry.outcome,
                entry.occurred_at,
                entry.correlation_id,
                entry.reason_code,
            ),
        )

    def stage_event(self, event: DomainEvent) -> None:
        """Record an invalidation that only becomes dispatchable upon commit."""
        if event.clinic_id != self._clinic:
            raise ValueError("Event clinic mismatch")
        self.connection.execute(
            "INSERT INTO clinic_app.outbox_event "
            "(id,clinic_id,event_type,entity_id,entity_version,actor_id,occurred_at,correlation_id)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                event.event_id,
                event.clinic_id,
                event.event_type,
                event.entity_id,
                event.entity_version,
                event.actor_id,
                event.occurred_at,
                event.correlation_id,
            ),
        )

    def commit(self) -> None:
        """Make the unit durable and release the lease even on commit failure."""
        try:
            self.connection.commit()
        finally:
            self.rollback()

    def rollback(self) -> None:
        """Close the connection, discarding any uncommitted writes."""
        if self._conn is not None:
            self._conn = None
            self._lease.__exit__(None, None, None)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Discard unfinished work and propagate the caller's exception."""
        self.rollback()


@dataclass(frozen=True)
class PostgresTransactions:
    """Compose one repository bundle per authenticated workflow invocation."""

    database: Database
    bind: Bind

    def __call__(self, *, clinic_id: UUID) -> PostgresTransaction:
        """Return a fresh transaction implementing the shared VisitTransaction port."""
        return PostgresTransaction(self.database, self.bind, clinic_id)
