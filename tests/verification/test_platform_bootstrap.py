"""Exercise the shipped application composition, worker lifecycle and deployment guards."""

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import psycopg
import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from clinic_management.api.platform import PREFIX
from clinic_management.bootstrap.platform import PublicationDemand, build_app
from clinic_management.bootstrap.serve import FeatureAdapters, application, main, measure
from clinic_management.infrastructure.persistence.postgres import Database
from tests.verification.test_platform_storage import actor


def test_bootstrap_readiness_and_actor_lookup() -> None:
    """Readiness checks both credentials and an unavailable database fails closed."""

    async def verify() -> None:
        """Wait for the publisher and query readiness/receipt through real TCP."""
        conn = MagicMock()
        cursor = conn.execute.return_value
        cursor.rowcount = 0
        cursor.fetchone.return_value = {"ok": True}
        cursor.fetchall.return_value = []
        worker = Database(lambda: conn)
        runtime = Database(lambda: conn)
        identity = Mock()
        who = actor()
        identity.resolve_principal.return_value = who
        headers = {"Authorization": "Bearer fixture", "X-Clinic-ID": str(who.clinic_id)}
        app = build_app(runtime, worker, identity, lambda *args: False, (), Mock())
        async with TestServer(app) as server, ClientSession() as client:
            ready = server.make_url(PREFIX + "/health/ready")
            for _ in range(20):
                async with client.get(ready) as response:
                    if response.status == 200:
                        break
                await asyncio.sleep(0.05)
            assert response.status == 200
            cursor.fetchone.return_value = None
            async with client.get(
                server.make_url(PREFIX + "/commands/" + str(uuid4())), headers=headers
            ) as response:
                assert response.status == 404
            runtime.connect = Mock(side_effect=psycopg.OperationalError())
            worker.connect = Mock(side_effect=psycopg.OperationalError())
            await asyncio.sleep(0.55)
            async with client.get(ready) as response:
                assert response.status == 503

    asyncio.run(verify())


def test_platform_only_and_composed_startup() -> None:
    """Keep private operations unavailable until real identity and grants are supplied."""

    async def verify() -> None:
        """Start the platform-only process and a typed feature bundle."""
        with (
            patch("clinic_management.bootstrap.serve.database", return_value=Database(MagicMock())),
            patch("clinic_management.bootstrap.serve.load_server_settings"),
        ):
            app = application({"DISPATCH_DATABASE_URL": "fixture"})
            async with TestServer(app) as server, ClientSession() as session:
                async with session.get(
                    server.make_url(PREFIX + "/commands/" + str(uuid4())),
                    headers={"Authorization": "Bearer fixture", "X-Clinic-ID": str(uuid4())},
                ) as response:
                    assert response.status == 503
            routes = Mock(return_value=())
            application(
                {"DISPATCH_DATABASE_URL": "fixture"},
                FeatureAdapters(Mock(), Mock(), Mock(), routes),
            )
            routes.assert_called_once()
        measure("invalid", 0)
        measure("event_lag_seconds", 0.2)

    asyncio.run(verify())


@pytest.mark.parametrize(
    "args", [["--host", "192.0.2.1"], ["--cert", "certificate"], ["--key", "key"]]
)
def test_listener_requires_tls(args: list[str]) -> None:
    """Reject missing TLS pairs and remote plaintext listeners."""
    with patch.object(sys, "argv", ["serve", *args]), pytest.raises(SystemExit):
        main()


def test_listener_composition() -> None:
    """Check loopback and TLS startup without loading real secrets or certificates."""
    module = "clinic_management.bootstrap.serve"
    with (
        patch(module + ".web.run_app") as serve,
        patch(module + ".application"),
        patch.object(sys, "argv", ["serve"]),
    ):
        main()
        assert serve.call_args.kwargs["access_log"] is None
    with (
        patch(module + ".web.run_app"),
        patch(module + ".application"),
        patch(module + ".ssl.SSLContext") as tls,
        patch.object(
            sys, "argv", ["serve", "--cert", "crt", "--key", "key", "--host", "192.0.2.1"]
        ),
    ):
        main()
        tls.return_value.load_cert_chain.assert_called_once_with("crt", "key")
    with (
        patch(module + ".import_module"),
        patch.object(sys, "argv", ["serve", "--adapters", "wrong"]),
        pytest.raises(SystemExit),
    ):
        main()


def test_publication_activity() -> None:
    """Wake on subscription and successful writes; drain batches without idle polling."""

    async def verify() -> None:
        """Ensure disconnect cleanup and preserve the idle wakeup."""
        demand = PublicationDemand()
        request = Mock(path=PREFIX + "/events", method="GET")
        handler = AsyncMock()
        await demand.activity(request, handler)
        assert demand.subscribers == 0 and demand.wakeup.is_set()
        await demand.wait(False)
        assert not demand.wakeup.is_set()
        request.path = PREFIX + "/payments"
        request.method = "POST"
        handler.return_value.status = 200
        await demand.activity(request, handler)
        assert demand.wakeup.is_set()
        await demand.wait(True)
        assert not demand.wakeup.is_set()

    asyncio.run(verify())
