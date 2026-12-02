"""Contract-compatible in-memory collaborators for billing workflow tests."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from types import TracebackType
from typing import Self, cast
from uuid import UUID

from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import (
    CommandContext,
    CommandReceipt,
    ServiceSnapshot,
)
from clinic_management.application.ports.billing import (
    InvoiceNumberGenerator,
    InvoiceRepository,
    PaymentRepository,
)
from clinic_management.application.ports.visit_transaction import (
    BillableVisitSource,
    ReceiptRepository,
    VisitTransaction,
)
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.billing.payment import Payment
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    PersistenceError,
)
from clinic_management.domain.shared.events import DomainEvent


@dataclass(frozen=True)
class ReceiptRecord:
    """Hold the digest and receipt bound to one command namespace."""

    operation: str
    digest: bytes
    receipt: CommandReceipt


@dataclass
class WorkflowState:
    """Mutable synthetic state with transaction-restorable billing collections."""

    invoices: dict[UUID, Invoice] = field(default_factory=dict)
    payments: dict[UUID, Payment] = field(default_factory=dict)
    reversals: dict[UUID, PaymentReversal] = field(default_factory=dict)
    receipts: dict[tuple[UUID, UUID, UUID], ReceiptRecord] = field(default_factory=dict)
    audit: list[object] = field(default_factory=list)
    events: list[DomainEvent] = field(default_factory=list)
    counters: dict[tuple[UUID, int], int] = field(default_factory=dict)
    lock_sequence: list[str] = field(default_factory=list)
    commits: int = 0


class WorkflowSource(BillableVisitSource):
    """Return synthetic service snapshots for one clinic and consultation."""

    def __init__(self, snapshots: dict[UUID, ServiceSnapshot]) -> None:
        """Bind the source to a copied service snapshot mapping.

        Args:
            snapshots: Authorized synthetic service projections by service ID.
        """
        self._snapshots = dict(snapshots)

    def snapshot(
        self,
        clinic_id: UUID,
        patient_id: UUID,
        consultation_id: UUID,
        service_id: UUID,
    ) -> ServiceSnapshot:
        """Return a selected snapshot or fail as an inaccessible source.

        Args:
            clinic_id: Clinic requested by the workflow.
            patient_id: Patient requested by the workflow.
            consultation_id: Finalized consultation requested by the workflow.
            service_id: Service selected by the workflow.

        Returns:
            The synthetic service snapshot.

        Raises:
            KeyError: If the synthetic source is not configured.
        """
        del clinic_id, patient_id, consultation_id
        return self._snapshots[service_id]


class WorkflowReceiptRepository(ReceiptRepository):
    """Implement actor/clinic/key-scoped replay records for tests."""

    def __init__(self, state: WorkflowState) -> None:
        """Bind replay storage to shared transaction state.

        Args:
            state: Mutable state restored by the fake transaction on rollback.
        """
        self._state = state

    def lock_and_find(
        self,
        ctx: CommandContext,
        *,
        operation: str,
        digest: bytes,
    ) -> CommandReceipt | None:
        """Return a matching receipt or reject reuse with a changed payload.

        Args:
            ctx: Verified command context.
            operation: Stable workflow operation name.
            digest: Canonical semantic request digest.

        Returns:
            The committed receipt for an identical command, or None.

        Raises:
            ConflictError: If the key was previously bound to another request.
        """
        key = (ctx.principal.clinic_id, ctx.principal.account_id, ctx.key)
        record = self._state.receipts.get(key)
        if record is None:
            return None
        if record.operation != operation or record.digest != digest:
            raise ConflictError(
                code="IDEMPOTENCY_KEY_REUSED",
                message_key="payment.idempotency.conflict",
            )
        return record.receipt

    def save(self, ctx: CommandContext, receipt: CommandReceipt, *, digest: bytes) -> None:
        """Stage a committed receipt in the active fake transaction.

        Args:
            ctx: Verified command context.
            receipt: Receipt to bind to the command key.
            digest: Canonical semantic request digest.
        """
        key = (ctx.principal.clinic_id, ctx.principal.account_id, ctx.key)
        self._state.receipts[key] = ReceiptRecord(receipt.operation, digest, receipt)


class WorkflowInvoiceRepository(InvoiceRepository):
    """Persist detached invoice copies with optimistic version checks."""

    def __init__(self, state: WorkflowState) -> None:
        """Bind invoice storage to shared fake transaction state.

        Args:
            state: Mutable billing state.
        """
        self._state = state

    def get(self, clinic_id: UUID, invoice_id: UUID) -> Invoice | None:
        """Return a detached clinic-scoped invoice copy."""
        invoice = self._state.invoices.get(invoice_id)
        if invoice is None or invoice.clinic_id != clinic_id:
            return None
        return deepcopy(invoice)

    def get_for_update(self, clinic_id: UUID, invoice_id: UUID) -> Invoice | None:
        """Return a detached invoice and record the lock acquisition."""
        self._state.lock_sequence.append("invoice")
        return self.get(clinic_id, invoice_id)

    def add(self, invoice: Invoice) -> None:
        """Insert a detached invoice copy."""
        if invoice.id in self._state.invoices:
            raise ConflictError(code="CONFLICT", message_key="invoice.duplicate")
        self._state.invoices[invoice.id] = deepcopy(invoice)

    def save(self, invoice: Invoice, *, expected_version: int) -> None:
        """Replace an invoice only when its stored version is current."""
        current = self._state.invoices.get(invoice.id)
        if (
            current is None
            or current.clinic_id != invoice.clinic_id
            or current.version != expected_version
            or invoice.version != expected_version
        ):
            raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
        updated = deepcopy(invoice)
        updated.version = expected_version + 1
        self._state.invoices[invoice.id] = updated

    def list_for_patient(
        self,
        clinic_id: UUID,
        patient_id: UUID,
        page: PageRequest,
    ) -> Page[InvoiceSummary]:
        """Provide an unused empty page for protocol completeness."""
        del clinic_id, patient_id, page
        return Page(items=(), next_cursor=None)


class WorkflowPaymentRepository(PaymentRepository):
    """Persist detached immutable payment and reversal records."""

    def __init__(self, state: WorkflowState, *, supports_locking: bool = True) -> None:
        """Bind payment storage to state and configure reversal locking.

        Args:
            state: Mutable billing state.
            supports_locking: Whether the structural reversal lock is exposed.
        """
        self._state = state
        self._supports_locking = supports_locking

    def list_for_invoice(self, clinic_id: UUID, invoice_id: UUID) -> tuple[Payment, ...]:
        """Return detached payments for one clinic-scoped invoice."""
        return tuple(
            deepcopy(item)
            for item in self._state.payments.values()
            if item.clinic_id == clinic_id and item.invoice_id == invoice_id
        )

    def list_reversals(self, clinic_id: UUID, payment_id: UUID) -> tuple[PaymentReversal, ...]:
        """Return detached reversals for one clinic-scoped payment."""
        return tuple(
            deepcopy(item)
            for item in self._state.reversals.values()
            if item.clinic_id == clinic_id and item.payment_id == payment_id
        )

    def add(self, payment: Payment) -> None:
        """Insert one immutable payment record."""
        if payment.id in self._state.payments:
            raise ConflictError(code="CONFLICT", message_key="payment.duplicate")
        self._state.payments[payment.id] = deepcopy(payment)

    def add_reversal(self, reversal: PaymentReversal) -> None:
        """Insert one immutable reversal record."""
        if reversal.id in self._state.reversals:
            raise ConflictError(code="CONFLICT", message_key="reversal.duplicate")
        self._state.reversals[reversal.id] = deepcopy(reversal)

    def get_by_key(self, clinic_id: UUID, actor_id: UUID, key: UUID) -> Payment | None:
        """Return a payment by its actor-scoped idempotency key."""
        return next(
            (
                deepcopy(item)
                for item in self._state.payments.values()
                if item.clinic_id == clinic_id
                and item.received_by == actor_id
                and item.idempotency_key == key
            ),
            None,
        )

    def get(self, clinic_id: UUID, payment_id: UUID) -> Payment | None:
        """Return a detached payment without recording a lock."""
        payment = self._state.payments.get(payment_id)
        if payment is None or payment.clinic_id != clinic_id:
            return None
        return deepcopy(payment)

    def get_for_update(self, clinic_id: UUID, payment_id: UUID) -> Payment | None:
        """Return a detached payment after recording its lock."""
        if not self._supports_locking:
            return None
        self._state.lock_sequence.append("payment")
        return self.get(clinic_id, payment_id)


class WorkflowNumberGenerator(InvoiceNumberGenerator):
    """Allocate deterministic clinic/year invoice numbers in fake state."""

    def __init__(self, state: WorkflowState) -> None:
        """Bind numbering to shared fake state.

        Args:
            state: Mutable billing state.
        """
        self._state = state

    def next_number(self, clinic_id: UUID, year: int) -> str:
        """Increment and format a clinic/year sequence."""
        key = (clinic_id, year)
        value = self._state.counters.get(key, 0) + 1
        self._state.counters[key] = value
        return f"INV-{year:04d}-{value:07d}"


class WorkflowTransaction:
    """Restore all fake business/effect state when a command fails."""

    def __init__(
        self,
        state: WorkflowState,
        source: BillableVisitSource,
        *,
        fail_event: bool = False,
        supports_payment_locking: bool = True,
    ) -> None:
        """Bind repositories and transaction options to shared state.

        Args:
            state: Mutable synthetic billing state.
            source: Billable visit snapshot source.
            fail_event: Raise a persistence error when staging the outbox event.
            supports_payment_locking: Expose the reversal lock capability.
        """
        self._state = state
        self._source = source
        self._fail_event = fail_event
        self._supports_payment_locking = supports_payment_locking
        self._snapshot: WorkflowState | None = None
        self._committed = False

        self._receipts = WorkflowReceiptRepository(state)
        self._invoices = WorkflowInvoiceRepository(state)
        self._payments = WorkflowPaymentRepository(
            state,
            supports_locking=supports_payment_locking,
        )
        self._numbers = WorkflowNumberGenerator(state)

    def __enter__(self) -> Self:
        """Open a restorable transaction context."""
        self._snapshot = deepcopy(self._state)
        self._committed = False
        return self

    @property
    def billing_source(self) -> BillableVisitSource:
        """Return the synthetic billable visit source."""
        return self._source

    @property
    def invoices(self) -> InvoiceRepository:
        """Return the fake invoice repository."""
        return self._invoices

    @property
    def payments(self) -> PaymentRepository:
        """Return the fake payment repository."""
        return self._payments

    @property
    def numbers(self) -> InvoiceNumberGenerator:
        """Return the fake invoice number generator."""
        return self._numbers

    @property
    def receipts(self) -> ReceiptRepository:
        """Return the fake receipt repository."""
        return self._receipts

    def stage_audit(self, entry: object) -> None:
        """Stage an audit record in fake transaction state."""
        self._state.audit.append(deepcopy(entry))

    def stage_event(self, event: DomainEvent) -> None:
        """Stage an outbox event or inject a persistence failure."""
        if self._fail_event:
            raise PersistenceError(code="PERSISTENCE_ERROR", message_key="event.stage.failed")
        self._state.events.append(deepcopy(event))

    def commit(self) -> None:
        """Mark the fake transaction committed."""
        self._committed = True
        self._state.commits += 1

    def rollback(self) -> None:
        """Restore the detached pre-command snapshot."""
        if self._snapshot is None:
            return
        restored = deepcopy(self._snapshot)
        self._state.__dict__.update(restored.__dict__)
        self._committed = False

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Rollback unfinished commands and propagate exceptions."""
        del exc, traceback
        if exc_type is not None or not self._committed:
            self.rollback()


class WorkflowFactory:
    """Create transaction contexts over one synthetic state."""

    def __init__(
        self,
        state: WorkflowState,
        source: BillableVisitSource,
        *,
        fail_event: bool = False,
        supports_payment_locking: bool = True,
    ) -> None:
        """Bind factory configuration.

        Args:
            state: Shared mutable fake state.
            source: Billable visit source.
            fail_event: Whether every transaction fails while staging events.
            supports_payment_locking: Whether reversal locking is available.
        """
        self.state = state
        self.source = source
        self.fail_event = fail_event
        self.supports_payment_locking = supports_payment_locking

    def __call__(self, *, clinic_id: UUID) -> VisitTransaction:
        """Return a new clinic-scoped fake transaction."""
        del clinic_id
        return cast(
            "VisitTransaction",
            WorkflowTransaction(
                self.state,
                self.source,
                fail_event=self.fail_event,
                supports_payment_locking=self.supports_payment_locking,
            ),
        )
