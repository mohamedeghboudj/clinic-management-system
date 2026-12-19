"""Tests for merged M4 clinical and M5 billing platform composition."""

from __future__ import annotations

from unittest.mock import Mock
from uuid import UUID

from aiohttp import web

from clinic_management.bootstrap.connected_features import ConnectedFeatures
from clinic_management.infrastructure.persistence.transaction import Repositories


def _peer() -> tuple[Repositories, Mock]:
    """Build a complete peer repository bundle and connection double."""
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
    return repositories, connection


def _features() -> ConnectedFeatures:
    """Build a lazy feature composition with synthetic platform dependencies."""
    repositories, connection = _peer()
    del connection
    return ConnectedFeatures(
        Mock(return_value=repositories),
        Mock(),
        Mock(),
        Mock(),
        Mock(),
    )


def test_adapters_keep_visibility_closed_until_routes_are_bound() -> None:
    """A composition bundle denies event visibility before workflow construction."""
    features = _features()
    bundle = features.adapters()
    assert not bundle.visible(Mock(), "INVOICE_DRAFTED", UUID(int=902))
    assert not bundle.visible(Mock(), "CONSULTATION_FINALIZED", UUID(int=903))
    assert bundle.bind is not None
    assert bundle.routes is not None


def test_routes_bind_clinical_and_billing_factories() -> None:
    """The route factory exposes both feature route groups over shared transactions."""
    features = _features()
    routes = features.routes(Mock())
    assert len(routes) == 15
    assert features.visible(Mock(), "unknown", UUID(int=903)) is False
    assert all(isinstance(route, web.RouteDef) for route in routes)
