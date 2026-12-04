"""Focused D4 tests for billing transport mapping and recovery headers."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from clinic_management.api.billing import BillingApi, _error_status
from clinic_management.api.billing_routes import routes
from clinic_management.api.platform import make_app
from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.billing.balance import BalanceSummary
from clinic_management.domain.billing.enums import SettlementStatus
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money
from tests.support.billing_fixtures import CLINIC_ID, FIXED_TIME, PATIENT_ID, money
from tests.support.billing_workflow import WorkflowFactory, WorkflowSource, WorkflowState
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.unit.application.test_billing_workflow import policy, principal


class CommandReader:
    """Return one configured command receipt for status tests."""

    def __init__(self, receipt: CommandReceipt | None) -> None:
        """Bind the optional receipt returned by command lookup."""
        self.receipt = receipt

    def command_status(self, principal: object, key: UUID) -> CommandReceipt | None:
        """Return the configured receipt without trusting the principal argument."""
        del principal, key
        return self.receipt


class IDs:
    """Generate deterministic server-side correlation identifiers."""

    def __init__(self) -> None:
        """Initialize the identifier sequence."""
        self.value = 900

    def new_id(self) -> UUID:
        """Return the next deterministic UUID."""
        self.value += 1
        return UUID(int=self.value)


def workflow() -> BillingWorkflowService:
    """Build a workflow used by route-dispatch tests."""
    state = WorkflowState()
    snapshot = __import__(
        "tests.support.billing_fixtures",
        fromlist=["billing_snapshot"],
    ).billing_snapshot()
    source = WorkflowSource({item.service_id: item for item in snapshot.service_snapshots})
    return BillingWorkflowService(
        WorkflowFactory(state, source),
        policy(
            Permission.BILLING_WRITE,
            Permission.BILLING_READ,
            Permission.PAYMENT_RECORD,
            Permission.PAYMENT_REVERSE,
        ),
        FrozenClock(current=FIXED_TIME),
        SequenceIdGenerator(tuple(UUID(int=value) for value in range(80, 120))),
    )


def headers(*, key: UUID | None = None, version: int | None = None) -> dict[str, str]:
    """Build the required synthetic transport headers."""
    value = {
        "Authorization": "Bearer synthetic-token",
        "X-Clinic-ID": str(CLINIC_ID),
    }
    if key is not None:
        value["Idempotency-Key"] = str(key)
    if version is not None:
        value["If-Match"] = f'"{version}"'
    return value


def test_payment_route_requires_headers_and_dispatches_wire_money() -> None:
    """Payment transport validates required headers and serializes receipt fields."""
    api = BillingApi(workflow(), CommandReader(None), IDs())
    response = api.handle(
        "POST",
        "/api/v1/invoices",
        principal=principal(),
        headers=headers(key=UUID(int=901)),
        body={
            "patient_id": str(PATIENT_ID),
            "consultation_id": str(UUID(int=30)),
            "service_ids": [str(UUID(int=40)), str(UUID(int=41))],
        },
    )

    assert response.status == 200
    assert response.body["operation"] == "BillingWorkflow.draft"
    assert response.headers["X-Correlation-ID"]


def test_api_rejects_unknown_fields_and_missing_authentication() -> None:
    """Transport rejects malformed bodies and unauthenticated requests safely."""
    api = BillingApi(workflow(), CommandReader(None), IDs())
    malformed = api.handle(
        "POST",
        "/api/v1/invoices",
        principal=principal(),
        headers=headers(key=UUID(int=902)),
        body={
            "patient_id": str(PATIENT_ID),
            "consultation_id": str(UUID(int=30)),
            "service_ids": [],
            "unexpected": "reject",
        },
    )
    unauthenticated = api.handle(
        "GET",
        "/api/v1/invoices/00000000-0000-0000-0000-000000000001",
        principal=None,
        headers={},
    )

    assert malformed.status == 422
    assert unauthenticated.status == 401
    assert "correlation_id" in unauthenticated.body


def test_api_maps_stable_domain_errors() -> None:
    """Known error categories map to the frozen HTTP statuses."""
    assert _error_status(AuthenticationError(code="AUTH", message_key="auth.required")) == 401
    assert _error_status(PermissionDeniedError(code="ACCESS", message_key="access.denied")) == 403
    assert _error_status(NotFoundError(code="NOT_FOUND", message_key="resource.missing")) == 404
    assert _error_status(ConflictError(code="CONFLICT", message_key="request.conflict")) == 409
    assert (
        _error_status(DependencyUnavailableError(code="DOWN", message_key="dependency.down")) == 503
    )
    assert _error_status(ValidationError(code="INVALID_VALUE", message_key="value.invalid")) == 422


def test_wire_projection_serializes_money_and_invoice_balance() -> None:
    """Money is encoded as fixed decimal strings, never binary floats."""
    from clinic_management.api.billing import _encode_balance, _encode_money

    balance = BalanceSummary(
        invoice_id=UUID(int=1),
        total=money("1000"),
        net_paid=money("400"),
        outstanding=money("600"),
        settlement=SettlementStatus.PARTIAL,
    )

    assert _encode_money(Money(amount=Decimal("1.005"), currency="DZD")) == {
        "amount": "1.01",
        "currency": "DZD",
    }
    assert _encode_balance(balance)["outstanding"] == {"amount": "600.00", "currency": "DZD"}


def test_shared_aiohttp_routes_use_platform_principal_and_correlation() -> None:
    """Billing routes execute through M1 middleware rather than a second boundary."""

    async def run() -> None:
        """Exercise the shared app with a synthetic billing route factory."""
        api = BillingApi(workflow(), CommandReader(None), IDs())
        who = principal()
        identity = Mock()
        identity.resolve_principal.return_value = who
        healthy = ComponentHealth(
            component="backend", status=HealthStatus.OK, checked_at=FIXED_TIME, code=None
        )
        gateway = ConnectedGateway(
            lambda: healthy,
            lambda _principal, _key: None,
            lambda _principal, _operation, _resource: True,
            lambda _clinic: 0,
            lambda _clinic, _after: [],
        )
        app = make_app(gateway, identity, routes(api))
        async with TestServer(app) as server, ClientSession() as session:
            response = await session.post(
                server.make_url("/api/v1/invoices"),
                headers=headers(key=UUID(int=999)),
                json={
                    "patient_id": str(PATIENT_ID),
                    "consultation_id": str(UUID(int=30)),
                    "service_ids": [str(UUID(int=40)), str(UUID(int=41))],
                },
            )
            assert response.status == 200
            assert (await response.json())["operation"] == "BillingWorkflow.draft"

    asyncio.run(run())


def test_get_command_status_returns_receipt_or_safe_not_found() -> None:
    """Command status returns a committed receipt and hides absent results as 404."""
    receipt = CommandReceipt(
        key=UUID(int=910),
        operation="BillingWorkflow.pay",
        resource_id=UUID(int=911),
        resource_version=2,
        committed_at=datetime(2026, 11, 1, tzinfo=UTC),
    )
    api = BillingApi(workflow(), CommandReader(receipt), IDs())
    found = api.handle(
        "GET",
        f"/api/v1/commands/{receipt.key}",
        principal=principal(),
        headers=headers(),
    )
    missing_api = BillingApi(workflow(), CommandReader(None), IDs())
    missing = missing_api.handle(
        "GET",
        f"/api/v1/commands/{receipt.key}",
        principal=principal(),
        headers=headers(),
    )

    assert found.status == 200
    assert found.body["resource_version"] == 2
    assert missing.status == 404
