"""PostgreSQL invoice aggregate and patient-summary repository."""

from __future__ import annotations

import base64
import binascii
import json
from uuid import UUID

from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.ports.billing import InvoiceRepository
from clinic_management.domain.billing.balance import calculate_balance
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.shared.errors import ConcurrencyError, ValidationError
from clinic_management.infrastructure.persistence.billing._db import (
    DbConnection,
    execute,
    execute_returning,
    fetch_all,
    fetch_one,
    row_value,
)
from clinic_management.infrastructure.persistence.billing._invoice_lines import insert_lines
from clinic_management.infrastructure.persistence.billing._mapping import invoice_from_row
from clinic_management.infrastructure.persistence.billing._sql import (
    INVOICE_SELECT,
    INVOICE_SELECT_FOR_UPDATE,
    LINE_SELECT,
)
from clinic_management.infrastructure.persistence.billing.payment import PostgresPaymentRepository


class PostgresInvoiceRepository(InvoiceRepository):
    """Persist clinic-scoped invoice aggregates on an existing transaction."""

    def __init__(self, connection: DbConnection) -> None:
        """Bind this repository to a caller-owned active database connection.

        Args:
            connection: Connection whose transaction lifecycle is owned by the
                shared UnitOfWork; this adapter never commits or rolls back it.
        """
        self._connection = connection
        self._payments = PostgresPaymentRepository(connection)

    def get(self, clinic_id: UUID, invoice_id: UUID) -> Invoice | None:
        """Load an invoice and ordered lines without acquiring a row lock.

        Args:
            clinic_id: Trusted tenant identifier.
            invoice_id: Invoice identifier.

        Returns:
            The scoped invoice, or None when it is not visible in the clinic.
        """
        return self._load(clinic_id, invoice_id, for_update=False)

    def get_for_update(self, clinic_id: UUID, invoice_id: UUID) -> Invoice | None:
        """Load and lock an invoice for the current transaction.

        Args:
            clinic_id: Trusted tenant identifier.
            invoice_id: Invoice identifier to lock.

        Returns:
            The locked scoped invoice, or None when it is not visible.
        """
        return self._load(clinic_id, invoice_id, for_update=True)

    def add(self, invoice: Invoice) -> None:
        """Insert an invoice and its ordered immutable line snapshots.

        Args:
            invoice: New invoice aggregate to stage in the active transaction.
        """
        execute(
            self._connection,
            """
            INSERT INTO clinic_app.invoice
                (clinic_id, id, patient_id, currency, status, number,
                 issued_at, due_on, void_reason, voided_at, version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                invoice.clinic_id,
                invoice.id,
                invoice.patient_id,
                invoice.currency,
                invoice.status.value,
                invoice.number,
                invoice.issued_at,
                invoice.due_on,
                invoice.void_reason,
                invoice.voided_at,
                invoice.version,
            ),
        )
        insert_lines(self._connection, invoice)

    def save(self, invoice: Invoice, *, expected_version: int) -> None:
        """Update invoice state with an optimistic version predicate.

        Args:
            invoice: Candidate aggregate whose current version is expected_version.
            expected_version: Version observed by the caller before mutation.

        Raises:
            ConcurrencyError: If the row is missing or its version is stale.
            ValidationError: If the expected version is malformed or differs
                from the candidate aggregate version.
        """
        _require_version(expected_version)
        if invoice.version != expected_version:
            raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
        row = execute_returning(
            self._connection,
            """
            UPDATE clinic_app.invoice
            SET patient_id = %s,
                currency = %s,
                status = %s,
                number = %s,
                issued_at = %s,
                due_on = %s,
                void_reason = %s,
                voided_at = %s,
                version = version + 1
            WHERE clinic_id = %s AND id = %s AND version = %s
            RETURNING version
            """,
            (
                invoice.patient_id,
                invoice.currency,
                invoice.status.value,
                invoice.number,
                invoice.issued_at,
                invoice.due_on,
                invoice.void_reason,
                invoice.voided_at,
                invoice.clinic_id,
                invoice.id,
                expected_version,
            ),
        )
        if row is None:
            raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")

    def list_for_patient(
        self,
        clinic_id: UUID,
        patient_id: UUID,
        page: PageRequest,
    ) -> Page[InvoiceSummary]:
        """Return a stable clinic/patient page of invoice summaries.

        Args:
            clinic_id: Trusted tenant identifier.
            patient_id: Patient identifier within that tenant.
            page: Bounded page request with an opaque clinic-bound cursor.

        Returns:
            Deterministically ordered invoice summaries and an optional cursor.
        """
        last_id = _decode_cursor(page.cursor, clinic_id=clinic_id, patient_id=patient_id)
        if last_id is None:
            rows = fetch_all(
                self._connection,
                """
                SELECT id
                FROM clinic_app.invoice
                WHERE clinic_id = %s AND patient_id = %s
                ORDER BY id
                LIMIT %s
                """,
                (clinic_id, patient_id, page.limit + 1),
            )
        else:
            rows = fetch_all(
                self._connection,
                """
                SELECT id
                FROM clinic_app.invoice
                WHERE clinic_id = %s AND patient_id = %s AND id > %s
                ORDER BY id
                LIMIT %s
                """,
                (clinic_id, patient_id, last_id, page.limit + 1),
            )
        ids = tuple(_uuid_from_row(row) for row in rows)
        has_next = len(ids) > page.limit
        visible_ids = ids[: page.limit]
        summaries = tuple(
            self._summary(invoice_id, clinic_id, patient_id) for invoice_id in visible_ids
        )
        next_cursor = (
            _encode_cursor(clinic_id=clinic_id, patient_id=patient_id, last_id=visible_ids[-1])
            if has_next and visible_ids
            else None
        )
        return Page(items=summaries, next_cursor=next_cursor)

    def _load(self, clinic_id: UUID, invoice_id: UUID, *, for_update: bool) -> Invoice | None:
        """Load one invoice row and its ordered line rows."""
        statement = INVOICE_SELECT_FOR_UPDATE if for_update else INVOICE_SELECT
        row = fetch_one(
            self._connection,
            statement,
            (clinic_id, invoice_id),
        )
        if row is None:
            return None
        lines = fetch_all(self._connection, LINE_SELECT, (clinic_id, invoice_id))
        return invoice_from_row(row, lines)

    def _summary(self, invoice_id: UUID, clinic_id: UUID, patient_id: UUID) -> InvoiceSummary:
        """Load one authorized invoice and derive its current summary."""
        invoice = self.get(clinic_id, invoice_id)
        if invoice is None or invoice.patient_id != patient_id:
            raise ValidationError(code="INVALID_VALUE", message_key="invoice.patient.mismatch")
        payments = self._payments.list_for_invoice(clinic_id, invoice_id)
        reversals = tuple(
            reversal
            for payment in payments
            for reversal in self._payments.list_reversals(clinic_id, payment.id)
        )
        balance = calculate_balance(invoice, payments, reversals)
        return InvoiceSummary(
            invoice_id=invoice.id,
            patient_id=invoice.patient_id,
            number=invoice.number,
            status=invoice.status,
            total=balance.total,
            outstanding=balance.outstanding,
            due_on=invoice.due_on,
            version=invoice.version,
        )


def _require_version(value: int) -> None:
    """Validate an optimistic version supplied to a repository mutation."""
    if type(value) is not int or value < 0:
        raise ValidationError(code="INVALID_VALUE", message_key="entity.version.invalid")


def _uuid_from_row(row: object) -> UUID:
    """Read an invoice ID from a positional or mapping result row."""
    value = row_value(row, key="id", index=0)
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as exc:
            raise ValidationError(
                code="INVALID_VALUE", message_key="paging.cursor.invalid"
            ) from exc
    raise ValidationError(code="INVALID_VALUE", message_key="persistence.row.invalid")


def _encode_cursor(*, clinic_id: UUID, patient_id: UUID, last_id: UUID) -> str:
    """Encode a bounded cursor bound to its tenant, patient and sort key."""
    payload = json.dumps(
        {
            "clinic_id": str(clinic_id),
            "patient_id": str(patient_id),
            "last_id": str(last_id),
            "version": 1,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None, *, clinic_id: UUID, patient_id: UUID) -> UUID | None:
    """Decode and validate a clinic/patient-bound invoice cursor."""
    if cursor is None:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(decoded.decode("ascii"))
        if (
            payload.get("version") != 1
            or payload.get("clinic_id") != str(clinic_id)
            or payload.get("patient_id") != str(patient_id)
        ):
            raise ValueError
        return UUID(payload["last_id"])
    except (
        ValueError,
        TypeError,
        KeyError,
        UnicodeError,
        binascii.Error,
        json.JSONDecodeError,
    ) as exc:
        raise ValidationError(
            code="INVALID_VALUE", message_key="paging.cursor.invalid"
        ) from exc
