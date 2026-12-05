"""HTTP boundary tests for /api/v1/me and /api/v1/patients routes."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID, uuid4

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from clinic_management.api.people import patient_routes
from clinic_management.api.platform import make_app
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.application.people import PatientService
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import AuthenticationError
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    CLINIC_B_ID,
    FIXED_NOW,
    make_billing_principal,
    make_doctor_principal,
    make_secretary_principal,
    synthetic_policy,
)
from tests.unit.application.test_patient_workflow import _FakeStore


def _build_test_app() -> tuple[object, _FakeStore]:
    """Assemble the platform aiohttp app with M2 patient routes and synthetic resolver."""
    store = _FakeStore()
    service = PatientService(
        transactions=store,
        ids=SequenceIdGenerator([uuid4() for _ in range(50)]),
        clock=FrozenClock(current=FIXED_NOW),
        policy_for=lambda _tx, _clinic: synthetic_policy(),
    )
    principals = {
        "sec": make_secretary_principal(),
        "doc": make_doctor_principal(),
        "bill": make_billing_principal(),
    }

    class _Resolver:
        """Fake Resolver matching PlatformHTTP's protocol."""

        def resolve_principal(self, token: str, *, clinic_id: UUID, at: datetime) -> Principal:
            """Resolve synthetic bearer tokens."""
            principal = principals.get(token)
            if principal is None:
                raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
            return principal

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
    return app, store


async def _exercise_endpoints() -> None:
    """Exercise /me, POST /patients, and GET /patients over real HTTP."""
    app, _ = _build_test_app()
    async with TestServer(app) as server, ClientSession() as client:  # type: ignore[arg-type]
        base = str(server.make_url("/api/v1"))
        sec_headers = {"Authorization": "Bearer sec", "X-Clinic-ID": str(CLINIC_A_ID)}

        async with client.get(base + "/me") as resp:
            assert resp.status == 401

        async with client.get(
            base + "/me",
            headers={"Authorization": "Bearer sec", "X-Clinic-ID": str(CLINIC_B_ID)},
        ) as resp:
            assert resp.status == 403

        async with client.get(base + "/me", headers=sec_headers) as resp:
            assert resp.status == 200
            me_body = await resp.json()
            assert me_body["roles"] == ["SECRETARY"]

        async with client.post(
            base + "/patients",
            headers=sec_headers,
            json={"given_name": "MissingKey", "family_name": "Test", "contact": {}},
        ) as resp:
            assert resp.status == 422

        cmd_key = str(uuid4())
        payload = {
            "given_name": "Yasmine",
            "family_name": "Haddad",
            "contact": {"phone": "+213555010101", "email": None},
            "birth_date": "1992-07-15",
        }
        async with client.post(
            base + "/patients",
            headers={**sec_headers, "Idempotency-Key": cmd_key},
            json=payload,
        ) as resp:
            assert resp.status == 200
            receipt1 = await resp.json()
            assert receipt1["operation"] == "PatientWorkflow.register"

        async with client.post(
            base + "/patients",
            headers={**sec_headers, "Idempotency-Key": cmd_key},
            json=payload,
        ) as resp:
            assert resp.status == 200
            assert await resp.json() == receipt1

        async with client.post(
            base + "/patients",
            headers={**sec_headers, "Idempotency-Key": cmd_key},
            json={**payload, "given_name": "Other"},
        ) as resp:
            assert resp.status == 409

        async with client.post(
            base + "/patients",
            headers={**sec_headers, "Idempotency-Key": str(uuid4())},
            json={**payload, "extra_field": "rejected"},
        ) as resp:
            assert resp.status == 422

        async with client.post(
            base + "/patients",
            headers={
                "Authorization": "Bearer doc",
                "X-Clinic-ID": str(CLINIC_A_ID),
                "Idempotency-Key": str(uuid4()),
            },
            json=payload,
        ) as resp:
            assert resp.status == 403

        async with client.get(base + "/patients?query=Yas&limit=10", headers=sec_headers) as resp:
            assert resp.status == 200
            search_sec = await resp.json()
            assert len(search_sec["items"]) == 1
            assert search_sec["items"][0]["phone"] == "+213555010101"

        async with client.get(
            base + "/patients?query=Yas&limit=10",
            headers={"Authorization": "Bearer bill", "X-Clinic-ID": str(CLINIC_A_ID)},
        ) as resp:
            assert resp.status == 200
            search_bill = await resp.json()
            assert len(search_bill["items"]) == 1
            assert search_bill["items"][0]["phone"] is None

        await _exercise_invalid_payloads(client, base, sec_headers, payload)


async def _exercise_invalid_payloads(
    client: ClientSession,
    base: str,
    sec_headers: dict[str, str],
    payload: Mapping[str, object],
) -> None:
    """Verify 422 validation responses for malformed patient requests."""
    async with client.get(base + "/patients?limit=bad", headers=sec_headers) as resp:
        assert resp.status == 422

    async with client.post(
        base + "/patients",
        headers={**sec_headers, "Idempotency-Key": str(uuid4())},
        data="{not-json",
    ) as resp:
        assert resp.status == 422

    for bad_override in (
        {"birth_date": "not-a-date"},
        {"contact": "not-a-dict"},
        {"birth_date": 12345},
        {"given_name": 123},
        {"contact": {"phone": 123, "email": None}},
    ):
        async with client.post(
            base + "/patients",
            headers={**sec_headers, "Idempotency-Key": str(uuid4())},
            json={**payload, **bad_override},
        ) as resp:
            assert resp.status == 422


def test_me_and_patient_endpoints_enforce_auth_validation_and_masking() -> None:
    """Run HTTP boundary tests for /me and /patients."""
    asyncio.run(_exercise_endpoints())
