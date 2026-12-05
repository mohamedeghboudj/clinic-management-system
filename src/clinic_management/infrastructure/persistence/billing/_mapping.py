"""Database-row reconstruction for the billing domain aggregates."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from clinic_management.domain.billing.enums import InvoiceStatus, PaymentMethod
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.billing.invoice_line import InvoiceLine
from clinic_management.domain.billing.payment import Payment
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.domain.shared.errors import PersistenceError
from clinic_management.domain.shared.money import Money
from clinic_management.infrastructure.persistence.billing._db import row_value


def invoice_from_row(row: object, line_rows: Sequence[object]) -> Invoice:
    """Reconstruct an invoice and its ordered lines from database rows.

    Args:
        row: Invoice row in schema column order or mapping form.
        line_rows: Invoice-line rows in their persisted position order.

    Returns:
        A validated Invoice aggregate reconstructed from trusted storage.

    Raises:
        PersistenceError: If a stored row has an invalid shape or scalar type.
    """
    currency = _text(row_value(row, key="currency", index=3))
    lines = tuple(invoice_line_from_row(item, currency=currency) for item in line_rows)
    return Invoice(
        id=_uuid(row_value(row, key="id", index=0)),
        clinic_id=_uuid(row_value(row, key="clinic_id", index=1)),
        patient_id=_uuid(row_value(row, key="patient_id", index=2)),
        currency=currency,
        status=_enum(row_value(row, key="status", index=4), InvoiceStatus),
        number=_optional_text(row_value(row, key="number", index=5)),
        issued_at=_optional_datetime(row_value(row, key="issued_at", index=6)),
        due_on=_optional_date(row_value(row, key="due_on", index=7)),
        void_reason=_optional_text(row_value(row, key="void_reason", index=8)),
        voided_at=_optional_datetime(row_value(row, key="voided_at", index=9)),
        version=_nonnegative_int(row_value(row, key="version", index=10)),
        lines=lines,
    )


def invoice_line_from_row(row: object, *, currency: str) -> InvoiceLine:
    """Reconstruct one immutable invoice line from a database row.

    Args:
        row: Invoice-line row in schema column order or mapping form.
        currency: Currency stored on the owning invoice.

    Returns:
        A validated InvoiceLine snapshot.

    Raises:
        PersistenceError: If a stored row has an invalid shape or scalar type.
    """
    return InvoiceLine(
        line_id=_uuid(row_value(row, key="id", index=0)),
        description=_text(row_value(row, key="description", index=1)),
        quantity=_decimal(row_value(row, key="quantity", index=2)),
        unit_price=Money(
            amount=_decimal(row_value(row, key="unit_price", index=3)),
            currency=currency,
        ),
        discount_amount=Money(
            amount=_decimal(row_value(row, key="discount_amount", index=4)),
            currency=currency,
        ),
        tax_rate=_decimal(row_value(row, key="tax_rate", index=5)),
        source_service_id=_optional_uuid(row_value(row, key="source_service_id", index=6)),
        source_consultation_id=_optional_uuid(
            row_value(row, key="source_consultation_id", index=7)
        ),
    )


def payment_from_row(row: object) -> Payment:
    """Reconstruct one immutable payment from a database row.

    Args:
        row: Payment row in schema column order or mapping form.

    Returns:
        A validated Payment entity.

    Raises:
        PersistenceError: If a stored row has an invalid shape or scalar type.
    """
    return Payment(
        id=_uuid(row_value(row, key="id", index=0)),
        clinic_id=_uuid(row_value(row, key="clinic_id", index=1)),
        invoice_id=_uuid(row_value(row, key="invoice_id", index=2)),
        amount=Money(
            amount=_decimal(row_value(row, key="amount", index=3)),
            currency="DZD",
        ),
        method=_enum(row_value(row, key="method", index=4), PaymentMethod),
        received_at=_datetime(row_value(row, key="received_at", index=5)),
        received_by=_uuid(row_value(row, key="received_by", index=6)),
        idempotency_key=_uuid(row_value(row, key="idempotency_key", index=7)),
        external_reference=_optional_text(row_value(row, key="external_reference", index=8)),
    )


def reversal_from_row(row: object, *, currency: str = "DZD") -> PaymentReversal:
    """Reconstruct one immutable payment reversal from a database row.

    Args:
        row: Reversal row in schema column order or mapping form.
        currency: Currency of its parent invoice/payment.

    Returns:
        A validated PaymentReversal entity.

    Raises:
        PersistenceError: If a stored row has an invalid shape or scalar type.
    """
    return PaymentReversal(
        id=_uuid(row_value(row, key="id", index=0)),
        clinic_id=_uuid(row_value(row, key="clinic_id", index=1)),
        payment_id=_uuid(row_value(row, key="payment_id", index=2)),
        amount=Money(
            amount=_decimal(row_value(row, key="amount", index=3)),
            currency=currency,
        ),
        reason=_text(row_value(row, key="reason", index=4)),
        reversed_at=_datetime(row_value(row, key="reversed_at", index=5)),
        reversed_by=_uuid(row_value(row, key="reversed_by", index=6)),
        idempotency_key=_uuid(row_value(row, key="idempotency_key", index=7)),
    )


def _uuid(value: object) -> UUID:
    """Convert a stored UUID value or raise a safe persistence error."""
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as exc:
            raise _invalid_row() from exc
    raise _invalid_row()


def _optional_uuid(value: object) -> UUID | None:
    """Convert an optional stored UUID value."""
    return None if value is None else _uuid(value)


def _text(value: object) -> str:
    """Convert a required stored text value."""
    if not isinstance(value, str):
        raise _invalid_row()
    return value


def _optional_text(value: object) -> str | None:
    """Convert an optional stored text value."""
    return None if value is None else _text(value)


def _decimal(value: object) -> Decimal:
    """Convert a stored numeric value without accepting floating point."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value)
        except ArithmeticError as exc:
            raise _invalid_row() from exc
    raise _invalid_row()


def _datetime(value: object) -> datetime:
    """Convert a required stored timestamp value."""
    if not isinstance(value, datetime):
        raise _invalid_row()
    return value


def _optional_datetime(value: object) -> datetime | None:
    """Convert an optional stored timestamp value."""
    return None if value is None else _datetime(value)


def _optional_date(value: object) -> date | None:
    """Convert an optional stored date value."""
    if value is None:
        return None
    if not isinstance(value, date) or isinstance(value, datetime):
        raise _invalid_row()
    return value


def _nonnegative_int(value: object) -> int:
    """Convert a required nonnegative integer column."""
    if type(value) is not int or value < 0:
        raise _invalid_row()
    return value


def _enum[T: StrEnum](value: object, enum_type: type[T]) -> T:
    """Convert a stored enum value from a driver string or enum instance."""
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError as exc:
            raise _invalid_row() from exc
    raise _invalid_row()


def _invalid_row() -> PersistenceError:
    """Create the standard safe malformed-row failure."""
    return PersistenceError(code="PERSISTENCE_ERROR", message_key="persistence.row.invalid")
