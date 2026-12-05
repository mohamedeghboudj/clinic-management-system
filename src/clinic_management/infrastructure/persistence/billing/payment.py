"""PostgreSQL payment and reversal repositories."""

from __future__ import annotations

from uuid import UUID

from clinic_management.application.ports.billing import PaymentRepository
from clinic_management.domain.billing.payment import Payment
from clinic_management.domain.billing.reversal import PaymentReversal
from clinic_management.infrastructure.persistence.billing._db import (
    DbConnectionLike,
    execute,
    fetch_all,
    fetch_one,
)
from clinic_management.infrastructure.persistence.billing._mapping import (
    payment_from_row,
    reversal_from_row,
)


class PostgresPaymentRepository(PaymentRepository):
    """Persist immutable clinic-scoped payments and reversals."""

    def __init__(self, connection: DbConnectionLike) -> None:
        """Bind the repository to a caller-owned active transaction.

        Args:
            connection: Connection supplied by the shared UnitOfWork.
        """
        self._connection = connection

    def list_for_invoice(self, clinic_id: UUID, invoice_id: UUID) -> tuple[Payment, ...]:
        """Return payments ordered by receipt time and identifier.

        Args:
            clinic_id: Trusted tenant identifier.
            invoice_id: Invoice identifier within that tenant.

        Returns:
            Immutable tuple of posted payments.
        """
        rows = fetch_all(
            self._connection,
            """
            SELECT id, clinic_id, invoice_id, amount, method, received_at,
                   received_by, idempotency_key, external_reference
            FROM clinic_app.payment
            WHERE clinic_id = %s AND invoice_id = %s
            ORDER BY received_at, id
            """,
            (clinic_id, invoice_id),
        )
        return tuple(payment_from_row(row) for row in rows)

    def list_reversals(self, clinic_id: UUID, payment_id: UUID) -> tuple[PaymentReversal, ...]:
        """Return reversals ordered by timestamp and identifier.

        Args:
            clinic_id: Trusted tenant identifier.
            payment_id: Payment identifier within that tenant.

        Returns:
            Immutable tuple of payment reversals.
        """
        rows = fetch_all(
            self._connection,
            """
            SELECT id, clinic_id, payment_id, amount, reason, reversed_at,
                   reversed_by, idempotency_key
            FROM clinic_app.payment_reversal
            WHERE clinic_id = %s AND payment_id = %s
            ORDER BY reversed_at, id
            """,
            (clinic_id, payment_id),
        )
        return tuple(reversal_from_row(row) for row in rows)

    def get_reversal(self, clinic_id: UUID, reversal_id: UUID) -> PaymentReversal | None:
        """Load a reversal without exposing rows from another clinic.

        Args:
            clinic_id: Trusted tenant identifier.
            reversal_id: Reversal identifier within that tenant.

        Returns:
            The reversal, or ``None`` when it is not visible.
        """
        row = fetch_one(
            self._connection,
            """
            SELECT id, clinic_id, payment_id, amount, reason, reversed_at,
                   reversed_by, idempotency_key
            FROM clinic_app.payment_reversal
            WHERE clinic_id = %s AND id = %s
            """,
            (clinic_id, reversal_id),
        )
        return None if row is None else reversal_from_row(row)

    def add(self, payment: Payment) -> None:
        """Insert one immutable payment into the active transaction.

        Args:
            payment: Validated payment record to stage.
        """
        execute(
            self._connection,
            """
            INSERT INTO clinic_app.payment
                (clinic_id, id, invoice_id, amount, method, received_at,
                 received_by, idempotency_key, external_reference)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                payment.clinic_id,
                payment.id,
                payment.invoice_id,
                payment.amount.amount,
                payment.method.value,
                payment.received_at,
                payment.received_by,
                payment.idempotency_key,
                payment.external_reference,
            ),
        )

    def add_reversal(self, reversal: PaymentReversal) -> None:
        """Insert one immutable payment reversal into the active transaction.

        Args:
            reversal: Validated reversal record to stage.
        """
        execute(
            self._connection,
            """
            INSERT INTO clinic_app.payment_reversal
                (clinic_id, id, payment_id, amount, reason, reversed_at,
                 reversed_by, idempotency_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                reversal.clinic_id,
                reversal.id,
                reversal.payment_id,
                reversal.amount.amount,
                reversal.reason,
                reversal.reversed_at,
                reversal.reversed_by,
                reversal.idempotency_key,
            ),
        )

    def get_by_key(self, clinic_id: UUID, actor_id: UUID, key: UUID) -> Payment | None:
        """Return a payment recorded by an actor under an idempotency key.

        Args:
            clinic_id: Trusted tenant identifier.
            actor_id: Trusted membership/account identifier.
            key: Client command key.

        Returns:
            The matching payment, or None if no payment is visible.
        """
        row = fetch_one(
            self._connection,
            """
            SELECT id, clinic_id, invoice_id, amount, method, received_at,
                   received_by, idempotency_key, external_reference
            FROM clinic_app.payment
            WHERE clinic_id = %s AND received_by = %s AND idempotency_key = %s
            """,
            (clinic_id, actor_id, key),
        )
        return None if row is None else payment_from_row(row)

    def get(self, clinic_id: UUID, payment_id: UUID) -> Payment | None:
        """Load a payment without a lock to discover its parent invoice.

        Args:
            clinic_id: Trusted tenant identifier.
            payment_id: Payment identifier within that tenant.

        Returns:
            The payment, or None when it is not visible in the clinic.
        """
        row = fetch_one(
            self._connection,
            """
            SELECT id, clinic_id, invoice_id, amount, method, received_at,
                   received_by, idempotency_key, external_reference
            FROM clinic_app.payment
            WHERE clinic_id = %s AND id = %s
            """,
            (clinic_id, payment_id),
        )
        return None if row is None else payment_from_row(row)

    def get_for_update(self, clinic_id: UUID, payment_id: UUID) -> Payment | None:
        """Load and lock a payment for reversal within the active transaction.

        This helper is intentionally not added to the shared public protocol in
        this checkpoint because the published port does not yet expose it.

        Args:
            clinic_id: Trusted tenant identifier.
            payment_id: Payment identifier within that tenant.

        Returns:
            The locked payment, or None when it is not visible.
        """
        row = fetch_one(
            self._connection,
            """
            SELECT id, clinic_id, invoice_id, amount, method, received_at,
                   received_by, idempotency_key, external_reference
            FROM clinic_app.payment
            WHERE clinic_id = %s AND id = %s
            FOR UPDATE
            """,
            (clinic_id, payment_id),
        )
        return None if row is None else payment_from_row(row)
