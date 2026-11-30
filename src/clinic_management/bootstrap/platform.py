"""Assemble the platform with explicit identity, grants and peer HTTP adapters."""

import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

import psycopg
from aiohttp import web

from clinic_management.api.platform import Observe, Resolver, make_app
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.application.gateway import ConnectedGateway, Visible
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import DependencyUnavailableError
from clinic_management.infrastructure.persistence.postgres import Database
from clinic_management.infrastructure.persistence.receipts import (
    PostgresReceiptRepository,
    receipt_from,
)
from clinic_management.infrastructure.realtime.outbox import dispatch, read_batch, watermark


def build_app(
    runtime: Database,
    worker: Database,
    identity: Resolver,
    visible: Visible,
    features: Iterable[web.RouteDef],
    observe: Observe,
) -> web.Application:
    """Use separate runtime and dispatch credentials behind the TLS endpoint."""

    def health() -> ComponentHealth:
        """Require the migrated schema, scoped runtime role and functioning dispatcher."""
        try:
            with runtime.session() as conn:
                schema = conn.execute("SELECT publication FROM clinic_app.outbox_event LIMIT 0")
                allowed = conn.execute(
                    "SELECT NOT has_table_privilege(current_user,"
                    "'clinic_app.audit_entry','UPDATE') "
                    "AND NOT has_schema_privilege(current_user,'clinic_app','CREATE') AS ok"
                ).fetchone()
                ok = schema.rowcount == 0 and bool(allowed and allowed["ok"]) and worker_ok.is_set()
        except DependencyUnavailableError, psycopg.Error:
            ok = False
        return ComponentHealth(
            component="backend",
            status=HealthStatus.OK if ok else HealthStatus.UNAVAILABLE,
            checked_at=datetime.now(UTC),
            code=None if ok else "DEPENDENCY_UNAVAILABLE",
        )

    def lookup(actor: Principal, key: UUID) -> CommandReceipt | None:
        """Look up the requesting actor's own receipt on a clinic-scoped lease."""
        with runtime.session(actor.clinic_id) as conn:
            row = PostgresReceiptRepository(conn, actor.clinic_id).lookup(actor, key)
            return receipt_from(row) if row else None

    worker_ok = asyncio.Event()
    gateway = ConnectedGateway(
        health, lookup, visible, partial(watermark, runtime), partial(read_batch, runtime)
    )
    app = make_app(gateway, identity, features, observe=observe)

    async def publisher() -> None:
        """Drain committed work in batches, backing off on transient database failures."""
        while True:
            try:
                count = await asyncio.to_thread(
                    dispatch, worker, observe_lag=partial(observe, "event_lag_seconds")
                )
                worker_ok.set()
            except DependencyUnavailableError, psycopg.Error:
                worker_ok.clear()
                count = 0
            await asyncio.sleep(0 if count == 100 else 0.5)

    async def lifecycle(_app: web.Application) -> AsyncIterator[None]:
        """Own the dispatch task across application startup and shutdown."""
        job = asyncio.create_task(publisher())
        try:
            yield
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    app.cleanup_ctx.append(lifecycle)
    return app
