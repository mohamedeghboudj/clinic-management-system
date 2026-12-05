"""M1 repository-bundle binding for the billing feature."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

from clinic_management.infrastructure.persistence.billing.invoice import PostgresInvoiceRepository
from clinic_management.infrastructure.persistence.billing.numbering import (
    PostgresInvoiceNumberGenerator,
)
from clinic_management.infrastructure.persistence.billing.payment import PostgresPaymentRepository
from clinic_management.infrastructure.persistence.postgres import Session
from clinic_management.infrastructure.persistence.transaction import Bind, Repositories


def bind_billing_repositories(base: Bind) -> Bind:
    """Wrap the shared binder with M5 billing adapters on its same connection.

    Args:
        base: Peer composition's binder for the non-billing repositories. It is
            called first so M2/M3/M4 retain ownership of their adapters and the
            M5 wrapper can preserve the clinical billing source.

    Returns:
        An M1-compatible binder suitable for ``FeatureAdapters.bind``.
    """

    def bind(connection: Session, clinic_id: UUID) -> Repositories:
        """Replace only billing slots in the peer-owned repository bundle."""
        repositories = base(connection, clinic_id)
        return replace(
            repositories,
            invoices=PostgresInvoiceRepository(connection),
            payments=PostgresPaymentRepository(connection),
            numbers=PostgresInvoiceNumberGenerator(connection),
        )

    return bind
