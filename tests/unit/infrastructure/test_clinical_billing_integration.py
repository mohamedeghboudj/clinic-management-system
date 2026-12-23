"""Focused tests for the composed M4 clinical and M5 billing adapters."""

from __future__ import annotations

from unittest.mock import Mock
from uuid import UUID

from clinic_management.infrastructure.persistence.billing.invoice import PostgresInvoiceRepository
from clinic_management.infrastructure.persistence.billing.numbering import (
    PostgresInvoiceNumberGenerator,
)
from clinic_management.infrastructure.persistence.billing.payment import PostgresPaymentRepository
from clinic_management.infrastructure.persistence.clinical_catalog import (
    PostgresBillableVisitSource,
    PostgresServiceCatalogRepository,
)
from clinic_management.infrastructure.persistence.clinical_repo import PostgresClinicalRepository
from clinic_management.infrastructure.persistence.integration import (
    bind_clinical_billing_repositories,
    bind_clinical_repositories,
)
from clinic_management.infrastructure.persistence.transaction import Repositories

CLINIC_ID = UUID(int=401)


def _peer() -> tuple[Repositories, Mock, object]:
    """Build a complete peer bundle and its connection for binder assertions."""
    connection = Mock()
    repositories = Repositories(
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
    return repositories, connection, connection


def test_clinical_binder_replaces_only_m4_slots() -> None:
    """M4 adapters share the peer connection and preserve non-M4 repositories."""
    repositories, connection, _ = _peer()
    peer = Mock(return_value=repositories)

    bound = bind_clinical_repositories(peer)(connection, CLINIC_ID)

    peer.assert_called_once_with(connection, CLINIC_ID)
    assert bound.persons is repositories.persons
    assert bound.appointments is repositories.appointments
    assert isinstance(bound.clinical, PostgresClinicalRepository)
    assert isinstance(bound.catalog, PostgresServiceCatalogRepository)
    assert isinstance(bound.billing_source, PostgresBillableVisitSource)
    assert bound.clinical.conn is connection
    assert bound.catalog.conn is connection
    assert bound.billing_source.conn is connection


def test_clinical_billing_binder_composes_all_feature_slots_on_one_connection() -> None:
    """The composed binder preserves peers and binds M4/M5 on one connection."""
    repositories, connection, _ = _peer()
    peer = Mock(return_value=repositories)

    bound = bind_clinical_billing_repositories(peer)(connection, CLINIC_ID)

    peer.assert_called_once_with(connection, CLINIC_ID)
    assert bound.persons is repositories.persons
    assert bound.appointments is repositories.appointments
    assert isinstance(bound.clinical, PostgresClinicalRepository)
    assert isinstance(bound.catalog, PostgresServiceCatalogRepository)
    assert isinstance(bound.billing_source, PostgresBillableVisitSource)
    assert isinstance(bound.invoices, PostgresInvoiceRepository)
    assert isinstance(bound.payments, PostgresPaymentRepository)
    assert isinstance(bound.numbers, PostgresInvoiceNumberGenerator)
    assert bound.invoices._connection is connection
    assert bound.payments._connection is connection
    assert bound.numbers._connection is connection
