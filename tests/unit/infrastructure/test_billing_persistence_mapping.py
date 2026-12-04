"""Focused D2 tests for billing row mappings and SQL adapter boundaries."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.billing.enums import InvoiceStatus, PaymentMethod
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    PersistenceError,
    ValidationError,
)
from clinic_management.infrastructure.persistence.billing._mapping import (
    invoice_from_row,
    payment_from_row,
    reversal_from_row,
)
from clinic_management.infrastructure.persistence.billing.invoice import (
    PostgresInvoiceRepository,
    _decode_cursor,
    _encode_cursor,
    _uuid_from_row,
)
from clinic_management.infrastructure.persistence.billing.numbering import (
    PostgresInvoiceNumberGenerator,
    issuance_year,
)
from clinic_management.infrastructure.persistence.billing.payment import PostgresPaymentRepository
from clinic_management.infrastructure.persistence.billing.platform import bind_billing_repositories
from clinic_management.infrastructure.persistence.transaction import Repositories
from tests.support.billing_fixtures import (
    CASHIER_ID,
    CLINIC_ID,
    CONSULTATION_ID,
    FIXED_TIME,
    PATIENT_ID,
    PAYMENT_ID,
    PAYMENT_KEY,
    SERVICE_IDS,
    billing_snapshot,
    issued_invoice,
)
from tests.support.billing_fixtures import (
    payment as fixture_payment,
)


class FakeDriverError(Exception):
    """Represent a safe fake database-driver failure."""


class DuplicateDriverError(FakeDriverError):
    """Represent a duplicate-key driver failure."""

    sqlstate = "23505"


class FakeCursor:
    """Record SQL calls and return configured rows for adapter tests."""

    def __init__(
        self,
        rows: list[object] | None = None,
        rowcount: int = 1,
        error: Exception | None = None,
    ) -> None:
        """Create a cursor with deterministic result rows.

        Args:
            rows: Rows returned by successive fetch calls.
            rowcount: Affected-row count exposed after execute.
            error: Optional exception raised by execute.
        """
        self.rows = list(rows or [])
        self.rowcount = rowcount
        self.error = error
        self.statements: list[tuple[str, tuple[object, ...]]] = []

    def execute(self, statement: str, parameters: tuple[object, ...] = ()) -> object:
        """Record a parameterized SQL execution."""
        self.statements.append((statement, parameters))
        if self.error is not None:
            raise self.error
        return None

    def fetchone(self) -> object | None:
        """Return the next configured row."""
        return self.rows.pop(0) if self.rows else None

    def fetchall(self) -> list[object]:
        """Return all remaining configured rows."""
        rows = list(self.rows)
        self.rows.clear()
        return rows

    def close(self) -> None:
        """Close the fake cursor without changing recorded calls."""


class FakeConnection:
    """Provide cursors without implementing commit or rollback."""

    def __init__(self, cursors: list[FakeCursor]) -> None:
        """Bind a finite sequence of cursors to this fake connection.

        Args:
            cursors: Cursors returned in call order.
        """
        self.cursors = list(cursors)
        self.used_cursors: list[FakeCursor] = []

    def cursor(self) -> FakeCursor:
        """Return the next configured cursor."""
        if not self.cursors:
            raise RuntimeError("No fake cursor configured")
        cursor = self.cursors.pop(0)
        self.used_cursors.append(cursor)
        return cursor


def invoice_row(invoice_id: UUID, *, version: int = 3) -> tuple[object, ...]:
    """Build one positional invoice row in the adapter's documented order."""
    return (
        invoice_id,
        CLINIC_ID,
        PATIENT_ID,
        "DZD",
        InvoiceStatus.ISSUED.value,
        "INV-2026-0000001",
        FIXED_TIME,
        date(2026, 11, 15),
        None,
        None,
        version,
    )


def line_row(line_id: UUID, service_id: UUID, price: str) -> tuple[object, ...]:
    """Build one positional invoice-line row in persisted column order."""
    return (
        line_id,
        "Synthetic service",
        Decimal("1"),
        Decimal(price),
        Decimal("0.00"),
        Decimal("0"),
        service_id,
        CONSULTATION_ID,
    )


def payment_row() -> tuple[object, ...]:
    """Build one positional payment row in persisted column order."""
    return (
        PAYMENT_ID,
        CLINIC_ID,
        UUID(int=80),
        Decimal("400.00"),
        PaymentMethod.CASH.value,
        FIXED_TIME,
        CASHIER_ID,
        PAYMENT_KEY,
        None,
    )


def reversal_row() -> tuple[object, ...]:
    """Build one positional reversal row in persisted column order."""
    return (
        UUID(int=61),
        CLINIC_ID,
        PAYMENT_ID,
        Decimal("100.00"),
        "Synthetic correction",
        FIXED_TIME,
        CASHIER_ID,
        UUID(int=71),
    )


def test_billing_binder_replaces_only_shared_billing_slots() -> None:
    """The M5 binder keeps peer repositories and one supplied connection."""
    connection = FakeConnection([])
    peer = Mock()
    peer.return_value = Repositories(
        persons=Mock(),
        patients=Mock(),
        staff=Mock(),
        clinics=Mock(),
        rooms=Mock(),
        appointments=Mock(),
        clinical=Mock(),
        catalog=Mock(),
        invoices=Mock(),
        payments=Mock(),
        numbers=Mock(),
        billing_source=Mock(),
    )

    bound = bind_billing_repositories(peer)(connection, CLINIC_ID)  # type: ignore[arg-type]

    peer.assert_called_once_with(connection, CLINIC_ID)
    assert bound.persons is peer.return_value.persons
    assert isinstance(bound.invoices, PostgresInvoiceRepository)
    assert isinstance(bound.payments, PostgresPaymentRepository)
    assert bound.invoices._connection is connection
    assert bound.payments._connection is connection


def test_invoice_add_inserts_lines_in_order() -> None:
    """Invoice insertion stages each immutable line after its parent row."""
    connection = FakeConnection([FakeCursor(), FakeCursor(), FakeCursor()])
    repository = PostgresInvoiceRepository(connection)

    repository.add(issued_invoice(billing_snapshot()))

    assert len(connection.used_cursors) == 3
    assert "INSERT INTO clinic_app.invoice" in connection.used_cursors[0].statements[0][0]
    assert "position" in connection.used_cursors[1].statements[0][0]
    assert connection.used_cursors[1].statements[0][1][3] == 0
    assert connection.used_cursors[2].statements[0][1][3] == 1


def test_invoice_summary_rejects_patient_mismatch() -> None:
    """Summary reconstruction does not return an invoice for another patient."""
    connection = FakeConnection(
        [
            FakeCursor([invoice_row(UUID(int=80))]),
            FakeCursor([line_row(UUID(int=81), SERVICE_IDS[0], "700.00")]),
        ]
    )
    repository = PostgresInvoiceRepository(connection)

    with pytest.raises(ValidationError):
        repository._summary(UUID(int=80), CLINIC_ID, UUID(int=999))


def test_mapping_reconstructs_invoice_lines_in_storage_order() -> None:
    """Invoice mapping preserves exact amounts and source references."""
    invoice = invoice_from_row(
        invoice_row(UUID(int=80)),
        (
            line_row(UUID(int=81), SERVICE_IDS[0], "700.00"),
            line_row(UUID(int=82), SERVICE_IDS[1], "300.00"),
        ),
    )

    assert invoice.total().amount == Decimal("1000.00")
    assert tuple(line.source_service_id for line in invoice.lines()) == SERVICE_IDS
    assert invoice.version == 3


def test_mapping_reconstructs_payment_and_reversal() -> None:
    """Payment and reversal mappings preserve UUIDs, methods and exact amounts."""
    payment = payment_from_row(payment_row())
    reversal = reversal_from_row(reversal_row())

    assert payment.amount.amount == Decimal("400.00")
    assert payment.method is PaymentMethod.CASH
    assert reversal.payment_id == payment.id
    assert reversal.amount.amount == Decimal("100.00")


def test_invoice_repository_uses_clinic_scope_and_for_update() -> None:
    """Invoice reads use the tenant predicate and lock only when requested."""
    connection = FakeConnection(
        [
            FakeCursor([invoice_row(UUID(int=80))]),
            FakeCursor([line_row(UUID(int=81), SERVICE_IDS[0], "700.00")]),
            FakeCursor([invoice_row(UUID(int=80))]),
            FakeCursor([line_row(UUID(int=81), SERVICE_IDS[0], "700.00")]),
        ]
    )
    repository = PostgresInvoiceRepository(connection)

    assert repository.get(CLINIC_ID, UUID(int=80)) is not None
    assert repository.get_for_update(CLINIC_ID, UUID(int=80)) is not None
    read_sql = connection.used_cursors[0].statements[0][0]
    lock_sql = connection.used_cursors[2].statements[0][0]
    assert "clinic_id = %s AND id = %s" in read_sql
    assert "FOR UPDATE" not in read_sql
    assert "FOR UPDATE" in lock_sql


def test_invoice_repository_get_returns_none_for_invisible_row() -> None:
    """Scoped reads do not reconstruct an invoice missing from the tenant."""
    repository = PostgresInvoiceRepository(FakeConnection([FakeCursor([])]))

    assert repository.get(CLINIC_ID, UUID(int=999)) is None


def test_invoice_repository_rejects_malformed_candidate_version() -> None:
    """Candidate aggregates with a mismatched version are rejected safely."""
    invoice = issued_invoice(billing_snapshot())
    invoice.version = 1
    repository = PostgresInvoiceRepository(FakeConnection([]))

    with pytest.raises(ConcurrencyError):
        repository.save(invoice, expected_version=0)


def test_invoice_repository_stale_save_is_rejected() -> None:
    """A missing RETURNING row is translated into optimistic concurrency failure."""
    connection = FakeConnection([FakeCursor([], rowcount=0)])
    repository = PostgresInvoiceRepository(connection)
    invoice = issued_invoice(billing_snapshot())

    with pytest.raises(ConcurrencyError):
        repository.save(invoice, expected_version=0)
    with pytest.raises(ValidationError):
        repository.save(invoice, expected_version=-1)
    invoice.version = 1
    with pytest.raises(ConcurrencyError):
        repository.save(invoice, expected_version=0)


def test_payment_repository_adds_payment_and_reversal() -> None:
    """Payment adapter inserts immutable ledger rows without committing."""
    connection = FakeConnection([FakeCursor(), FakeCursor()])
    repository = PostgresPaymentRepository(connection)
    invoice = issued_invoice(billing_snapshot())
    posted = repository.add
    payment = fixture_payment(invoice)
    reversal = PaymentReversal(
        id=UUID(int=61),
        clinic_id=CLINIC_ID,
        payment_id=payment.id,
        amount=payment.amount,
        reason="Synthetic correction",
        reversed_at=FIXED_TIME,
        reversed_by=CASHIER_ID,
        idempotency_key=UUID(int=71),
    )

    posted(payment)
    repository.add_reversal(reversal)

    assert "INSERT INTO clinic_app.payment" in connection.used_cursors[0].statements[0][0]
    assert "INSERT INTO clinic_app.payment_reversal" in connection.used_cursors[1].statements[0][0]


def test_payment_repository_lookup_and_lock_paths() -> None:
    """Payment lookup and lock adapters preserve clinic-scoped SQL predicates."""
    connection = FakeConnection(
        [
            FakeCursor([payment_row()]),
            FakeCursor([payment_row()]),
            FakeCursor([]),
        ]
    )
    repository = PostgresPaymentRepository(connection)

    assert repository.get(CLINIC_ID, PAYMENT_ID) is not None
    assert repository.get_for_update(CLINIC_ID, PAYMENT_ID) is not None
    assert repository.get(CLINIC_ID, UUID(int=999)) is None
    assert "FOR UPDATE" in connection.used_cursors[1].statements[0][0]


def test_payment_repository_lists_scoped_rows() -> None:
    """Payment and reversal queries include both tenant and parent identifiers."""
    connection = FakeConnection([FakeCursor([payment_row()]), FakeCursor([reversal_row()])])
    repository = PostgresPaymentRepository(connection)

    payments = repository.list_for_invoice(CLINIC_ID, UUID(int=80))
    reversals = repository.list_reversals(CLINIC_ID, PAYMENT_ID)

    assert len(payments) == len(reversals) == 1
    assert "clinic_id = %s AND invoice_id = %s" in connection.used_cursors[0].statements[0][0]
    assert "clinic_id = %s AND payment_id = %s" in connection.used_cursors[1].statements[0][0]


def test_number_generator_allocates_inside_existing_transaction() -> None:
    """Number allocation uses the counter upsert and does not commit itself."""
    connection = FakeConnection([FakeCursor([(7,)])])
    generator = PostgresInvoiceNumberGenerator(connection)

    assert generator.next_number(CLINIC_ID, 2026) == "INV-2026-0000007"
    assert "ON CONFLICT" in connection.used_cursors[0].statements[0][0]


def test_number_generator_rejects_invalid_year_and_counter_row() -> None:
    """Malformed year or counter output fails without exposing driver details."""
    connection = FakeConnection([FakeCursor([(True,)])])
    generator = PostgresInvoiceNumberGenerator(connection)

    with pytest.raises(ValidationError):
        generator.next_number(CLINIC_ID, 99)
    with pytest.raises(ValidationError):
        generator.next_number(CLINIC_ID, 2026)
    with pytest.raises(ValidationError):
        issuance_year(datetime(2026, 11, 1))
    assert issuance_year(FIXED_TIME) == 2026


def test_invoice_list_for_patient_handles_empty_and_next_page() -> None:
    """Patient invoice paging handles an empty page without indexing a cursor."""
    connection = FakeConnection([FakeCursor([]), FakeCursor([])])
    repository = PostgresInvoiceRepository(connection)

    page = repository.list_for_patient(CLINIC_ID, PATIENT_ID, PageRequest(limit=1))
    cursor = _encode_cursor(clinic_id=CLINIC_ID, patient_id=PATIENT_ID, last_id=UUID(int=80))
    next_page = repository.list_for_patient(
        CLINIC_ID, PATIENT_ID, PageRequest(limit=1, cursor=cursor)
    )

    assert page.items == ()
    assert page.next_cursor is None
    assert next_page.items == ()


def test_invoice_summary_returns_current_ledger_projection() -> None:
    """Summary projection includes the current total, debt and version."""
    connection = FakeConnection(
        [
            FakeCursor([invoice_row(UUID(int=80))]),
            FakeCursor([line_row(UUID(int=81), SERVICE_IDS[0], "700.00")]),
            FakeCursor([payment_row()]),
            FakeCursor([]),
        ]
    )
    repository = PostgresInvoiceRepository(connection)

    summary = repository._summary(UUID(int=80), CLINIC_ID, PATIENT_ID)

    assert summary.total.amount == Decimal("700.00")
    assert summary.outstanding.amount == Decimal("300.00")
    assert summary.version == 3


def test_cursor_is_bound_to_clinic_and_patient() -> None:
    """Invoice cursors reject reuse across tenant or patient boundaries."""
    cursor = _encode_cursor(clinic_id=CLINIC_ID, patient_id=PATIENT_ID, last_id=UUID(int=80))

    assert _decode_cursor(cursor, clinic_id=CLINIC_ID, patient_id=PATIENT_ID) == UUID(int=80)
    with pytest.raises(ValidationError):
        _decode_cursor(cursor, clinic_id=UUID(int=999), patient_id=PATIENT_ID)
    with pytest.raises(ValidationError):
        _decode_cursor(cursor, clinic_id=CLINIC_ID, patient_id=UUID(int=999))
    with pytest.raises(ValidationError):
        _decode_cursor("not-a-cursor", clinic_id=CLINIC_ID, patient_id=PATIENT_ID)


def test_mapping_rejects_malformed_storage_row() -> None:
    """Malformed persisted values become safe persistence failures."""
    invalid = list(payment_row())
    invalid[3] = 400.5

    with pytest.raises(PersistenceError):
        payment_from_row(tuple(invalid))
    assert _uuid_from_row((UUID(int=80),)) == UUID(int=80)
    assert _uuid_from_row((str(UUID(int=81)),)) == UUID(int=81)
    with pytest.raises(ValidationError):
        _uuid_from_row(("invalid",))
    with pytest.raises(ValidationError):
        _uuid_from_row((1,))
