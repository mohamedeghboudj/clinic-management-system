"""Check the integrated API composition without a network or database dependency."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

from aiohttp import web

from clinic_management.api.platform import CORRELATION, PRINCIPAL
from clinic_management.bootstrap import visit
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.infrastructure.persistence.access import PostgresAccessRepository
from clinic_management.infrastructure.persistence.people import (
    PostgresPatientRepository,
    PostgresStaffRepository,
)
from clinic_management.infrastructure.persistence.receipts import receipt_from
from clinic_management.infrastructure.persistence.scheduling_repo import (
    PostgresAppointmentRepository,
    PostgresSchedulingResources,
)
from tests.support.m2_fixtures import make_secretary_principal, synthetic_policy


def test_visit_binds_unique_routes_and_shared_connection() -> None:
    """Bind all four features on a single connection and unique API paths."""
    actor = make_secretary_principal()
    runtime = MagicMock()
    conn = MagicMock()
    with (
        patch.object(visit, "load_server_settings"),
        patch.object(visit, "database", return_value=runtime),
        patch.object(visit, "SupabaseIdentityProvider") as provider,
    ):
        bundle = visit.adapters()
    assert provider.call_args.kwargs["algorithms"] == ("ES256",)
    assert bundle.identity is provider.return_value
    bound = bundle.bind(conn, actor.clinic_id)
    assert isinstance(bound.patients, PostgresPatientRepository)
    assert bound.patients.conn is conn
    tx = Mock(connection=conn, patients=bound.patients)
    conn.execute.return_value.fetchone.return_value = {"last_number": 7}
    assert visit._number(tx, actor.clinic_id) == "PAT-000008"
    assert isinstance(visit._resources(tx), PostgresSchedulingResources)
    conn.execute.return_value.fetchall.return_value = []
    assert visit._policy(tx, actor.clinic_id).grants == ()
    routes = list(bundle.routes(Mock()))
    pairs = {(route.method, route.path) for route in routes}
    assert len(routes) == len(pairs) == 28
    assert {
        ("GET", "/api/v1/me"),
        ("GET", "/api/v1/appointments/{appointment_id}/context"),
        ("GET", "/api/v1/consultations/{consultation_id}/billing-context"),
        ("GET", "/api/v1/invoices/{invoice_id}/payments"),
        ("POST", "/api/v1/appointments"),
        ("POST", "/api/v1/consultations"),
        ("POST", "/api/v1/invoices"),
    } <= pairs


def test_schedule_route_uses_middleware_actor_and_correlation() -> None:
    """Ignore user-controlled identity and preserve the platform correlation value."""
    actor = make_secretary_principal()
    correlation = uuid4()
    request = {PRINCIPAL: actor, CORRELATION: correlation}
    handler = AsyncMock(return_value={"items": []})
    result = asyncio.run(visit._schedule_route(handler)(request))
    handler.assert_awaited_once_with(request, actor, correlation)
    assert isinstance(result, web.Response)
    assert result.headers["Cache-Control"] == "no-store"


def test_current_policy_and_visibility_recheck_access() -> None:
    """Reject missing rows and changed permissions even after an earlier successful lookup."""
    actor = make_secretary_principal()
    runtime = MagicMock()
    bundle = visit.compose(runtime, Mock())
    entity = uuid4()
    scope = ResourceContext(
        clinic_id=actor.clinic_id,
        patient_id=entity,
        assigned_staff_ids=frozenset(),
        available_fields=frozenset({"display_name"}),
    )
    policy = visit.CurrentPolicy(runtime=runtime, grants=())
    with (
        patch.object(
            PostgresAccessRepository, "load_policy", return_value=synthetic_policy()
        ) as grants,
        patch.object(PostgresPatientRepository, "get") as patient,
        patch.object(PostgresAppointmentRepository, "get") as appointment,
        patch.object(PostgresStaffRepository, "get_doctor", return_value=None) as doctor,
    ):
        policy.require(actor, Permission.PATIENT_READ, scope)
        assert policy.allowed_fields(actor, Permission.PATIENT_READ, scope) == {"display_name"}
        patient.return_value = None
        assert not bundle.visible(actor, "PatientWorkflow.register", entity)
        patient.return_value = Mock()
        assert bundle.visible(actor, "PATIENT_REGISTERED", entity)
        grants.return_value = AccessPolicy(grants=())
        assert not bundle.visible(actor, "PATIENT_REGISTERED", entity)
        appointment.return_value = None
        assert not bundle.visible(actor, "BookingWorkflow.book", entity)
        appointment.return_value = Mock(patient_id=entity, doctor_id=uuid4())
        assert not bundle.visible(actor, "APPOINTMENT_BOOKED", entity)
        doctor.return_value = Mock(active=True, staff_id=actor.staff_id)
        grants.return_value = AccessPolicy(
            grants=(
                RoleGrant(
                    role=Role.SECRETARY,
                    permission=Permission.APPOINTMENT_READ,
                    scope=AccessScope.ASSIGNED,
                    fields=frozenset(),
                ),
            )
        )
        assert bundle.visible(actor, "APPOINTMENT_BOOKED", entity)
        doctor.return_value = Mock(active=True, staff_id=uuid4())
        assert not bundle.visible(actor, "APPOINTMENT_BOOKED", entity)
        assert not bundle.visible(actor, "UNKNOWN", entity)
        runtime.session.assert_called_with(actor.clinic_id)


def test_recovered_receipt_has_canonical_utc_wire_time() -> None:
    """Recover byte-equivalent timestamps even on a non-UTC database server."""
    row = {
        "command_key": uuid4(),
        "operation": "BillingWorkflow.pay",
        "result_id": uuid4(),
        "result_version": 2,
        "committed_at": datetime(2026, 1, 2, 1, tzinfo=timezone(timedelta(hours=1))),
    }
    recovered = receipt_from(row)
    assert recovered.committed_at.tzinfo is UTC
    assert recovered.committed_at.isoformat() == "2026-01-02T00:00:00+00:00"
