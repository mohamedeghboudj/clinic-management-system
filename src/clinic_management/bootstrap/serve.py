"""Run the shared API behind a TLS proxy or with a server certificate."""

import argparse
import logging
import os
import ssl
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from importlib import import_module
from uuid import UUID

from aiohttp import web

from clinic_management.api.platform import Resolver
from clinic_management.application.gateway import Visible
from clinic_management.bootstrap.platform import build_app
from clinic_management.config.server import load_server_settings
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import DependencyUnavailableError
from clinic_management.infrastructure.persistence.postgres import database
from clinic_management.infrastructure.persistence.transaction import Bind, PostgresTransactions


@dataclass(frozen=True)
class FeatureAdapters:
    """Peer-provided factories receive the same scoped transaction for every workflow."""

    bind: Bind
    identity: Resolver
    visible: Visible
    routes: Callable[[PostgresTransactions], Iterable[web.RouteDef]]


class PendingIdentity:
    """Keep private endpoints closed until the identity adapter is installed."""

    def resolve_principal(self, access_token: str, *, clinic_id: UUID, at: datetime) -> Principal:
        """Return dependency unavailable for all credentials during platform-only staging."""
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE", message_key="identity.pending"
        )


def measure(name: str, seconds: float) -> None:
    """Emit bounded numeric operational measurements without request metadata."""
    if name in {"request_seconds", "connection_wait_seconds", "event_lag_seconds"}:
        logging.getLogger("clinic.metrics").info("%s=%.6f", name, seconds)


def application(env: Mapping[str, str], adapters: FeatureAdapters | None = None) -> web.Application:
    """Compose the two least-privilege logins and optional peer implementations."""
    runtime = database(load_server_settings(env))
    dispatch_settings = dict(env, DATABASE_URL=env["DISPATCH_DATABASE_URL"])
    worker = database(load_server_settings(dispatch_settings), role="clinic_dispatch")
    for db in (runtime, worker):
        db.observe_wait = lambda seconds: measure("connection_wait_seconds", seconds)
    if adapters is None:
        return build_app(
            runtime, worker, PendingIdentity(), lambda actor, kind, resource: False, (), measure
        )
    return build_app(
        runtime,
        worker,
        adapters.identity,
        adapters.visible,
        adapters.routes(PostgresTransactions(runtime, adapters.bind)),
        measure,
    )


def main() -> None:
    """Start the loopback service or a TLS listener using operator-controlled configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--behind-tls-proxy",
        action="store_true",
        help="Private service listener behind a managed HTTPS/WSS ingress",
    )
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument(
        "--adapters", help="Installed trusted integration module exporting adapters()"
    )
    options = parser.parse_args()
    context = None
    if bool(options.cert) != bool(options.key):
        parser.error("Supply both server certificate and private key")
    if options.cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(options.cert, options.key)
    elif options.host not in {"localhost", "127.0.0.1", "::1"} and not options.behind_tls_proxy:
        parser.error("A network-facing listener requires TLS")
    peers = import_module(options.adapters).adapters() if options.adapters else None
    if peers is not None and not isinstance(peers, FeatureAdapters):
        parser.error("Invalid integration adapter bundle")
    logging.basicConfig(level=logging.INFO)
    web.run_app(
        application(os.environ, peers),
        host=options.host,
        port=options.port,
        ssl_context=context,
        access_log=None,
    )


if __name__ == "__main__":
    main()
