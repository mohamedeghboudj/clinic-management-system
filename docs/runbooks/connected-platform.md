# Connected platform

The API uses HTTPS for desktop requests, a private PostgreSQL schema for business transactions and a distinct PostgreSQL login for publication. Only synthetic records belong in the development project.

## Database

The ordered SQL files in [the migration directory](../../supabase/migrations/) are the deployment source. The base revision is `20261130211145`. Revision `20261130211329` adds the durable publication cursor. Use the Supabase migration workflow, once per revision in filename order. Check the target project reference and migration history first. An environment at head needs no reapplication. Future changes append a migration. Do not run the design reference over an existing schema.

Keep `clinic_app` out of the Data API's exposed schemas. The client roles have no schema access. The runtime group has per-clinic RLS on tenant tables. Permissions for append-only records permit insertion and authorized reads. Staff-role and permission dictionaries contain global code names. Person and account views also require a tenant link. Field and assignment authorization still runs in the Python application.

Create two distinct server logins through a secure provisioning session. Grant one membership in `clinic_runtime` and the other membership in `clinic_dispatch`. Neither login should own objects, create roles, bypass RLS or inherit the other group. Supply server secrets through the host. Never configure either login on a desktop. Disable public Auth signup for staff installations. Supply initial staff membership and grants through the approved identity provisioning procedure.

## Start the shared service

1. From an activated Python 3.14 environment, install the locked environment with `python -m pip install --require-hashes -r requirements-dev.txt`, then install the package with `python -m pip install --no-deps --no-build-isolation -e .`.
2. Set server-only `DATABASE_URL` (runtime), `DISPATCH_DATABASE_URL` (publisher), `ENVIRONMENT`, `LOG_LEVEL`, `CONNECT_TIMEOUT_SECONDS`, `TOKEN_ISSUER`, `TOKEN_AUDIENCE` and `SIGNING_KEY`. See the existing server settings contract. Both PostgreSQL URLs must use `sslmode=verify-full` with the appropriate CA and hostname. Use the Session pooler when the host needs IPv4. A missing secret must stop startup. The platform never signs user tokens.
3. For a loopback smoke test run `python -m clinic_management.bootstrap.serve`. A TLS proxy can forward requests and WebSocket upgrades to this loopback listener. For a LAN listener supply the server certificate, key and a host/IP matching the certificate. For example, use `python -m clinic_management.bootstrap.serve --host <LAN-IP> --port 8443 --cert <certificate-chain> --key <private-key>`. Both desktops must trust the certificate issuer. On a managed web service that terminates TLS and isolates the container port, start the private listener with `python -m clinic_management.bootstrap.serve --behind-tls-proxy --host 0.0.0.0 --port "$PORT"`. This option relies on the provider enforcing HTTPS/WSS at ingress.
4. Request `GET /api/v1/health/ready`. HTTP 200 means the platform can query the migrated database with scoped credentials and the publisher has completed a check. HTTP 503 means a dependency is unavailable. In platform-only mode private routes return 503 after bearer/clinic validation until the identity and feature adapters are installed.
5. Set each desktop's `API_BASE_URL` to the same HTTPS URL, including `/api/v1`. Authenticate each workstation separately. After opening the event socket or reconnecting, reload permitted views. No database URL or server secret belongs in desktop settings.

## Integrate the feature adapters

The trusted composition module exports `adapters() -> FeatureAdapters`. Supply it using `--adapters <installed.module>`. Its `bind(connection, clinic_id) -> Repositories` constructs all peer repositories on the **supplied** connection. Its `routes(transactions)` returns aiohttp route definitions at the exact paths in the [wire contract](../contracts/connected-visit.md). The resolver is the verified identity provider. The visibility callback receives `(principal, operation_or_event_type, resource_id)`. Recheck live membership, grants, resource assignment and permitted fields, and deny unknown operations.

Handlers read the verified principal from `request[PRINCIPAL]`. Mutations use `command_context(request)` and versioned routes call `expected_version(request)`. Validate the request into the published DTOs before computing `command_digest(operation, target, version, normalized_wire_body)`. Authorize first, then acquire the scoped key, lock the business row, verify its version, stage the business mutation, receipt, audit and event, then commit once. A connection is single-use per unit of work. Exiting without commit discards the unit.

Connect a background desktop event loop to `VisitClient.subscribe(post, refresh)`. Supply a thread-safe GUI dispatcher for `post`. A full refresh receives `None` and a targeted refetch receives a `ChangeHint`. Cancel the task on sign-out. Loss of the payment response invokes actor-scoped receipt lookup before an identical retry.

The publisher assigns publication numbers in commit order under a transaction lock. Each API process reads the durable per-clinic stream and each authorized socket refetches current state. A cleared cursor or server restart requires the initial authorized reload. Measure request seconds, connection admission wait and oldest-to-publication latency through the bounded numeric metrics. Never label metrics with resource IDs.

## Verify and recover

Run `python -m pytest tests/verification/test_platform_storage.py tests/verification/test_platform_retry.py tests/verification/test_platform_bootstrap.py tests/verification/test_connected_transport.py`. The transport test opens two real client sessions on loopback with synthetic peer adapters. It drops the first payment response after recording the effect, checks the original receipt, sends a deduplicated invalidation to the second session, tests revoked access and verifies the 600 DZD balance.

To repeat the opt-in Python/PostgreSQL concurrency check, generate a fresh clinic UUID. In a development admin session, set `clinic.fixture` to that UUID and execute [fixture setup](../../supabase/tests/race_fixture_setup.sql). Set `CLINIC_TEST_CLINIC` to the same UUID in the backend environment. Run `python -m pytest -q tests/integration/test_platform_postgres.py`. Two real connections race one key. A second HTTP session consumes the committed WebSocket hint. The fixture supplies the identity and payment operation. In a finally step, set the same session variable and execute [fixture cleanup](../../supabase/tests/race_fixture_cleanup.sql), including on failure.

Run [tenant isolation](../../supabase/tests/platform.sql) and [payment atomicity](../../supabase/tests/payment_atomicity.sql) against isolated remote development with a migration/test identity. The tests roll back all synthetic rows. For end-to-end acceptance repeat the payment with the actual billing adapter, two authorized accounts and the actual shared HTTPS host. Verify clinic isolation, a conflicting allocation, a lost acknowledgment and denied clinical access. Never treat a fixture implementation as peer acceptance evidence.

On database failure, preserve the command key, restore connectivity, check readiness and query the original receipt. On publication failure, committed rows stay in the outbox. Restart the dispatcher and reconnect desktops. A released schema is repaired by a new reviewed migration. Restoring a backup requires a separate isolated recovery target.
