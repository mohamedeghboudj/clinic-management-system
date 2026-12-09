"""Transactional clinic/year invoice-number allocation."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from clinic_management.application.ports.billing import InvoiceNumberGenerator
from clinic_management.domain.shared.errors import ValidationError
from clinic_management.infrastructure.persistence.billing._db import (
    DbConnectionLike,
    fetch_one,
    row_value,
)


class PostgresInvoiceNumberGenerator(InvoiceNumberGenerator):
    """Allocate sequential invoice numbers on the caller's active transaction."""

    def __init__(self, connection: DbConnectionLike) -> None:
        """Bind number allocation to a caller-owned database connection.

        Args:
            connection: Connection supplied by the shared UnitOfWork.
        """
        self._connection = connection

    def next_number(self, clinic_id: UUID, year: int) -> str:
        """Atomically increment a clinic/year counter and format its number.

        Args:
            clinic_id: Trusted clinic identifier.
            year: Four-digit calendar year.

        Returns:
            A deterministic clinic-scoped invoice number in ``INV-YYYY-NNNN``
            format. The sequence is committed only with the surrounding UoW.

        Raises:
            ValidationError: If the year is not a four-digit integer or the
                counter exceeds the supported display range.
        """
        if type(year) is not int or not 1_000 <= year <= 9_999:
            raise ValidationError(code="INVALID_VALUE", message_key="invoice.year.invalid")
        row = fetch_one(
            self._connection,
            """
            INSERT INTO clinic_app.invoice_counter (clinic_id, year, last_value)
            VALUES (%s, %s, 1)
            ON CONFLICT (clinic_id, year)
            DO UPDATE SET last_value = clinic_app.invoice_counter.last_value + 1
            RETURNING last_value
            """,
            (clinic_id, year),
        )
        try:
            sequence_value = row_value(row, key="last_value", index=0)
        except Exception as exc:
            raise ValidationError(
                code="INVALID_VALUE", message_key="invoice.counter.invalid"
            ) from exc
        if type(sequence_value) is not int:
            raise ValidationError(code="INVALID_VALUE", message_key="invoice.counter.invalid")
        sequence = sequence_value
        if not 1 <= sequence <= 9_999_999:
            raise ValidationError(code="INVALID_VALUE", message_key="invoice.counter.exhausted")
        return f"INV-{year:04d}-{sequence:07d}"


def issuance_year(value: datetime) -> int:
    """Return the calendar year from an aware issuance timestamp.

    Args:
        value: Authoritative invoice issuance timestamp.

    Returns:
        The four-digit calendar year.

    Raises:
        ValidationError: If the timestamp is naive or not a datetime.
    """
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(code="INVALID_VALUE", message_key="invoice.issued_at.invalid")
    return value.year
