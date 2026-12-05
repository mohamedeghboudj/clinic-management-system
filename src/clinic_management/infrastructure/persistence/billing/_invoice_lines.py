"""Invoice-line insert helper for the PostgreSQL invoice adapter."""

from __future__ import annotations

from clinic_management.domain.billing.invoice import Invoice
from clinic_management.infrastructure.persistence.billing._db import DbConnectionLike, execute


def insert_lines(connection: DbConnectionLike, invoice: Invoice) -> None:
    """Insert ordered immutable line snapshots for an already staged invoice.

    Args:
        connection: Active connection owned by the shared UnitOfWork.
        invoice: Invoice whose lines are inserted in aggregate order.
    """
    for position, line in enumerate(invoice.lines()):
        execute(
            connection,
            """
            INSERT INTO clinic_app.invoice_line
                (clinic_id, id, invoice_id, position, description, quantity,
                 unit_price, discount_amount, tax_rate, source_service_id,
                 source_consultation_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                invoice.clinic_id,
                line.line_id,
                invoice.id,
                position,
                line.description,
                line.quantity,
                line.unit_price.amount,
                line.discount_amount.amount,
                line.tax_rate,
                line.source_service_id,
                line.source_consultation_id,
            ),
        )
