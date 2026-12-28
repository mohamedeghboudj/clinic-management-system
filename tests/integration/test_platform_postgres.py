"""Opt-in real database race and HTTP socket verification on a unique synthetic clinic."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from clinic_management.api.platform import PREFIX
from clinic_management.application.contracts.commands import command_digest
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.bootstrap.platform import build_app
from clinic_management.config.server import load_server_settings
from clinic_management.domain.access.audit import AuditEntry
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.events import DomainEvent
from clinic_management.infrastructure.persistence.postgres import Database, database
from clinic_management.infrastructure.persistence.transaction import PostgresTransactions


def fixture(db: Database, clinic: UUID) -> tuple[Principal, UUID]:
    """Require the unique synthetic tenant and obtain its generated identifiers."""
    with db.session(clinic) as conn:
        rows = conn.execute(
            "SELECT m.id,m.account_id,i.id AS bill FROM clinic_app.clinic c "
            "JOIN clinic_app.membership m ON m.clinic_id=c.id "
            "JOIN clinic_app.invoice i ON i.clinic_id=c.id "
            "WHERE c.id=%s AND c.name=%s AND i.number='fixture-' || i.id::text",
            (clinic, "platform-test-" + str(clinic)),
        ).fetchall()
        assert len(rows) == 1, "Expected exactly one platform race invoice"
        row = rows[0]
        return Principal(
            account_id=row["account_id"],
            clinic_id=clinic,
            membership_id=row["id"],
            staff_id=None,
            patient_id=None,
            roles=frozenset(),
            auth_version=1,
        ), row["bill"]


def apply_fixture_payment(
    db: Database, ctx: CommandContext, bill: UUID, barrier: Barrier
) -> CommandReceipt:
    """Stage a payment fixture using the production transaction and receipt adapters."""
    op = "BillingWorkflow.pay"
    digest = command_digest(op, str(bill), 0, {"amount": "400.00"})
    now = datetime.now(UTC)
    with PostgresTransactions(db, Mock())(clinic_id=ctx.principal.clinic_id) as tx:
        barrier.wait(timeout=20)
        saved = tx.receipts.lock_and_find(ctx, operation=op, digest=digest)
        if saved:
            return saved
        receipt = CommandReceipt(
            key=ctx.key, operation=op, resource_id=uuid4(), resource_version=1, committed_at=now
        )
        count = tx.connection.execute(
            "UPDATE clinic_app.invoice SET version=version+1 "
            "WHERE clinic_id=%s AND id=%s AND version=0",
            (ctx.principal.clinic_id, bill),
        ).rowcount
        assert count == 1
        tx.connection.execute(
            "INSERT INTO clinic_app.payment "
            "(clinic_id,id,invoice_id,amount,method,received_at,received_by,idempotency_key)"
            " VALUES (%s,%s,%s,400,'CASH',%s,%s,%s)",
            (
                ctx.principal.clinic_id,
                receipt.resource_id,
                bill,
                now,
                ctx.principal.account_id,
                ctx.key,
            ),
        )
        tx.receipts.save(ctx, receipt, digest=digest)
        tx.stage_audit(
            AuditEntry(
                id=uuid4(),
                clinic_id=ctx.principal.clinic_id,
                actor_id=ctx.principal.account_id,
                action="PAYMENT_RECORDED",
                resource_type="payment",
                resource_id=receipt.resource_id,
                outcome="SUCCESS",
                occurred_at=now,
                correlation_id=ctx.correlation_id,
            )
        )
        tx.stage_event(
            DomainEvent(
                event_id=uuid4(),
                event_type="PAYMENT_RECORDED",
                clinic_id=ctx.principal.clinic_id,
                entity_id=receipt.resource_id,
                entity_version=1,
                actor_id=ctx.principal.account_id,
                occurred_at=now,
                correlation_id=ctx.correlation_id,
            )
        )
        tx.commit()
        return receipt


def race(db: Database, ctx: CommandContext, bill: UUID) -> CommandReceipt:
    """Use two real concurrent connections to race an identical command key."""
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(apply_fixture_payment, db, ctx, bill, barrier) for _ in range(2)]
        first, second = [job.result(timeout=35) for job in attempts]
    assert first == second
    with db.session(ctx.principal.clinic_id) as conn:
        row = conn.execute(
            "SELECT (SELECT sum(quantity*unit_price) FROM clinic_app.invoice_line "
            "WHERE invoice_id=%s) "
            "- sum(amount) AS due,count(*) AS entries FROM clinic_app.payment WHERE invoice_id=%s",
            (bill, bill),
        ).fetchone()
        assert row and row["due"] == 600 and row["entries"] == 1
    return first


async def run_live(clinic: UUID) -> None:
    """Serve the real gateway backed by Supabase with synthetic identity and visibility."""
    runtime = database(load_server_settings(os.environ))
    worker = database(
        load_server_settings(dict(os.environ, DATABASE_URL=os.environ["DISPATCH_DATABASE_URL"])),
        role="clinic_dispatch",
    )
    who, bill = fixture(runtime, clinic)
    ctx = CommandContext(principal=who, key=uuid4(), correlation_id=uuid4())
    identity = Mock()
    identity.resolve_principal.return_value = who
    app = build_app(
        runtime, worker, identity, lambda principal, kind, rid: principal == who, (), Mock()
    )
    headers = {"Authorization": "Bearer synthetic-fixture", "X-Clinic-ID": str(clinic)}
    async with TestServer(app) as server, ClientSession() as first, ClientSession() as second:
        async with second.ws_connect(
            server.make_url(PREFIX + "/events"), headers=headers
        ) as socket:
            receipt = await asyncio.to_thread(race, runtime, ctx, bill)
            # Other committed payments may be published between subscription and this race.
            async with asyncio.timeout(30):
                while True:
                    hint = await socket.receive_json()
                    if hint["entity_id"] == str(receipt.resource_id):
                        break
            assert hint["event_type"] == "PAYMENT_RECORDED"
            async with first.get(
                server.make_url(PREFIX + "/commands/" + str(ctx.key)), headers=headers
            ) as result:
                assert (
                    result.status == 200
                    and (await result.json())["resource_id"] == hint["entity_id"]
                )
            async with first.get(server.make_url(PREFIX + "/health/ready")) as health:
                assert health.status == 200


@pytest.mark.integration
def test_remote_race_and_delivery() -> None:
    """Run only on an explicitly provisioned, disposable synthetic development fixture."""
    target = os.getenv("CLINIC_TEST_CLINIC")
    if not target:
        pytest.skip("Requires an isolated remote race fixture")
    asyncio.run(run_live(UUID(target)))
