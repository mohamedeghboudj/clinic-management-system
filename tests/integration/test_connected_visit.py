"""Opt-in cross-feature HTTP visit on a disposable migrated PostgreSQL instance."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import jwt
import psycopg
import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import BaseTestServer, TestServer
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg import sql

from clinic_management.bootstrap.serve import application
from clinic_management.bootstrap.visit import compose
from clinic_management.config.server import load_server_settings
from clinic_management.infrastructure.identity.jwt import JwksClient
from clinic_management.infrastructure.identity.supabase import SupabaseIdentityProvider
from clinic_management.infrastructure.persistence.postgres import database
from tests.integration.test_scheduling_postgres_races import (
    _cleanup_fixture,
    _connect,
    _seed_fixture,
)


def _staff(clinic: UUID, person: UUID, staff: UUID, actor: UUID, service: UUID | None) -> None:
    """Provision only synthetic permissions in a unique clinic on a throwaway test DB."""
    with psycopg.connect(os.environ["TEST_DATABASE_URL"]) as conn:
        conn.execute("SET LOCAL search_path=clinic_app,pg_catalog")
        if not os.getenv("CLINIC_TEST_SUBJECTS"):
            conn.execute("INSERT INTO auth.users(id) VALUES(%s)", (actor,))
        conn.execute(
            "INSERT INTO account(id,person_id,username,enabled,auth_version) "
            "VALUES(%s,%s,%s,true,1)",
            (actor, person, f"test-{clinic}-{actor}"),
        )
        member = uuid4()
        conn.execute(
            "INSERT INTO membership(clinic_id,id,account_id,staff_id,active) "
            "VALUES(%s,%s,%s,%s,true)",
            (clinic, member, actor, staff),
        )
        role = "SECRETARY" if service is None else "DOCTOR"
        conn.execute("INSERT INTO staff_role(code) VALUES(%s) ON CONFLICT DO NOTHING", (role,))
        conn.execute("INSERT INTO membership_role VALUES(%s,%s,%s)", (clinic, member, role))
        office = (
            "PATIENT_WRITE",
            "PATIENT_READ",
            "APPOINTMENT_WRITE",
            "APPOINTMENT_READ",
            "BILLING_WRITE",
            "BILLING_READ",
            "PAYMENT_RECORD",
        )
        clinical = ("CLINICAL_WRITE", "CLINICAL_READ")
        for permission in office if service is None else clinical:
            scope = "ASSIGNED" if permission.startswith("CLINICAL") else "CLINIC"
            conn.execute("INSERT INTO permission VALUES(%s) ON CONFLICT DO NOTHING", (permission,))
            conn.execute(
                "INSERT INTO role_grant VALUES(%s,%s,%s,%s)", (clinic, role, permission, scope)
            )
            if permission == "CLINICAL_READ":
                for field in ("note", "reason", "replacement_content", "content"):
                    conn.execute(
                        "INSERT INTO grant_field VALUES(%s,'DOCTOR',%s,%s,%s)",
                        (clinic, permission, scope, field),
                    )
        if service is None:
            return
        conn.execute(
            "INSERT INTO service(clinic_id,id,code,description,price,currency,active) "
            "VALUES(%s,%s,'VISIT','Synthetic visit',1000,'DZD',true)",
            (clinic, service),
        )


def _cleanup(clinic: UUID, actor: UUID, office: UUID) -> None:
    """Remove the created clinic's visit data in foreign-key order."""
    with psycopg.connect(os.environ["TEST_DATABASE_URL"]) as conn:
        conn.execute("SET LOCAL search_path=clinic_app,pg_catalog")
        people = conn.execute(
            "SELECT person_id FROM patient WHERE clinic_id=%s", (clinic,)
        ).fetchall()
        for table in (
            "outbox_event",
            "audit_entry",
            "payment",
            "command_receipt",
            "invoice_line",
            "invoice",
            "invoice_counter",
            "service",
            "clinical_entry",
            "consultation",
            "appointment",
            "membership_role",
            "membership",
            "grant_field",
            "role_grant",
            "patient",
        ):
            conn.execute(
                sql.SQL("DELETE FROM {} WHERE clinic_id=%s").format(sql.Identifier(table)),
                (clinic,),
            )
        for subject in (actor, office):
            conn.execute(
                "DELETE FROM account WHERE id=%s AND username=%s",
                (subject, f"test-{clinic}-{subject}"),
            )
        if not os.getenv("CLINIC_TEST_SUBJECTS"):
            conn.execute("DELETE FROM auth.users WHERE id IN (%s,%s)", (actor, office))
        for row in people:
            conn.execute("DELETE FROM person WHERE id=%s", row)


def _application() -> tuple[web.Application, Callable[[UUID], str]]:
    """Use local test signing keys with the actual ES256 resolver and runtime database."""
    settings = load_server_settings(os.environ)
    runtime = database(settings)
    key = ec.generate_private_key(ec.SECP256R1())
    public = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    public["kid"] = "fixture"
    jwks = JwksClient(jwks_url="https://fixture.invalid/keys", fetcher=lambda _: {"keys": [public]})
    identity = SupabaseIdentityProvider(
        db=runtime, settings=settings, jwks_client=jwks, algorithms=("ES256",)
    )
    now = datetime.now(UTC)

    def token(account: UUID) -> str:
        """Sign a short-lived token for one fixture account."""
        return jwt.encode(
            {
                "iss": settings.token_issuer,
                "aud": settings.token_audience,
                "sub": str(account),
                "iat": now,
                "exp": now + timedelta(minutes=5),
            },
            key,
            algorithm="ES256",
            headers={"kid": "fixture"},
        )

    return application(os.environ, compose(runtime, identity)), token


async def _request(
    client: ClientSession,
    server: BaseTestServer,
    path: str,
    body: dict[str, object] | None = None,
    version: int | None = None,
    command: UUID | None = None,
) -> dict[str, object]:
    """Drive the same HTTP contract as the desktop clients."""
    extra = {"Idempotency-Key": str(command or uuid4())}
    if version is not None:
        extra["If-Match"] = f'"{version}"'
    async with client.request(
        "GET" if body is None else "POST",
        server.make_url("/api/v1" + path),
        json=body,
        headers=extra,
    ) as response:
        data: dict[str, object] = await response.json()
        assert response.status == 200, (
            path,
            response.status,
            data.get("code"),
            data.get("message_key"),
        )
        return data


async def _bill(
    client: ClientSession, server: BaseTestServer, patient: object, visit: object, service: UUID
) -> None:
    """Verify the payment receipt and the separate operator-facing ledger."""
    request = partial(_request, client, server)
    invoice = await request(
        "/invoices",
        {"patient_id": patient, "consultation_id": visit, "service_ids": [str(service)]},
    )
    bill = invoice["resource_id"]
    issued = await request(f"/invoices/{bill}/issue", {"due_on": "2030-01-08"}, 0)
    pay = {"amount": {"amount": "400.00", "currency": "DZD"}, "method": "CASH"}
    command = uuid4()
    version = int(str(issued["resource_version"]))
    path = f"/invoices/{bill}/payments"
    paid = await request(path, dict(pay), version, command)
    assert paid == await request(path, dict(pay), version, command)
    assert paid == await request(f"/commands/{command}")
    ledger = await request(path)
    assert ledger["can_record"] is True and ledger["can_reverse"] is False
    entries = ledger["items"]
    assert isinstance(entries, list) and len(entries) == 1
    assert entries[0]["payment_id"] == paid["resource_id"]
    assert entries[0]["remaining"] == "400.00"
    assert "idempotency_key" not in entries[0]
    balance = await request(f"/invoices/{bill}/balance")
    assert balance["outstanding"] == {"amount": "600.00", "currency": "DZD"}


async def _visit(
    clinic: UUID, doctor: UUID, room: UUID, actor: UUID, service: UUID, office: UUID
) -> None:
    """Verify signed identity and a visit using real HTTP and scoped runtime connections."""
    app, token = _application()
    headers = {"Authorization": f"Bearer {token(office)}", "X-Clinic-ID": str(clinic)}
    async with TestServer(app) as server, ClientSession(headers=headers) as client:
        request = partial(_request, client, server)
        me = await request("/me")
        assert me["clinic_id"] == str(clinic) and me["roles"] == ["SECRETARY"]
        async with client.get(
            server.make_url("/api/v1/me"), headers={"X-Clinic-ID": str(uuid4())}
        ) as denied:
            assert denied.status == 403
        registration = {
            "given_name": "Synthetic",
            "family_name": "Visit",
            "contact": {"phone": "+213555090909"},
        }
        first, second = await asyncio.gather(
            request("/patients", dict(registration)), request("/patients", dict(registration))
        )
        patient = first["resource_id"]
        assert patient != second["resource_id"]
        assert (await request(f"/commands/{first['key']}"))["resource_id"] == patient
        slot = {"start": "2030-01-07T09:00:00Z", "end": "2030-01-07T09:30:00Z"}
        booking = await request(
            "/appointments",
            {"patient_id": patient, "doctor_id": str(doctor), "room_id": str(room), "slot": slot},
        )
        appointment = booking["resource_id"]
        assert (await request(f"/commands/{booking['key']}"))["resource_id"] == appointment
        await request(f"/appointments/{appointment}/check-in", {}, 0)
        client.headers["Authorization"] = f"Bearer {token(actor)}"
        assert (await request("/me"))["roles"] == ["DOCTOR"]
        async with client.get(server.make_url(f"/api/v1/commands/{booking['key']}")) as other:
            assert other.status == 404
        context_path = f"/appointments/{appointment}/context"
        context = await request(context_path)
        assert context == {
            "appointment_id": appointment,
            "patient_id": patient,
            "consultation_id": None,
            "status": "CHECKED_IN",
        }
        draft = await request(
            "/consultations", {"appointment_id": appointment, "note": "Synthetic note"}
        )
        visit = draft["resource_id"]
        assert (await request(context_path))["consultation_id"] == visit
        await request(f"/consultations/{visit}/finalize", {}, 0)
        client.headers["Authorization"] = headers["Authorization"]
        async with client.get(server.make_url(f"/api/v1/consultations/{visit}")) as forbidden:
            assert forbidden.status in {403, 404}
            assert "Synthetic note" not in await forbidden.text()
        async with client.get(server.make_url("/api/v1" + context_path)) as missing:
            assert missing.status == 404
        assert await request(f"/consultations/{visit}/billing-context") == {
            "appointment_id": appointment,
            "patient_id": patient,
            "consultation_id": visit,
        }
        await _bill(client, server, patient, visit, service)


@pytest.mark.integration
def test_connected_visit() -> None:
    """Exercise every feature using test-only grants on an approved disposable database."""
    if os.getenv("CLINIC_TEST_CONNECTED_VISIT") != "1" or os.getenv("ENVIRONMENT") != "test":
        pytest.skip("Requires a disposable database and explicit connected visit flag")
    url = os.environ["TEST_DATABASE_URL"]
    clinic, actor, service = uuid4(), uuid4(), uuid4()
    office = uuid4()
    if subjects := os.getenv("CLINIC_TEST_SUBJECTS"):
        # Managed Auth can supply two unused test subjects without granting Auth DML.
        actor, office = (UUID(value.strip()) for value in subjects.split(","))
        if actor == office:
            raise ValueError("Provide distinct doctor and office subjects")
    rooms, doctors, staff = (uuid4(), uuid4()), (uuid4(), uuid4()), (uuid4(), uuid4())
    persons = uuid4(), uuid4(), uuid4()
    conn = _connect(url)
    try:
        _seed_fixture(
            conn,
            clinic_id=clinic,
            room_ids=rooms,
            person_ids=persons,
            staff_ids=staff,
            doctor_ids=doctors,
            patient_id=uuid4(),
        )
        try:
            _staff(clinic, persons[0], staff[0], actor, service)
            _staff(clinic, persons[1], staff[1], office, None)
            asyncio.run(_visit(clinic, doctors[0], rooms[0], actor, service, office))
        finally:
            _cleanup(clinic, actor, office)
            _cleanup_fixture(conn, clinic_id=clinic, person_ids=persons)
    finally:
        conn.close()
