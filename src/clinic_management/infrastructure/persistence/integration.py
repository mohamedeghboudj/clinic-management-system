"""Composition helpers for the merged M1, M4 and M5 persistence adapters."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

from clinic_management.infrastructure.persistence.billing.platform import bind_billing_repositories
from clinic_management.infrastructure.persistence.clinical_catalog import bind_clinical_adapters
from clinic_management.infrastructure.persistence.postgres import Session
from clinic_management.infrastructure.persistence.transaction import Bind, Repositories


def bind_clinical_repositories(base: Bind) -> Bind:
    """Wrap a peer binder with M4 clinical adapters on its connection.

    Args:
        base: Complete peer binder for repositories outside M4.

    Returns:
        A binder replacing only the clinical, catalogue and billing-source slots.
    """

    def bind(connection: Session, clinic_id: UUID) -> Repositories:
        """Construct M4 adapters after the peer bundle is bound."""
        repositories = base(connection, clinic_id)
        clinical, catalog, billing_source = bind_clinical_adapters(connection, clinic_id)
        return replace(
            repositories,
            clinical=clinical,
            catalog=catalog,
            billing_source=billing_source,
        )

    return bind


def bind_clinical_billing_repositories(base: Bind) -> Bind:
    """Compose M4 clinical and M5 billing adapters over one M1 connection.

    Args:
        base: Complete peer binder for repositories outside M4 and M5.

    Returns:
        A complete binder preserving peer adapters and replacing only the
        clinical, catalogue, billing-source and billing persistence slots.
    """
    return bind_billing_repositories(bind_clinical_repositories(base))
