# Connected platform

The API uses HTTPS for desktop requests, a private PostgreSQL schema for business transactions and a distinct PostgreSQL login for publication. Only synthetic records belong in the development project.

## Database

The ordered SQL files in [the migration directory](../../supabase/migrations/) are the deployment source. The base revision is `20261130211145`. Revision `20261130211329` adds the durable publication cursor. Use the Supabase migration workflow, once per revision in filename order. Check the target project reference and migration history first. An environment at head needs no reapplication. Future changes append a migration. Do not run the design reference over an existing schema.

Keep `clinic_app` out of the Data API's exposed schemas. The client roles have no schema access. The runtime group has per-clinic RLS on tenant tables. Permissions for append-only records permit insertion and authorized reads. Staff-role and permission dictionaries contain global code names. Person and account views also require a tenant link. Field and assignment authorization still runs in the Python application.

The Paris development database already has separate runtime and publisher logins. Public staff signup is disabled. Provision invited synthetic users and matching account, membership and role records for staff tests.

## Connect a desktop

1. Use the six public values in the [desktop environment example](../../.env.example). The API base is `https://clinic-management-system-a5zx.onrender.com/api/v1`. Supply these settings to the desktop process. A publishable key identifies the Auth project. Staff privileges come from a verified user session and clinic membership.
2. From the activated project environment, run `python -m scripts.check_hosted_platform`. It checks public readiness and protected HTTP and WebSocket access without using any credentials. Allow time for a sleeping development instance to start.
3. Sign in with an invited synthetic staff account when the identity adapter is deployed. Send its short-lived bearer token and verified clinic selection on staff requests and the WebSocket upgrade. Refetch authorized views after connecting or reconnecting.
4. Check the deployed revision before a two-network demo. After the integrated API is enabled, run `python -m scripts.check_hosted_identity` locally with an invited synthetic account. Confirm the clinic and role, the no-store response and denial of the unrelated clinic. Keep the short-lived token out of command history and test evidence.

## Operate the shared service

Render serves the shared Python API; Supabase hosts staff Auth and private PostgreSQL. Configure Render from the repository root with Python 3.14.10, build command `python -m pip install .`, health path `/api/v1/health/ready`, and start command:

```sh
python -m clinic_management.bootstrap.serve --behind-tls-proxy --host 0.0.0.0 --port "$PORT" --adapters clinic_management.bootstrap.visit
```

Render terminates HTTPS/WSS at its ingress. Before enabling the visit adapter, confirm that revision `20261209104500` provides both `clinic_app.revoked_session` and `clinic_app.account_invalidation`. If an earlier version of that migration was already applied, reconcile the missing objects with a new reviewed migration. Never replay an applied migration. Check that the issuer signs ES256 access tokens and that the clinic has active memberships and approved grants. The integrated resolver uses the issuer's JWKS. Omitting the adapters flag restores platform-only staging with private workflows closed. Readiness alone does not validate staff access.

## Verify the combined visit in isolation

Use a disposable PostgreSQL 17 database with the Supabase roles, Auth schema and ordered migrations. Use synthetic data only. Set `ENVIRONMENT=test` and configure the two restricted service connections as above. Set `TEST_DATABASE_URL` separately in the test process to the fixture administrator connection for the **same disposable database**. Never pass fixture authority to the deployed service. Enable `CLINIC_TEST_CONNECTED_VISIT=1` only for this test environment.

Run `python -m pytest -q -rs tests/integration/test_connected_visit.py`. A passing run exercises local ES256 verification, concurrent patient registration, booking, check-in, assigned-doctor consultation, finalization, invoicing, receipt recovery and the 600 DZD balance. It also checks that another actor cannot retrieve the booking receipt and that office staff cannot read the clinical note. Test roles and grants exist for these synthetic scenarios only. Discard the database after the run, including on failure. This test does not sign into the hosted Auth service.

Keep `DATABASE_URL` and `DISPATCH_DATABASE_URL` in the service's secrets. Both use the Supabase session pooler with `sslmode=verify-full` and `sslrootcert=/etc/secrets/supabase-ca.crt`. Supply that CA in Render Secret Files. Other server settings are `ENVIRONMENT=development`, `LOG_LEVEL=INFO`, `CONNECT_TIMEOUT_SECONDS=8`, the project's Auth URL with `/auth/v1` as `TOKEN_ISSUER`, `TOKEN_AUDIENCE=authenticated`, and the private `SIGNING_KEY` required by server settings. The platform-only process never signs staff tokens. Migration authority is separate from both application logins. Restrict deployment and recovery credentials to designated operators. Record a verified recovery copy in the team's secret manager before retiring the existing encrypted copy.

## Integrate the feature adapters

The [visit adapter](../../src/clinic_management/bootstrap/visit.py) exports `adapters() -> FeatureAdapters`. Its `bind(connection, clinic_id) -> Repositories` constructs all peer repositories on the **supplied** connection. Its `routes(transactions)` returns aiohttp route definitions at the exact paths in the [wire contract](../contracts/connected-visit.md). The resolver is the verified identity provider. The visibility callback receives `(principal, operation_or_event_type, resource_id)`. Recheck live membership, grants, resource assignment and permitted fields, and deny unknown operations.

Handlers read the verified principal from `request[PRINCIPAL]`. Mutations use `command_context(request)` and versioned routes call `expected_version(request)`. Validate the request into the published DTOs before computing `command_digest(operation, target, version, normalized_wire_body)`. Authorize first, then acquire the scoped key, lock the business row, verify its version, stage the business mutation, receipt, audit and event, then commit once. A connection is single-use per unit of work. Exiting without commit discards the unit.

Connect a background desktop event loop to `VisitClient.subscribe(post, refresh)`. Supply a thread-safe GUI dispatcher for `post`. A full refresh receives `None` and a targeted refetch receives a `ChangeHint`. Cancel the task on sign-out. Loss of the payment response invokes actor-scoped receipt lookup before an identical retry.

The publisher assigns publication numbers in commit order under a transaction lock. Each API process reads the durable per-clinic stream and each authorized socket refetches current state. A cleared cursor or server restart requires the initial authorized reload. Measure request seconds, connection admission wait and oldest-to-publication latency through the bounded numeric metrics. Never label metrics with resource IDs.

## Verify and recover

Run `python -m pytest tests/verification/test_platform_storage.py tests/verification/test_platform_retry.py tests/verification/test_platform_bootstrap.py tests/verification/test_connected_transport.py`. The transport test opens two real client sessions on loopback with synthetic peer adapters. It drops the first payment response after recording the effect, checks the original receipt, sends a deduplicated invalidation to the second session, tests revoked access and verifies the 600 DZD balance.

To repeat the opt-in Python/PostgreSQL concurrency check, generate a fresh clinic UUID. In a development admin session, set `clinic.fixture` to that UUID and execute [fixture setup](../../supabase/tests/race_fixture_setup.sql). Set `CLINIC_TEST_CLINIC` to the same UUID in the backend environment. Run `python -m pytest -q tests/integration/test_platform_postgres.py`. Two real connections race one key. A second HTTP session consumes the committed WebSocket hint. The fixture supplies the identity and payment operation. In a finally step, set the same session variable and execute [fixture cleanup](../../supabase/tests/race_fixture_cleanup.sql), including on failure.

For M5 billing verification against the same disposable synthetic clinic, explicitly set `CLINIC_TEST_BILLING_WORKFLOW=1` only after the database target is approved. Run `python -m pytest -q -rs tests/independent/m5/test_sprint2_postgres_payment.py tests/integration/test_billing_workflow_postgres.py`. Each billing scenario inserts a uniquely numbered issued invoice with a 1,000 DZD line and uses fresh command keys. The runtime role has no DELETE permission, so always run the admin cleanup script in a `finally` step even when a test fails; it removes reversals before payments and all synthetic clinic rows. Never point these fixtures at an existing clinic.

Run [tenant isolation](../../supabase/tests/platform.sql) and [payment atomicity](../../supabase/tests/payment_atomicity.sql) against isolated remote development with a migration/test identity. The tests roll back all synthetic rows. For end-to-end acceptance repeat the payment with the actual billing adapter, two authorized accounts and the actual shared HTTPS host. Verify clinic isolation, a conflicting allocation, a lost acknowledgment and denied clinical access. Never treat a fixture implementation as peer acceptance evidence.

On database failure, preserve the command key, restore connectivity, check readiness and query the original receipt. On publication failure, committed rows stay in the outbox. Restart the dispatcher and reconnect desktops. A released schema is repaired by a new reviewed migration. Restoring a backup requires a separate isolated recovery target.
