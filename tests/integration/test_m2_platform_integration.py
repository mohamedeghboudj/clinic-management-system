"""Integration tests verifying M2 workflows on M1's transaction and HTTP platform."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from clinic_management.api.people import patient_routes
from clinic_management.api.platform import make_app
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.application.people import PatientService
from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.patients import PatientApiClient
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConflictError,
    PermissionDeniedError,
)
from clinic_management.infrastructure.persistence.postgres import Database
from clinic_management.infrastructure.persistence.transaction import PostgresTransactions
from scripts import check_hosted_identity
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    FIXED_NOW,
    make_secretary_principal,
    synthetic_policy,
)
from tests.unit.application.test_patient_workflow import _FakeStore


async def _exercise_connected_patient_flow() -> None:
    """Exercise VisitClient -> PatientApiClient -> PlatformHTTP -> PatientService."""
    store = _FakeStore()
    service = PatientService(
        transactions=store,
        ids=SequenceIdGenerator([uuid4() for _ in range(30)]),
        clock=FrozenClock(current=FIXED_NOW),
        policy_for=lambda _tx, _clinic: synthetic_policy(),
    )
    secretary = make_secretary_principal()

    class _Resolver:
        """Fake Resolver matching PlatformHTTP's protocol."""

        def resolve_principal(self, token: str, *, clinic_id: UUID, at: datetime) -> Principal:
            """Return secretary for valid token, else raise AuthenticationError."""
            if token == "valid-token":
                if clinic_id != secretary.clinic_id:
                    raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")
                return secretary
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")

    healthy = ComponentHealth(
        component="backend", status=HealthStatus.OK, checked_at=datetime.now(UTC), code=None
    )
    gateway = ConnectedGateway(
        lambda: healthy,
        lambda _p, _k: None,
        lambda _p, _op, _res: True,
        lambda _c: 0,
        lambda _c, _a: [],
    )
    app = make_app(gateway, _Resolver(), patient_routes(service))

    async with TestServer(app) as server, ClientSession() as http_session:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(check_hosted_identity, "DEVELOPMENT_API", str(server.make_url("/api/v1")))
            await check_hosted_identity.verify_staff(
                secretary.clinic_id, next(iter(secretary.roles)), "valid-token"
            )
        settings = DesktopSettings(
            api_base_url=str(server.make_url("/api/v1")),
            request_timeout_seconds=5.0,
            locale="en",
            allow_insecure_localhost=True,
        )
        token_box = {"value": "valid-token"}
        visit_client = VisitClient(
            settings=settings,
            session=http_session,
            token=lambda: token_box["value"],
            clinic_id=CLINIC_A_ID,
        )
        patient_client = PatientApiClient(visit_client)

        key = uuid4()
        receipt = await patient_client.register(
            given_name="Ines",
            family_name="Boudiaf",
            contact=ContactInfo(phone="+213555090909"),
            birth_date=None,
            key=key,
        )
        assert receipt.operation == "PatientWorkflow.register"

        page = await patient_client.search("Ines", page=PageRequest(limit=10))
        assert len(page.items) == 1
        assert page.items[0].patient_id == receipt.resource_id

        with pytest.raises(ConflictError):
            await patient_client.register(
                given_name="Different",
                family_name="Payload",
                contact=ContactInfo(),
                birth_date=None,
                key=key,
            )

        token_box["value"] = "expired-token"
        with pytest.raises(AuthenticationError):
            await patient_client.search("Ines", page=PageRequest(limit=10))


def test_m2_connected_loopback_integration() -> None:
    """Verify M2 desktop client, HTTP routes, and workflow on M1's HTTP boundary."""
    asyncio.run(_exercise_connected_patient_flow())


def test_m1_single_transaction_connection_and_rollback() -> None:
    """Verify M1 PostgresTransactions binds one connection and rolls back on failure."""
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = None
    repos = MagicMock()
    bind = MagicMock(return_value=repos)
    factory = PostgresTransactions(Database(lambda: conn), bind)

    with pytest.raises(RuntimeError, match="boom"):
        with factory(clinic_id=CLINIC_A_ID) as tx:
            bind.assert_called_once_with(conn, CLINIC_A_ID)
            assert tx.persons is repos.persons
            raise RuntimeError("boom")

    conn.commit.assert_not_called()
    conn.close.assert_called_once()
