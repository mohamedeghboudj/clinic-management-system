# M1 PR #54 — Technical Dependency Review for M5

**Review date:** 3 December 2026
**Repository:** `mohamedeghboudj/clinic-management-system`
**Local branch:** `feature/s2-billing` (checkout currently at backup commit `69a4232`)
**M1 source branch:** `origin/feature/s2-platform-sync`
**Reviewed commit:** `3ffba25bd1f4e9fd0198c99ef5208472b8b52522`
**Pull request:** [#54](https://github.com/mohamedeghboudj/clinic-management-system/pull/54)
**Review type:** Technical dependency review; not an official human PR approval

## 1. Executive summary

### Final recommendation: **Safe to integrate with conditions**

M1 PR #54 is a substantial and useful Sprint 2 platform foundation. It is
syntactically parseable under Python 3.14, has a coherent transaction/receipt/
outbox/API/desktop architecture, and its reported CI checks are green. The
platform correctly centralizes authentication, clinic context, command status,
transaction ownership, receipt locking, outbox publication and desktop retry
behavior.

It is **not safe to integrate blindly**. Before M5 billing is integrated, the
following conditions must be resolved:

1. M5 must bind its repositories into M1's `PostgresTransaction` `Bind` bundle.
2. M5 must use M1's `command_digest(operation, target, version, body)` exactly.
3. M5 must use M1's API feature-route factory instead of its duplicate
   framework-neutral authentication/dispatch boundary.
4. M5 must replace its duplicate desktop recovery client with a billing facade
   over M1 `VisitClient` and `RetryPolicy`.
5. The local duplicate billing migration must not be applied; M1's Supabase
   migration head already owns all five billing tables.
6. `INVOICE_DRAFTED` must be coordinated into M1's shared event allowlist before
   M5 emits it.
7. M1's runtime integration must be tested with the actual M5 workflow, not only
   the existing direct-SQL payment fixture.

These are integration conditions, not a rejection of the M1 platform itself.

## 2. Review scope and evidence

Inspected without checkout, merge or modification:

### M1 implementation

- `supabase/migrations/20261130211145_clinic_foundation.sql`
- `supabase/migrations/20261130211329_outbox_publication.sql`
- `src/clinic_management/infrastructure/persistence/postgres.py`
- `src/clinic_management/infrastructure/persistence/transaction.py`
- `src/clinic_management/infrastructure/persistence/receipts.py`
- `src/clinic_management/application/gateway.py`
- `src/clinic_management/application/retry.py`
- `src/clinic_management/api/platform.py`
- `src/clinic_management/bootstrap/platform.py`
- `src/clinic_management/bootstrap/serve.py`
- `src/clinic_management/desktop/clients/visit.py`
- `src/clinic_management/desktop/clients/__init__.py`
- `src/clinic_management/infrastructure/realtime/outbox.py`
- `.env.example`, `requirements.txt`, `requirements-dev.txt`
- `docs/runbooks/connected-platform.md`
- `scripts/check_hosted_platform.py`

### M1 tests

- `supabase/tests/payment_atomicity.sql`
- `supabase/tests/platform.sql`
- `tests/integration/test_platform_postgres.py`
- `tests/verification/test_connected_transport.py`
- `tests/verification/test_platform_bootstrap.py`
- `tests/verification/test_platform_retry.py`
- `tests/verification/test_platform_storage.py`

### Review operations

- `git status`, branch/ref inspection and commit history.
- `git diff origin/main...origin/feature/s2-platform-sync`.
- `git ls-tree` for required platform files.
- GitHub PR #54 metadata, checks and review data.
- AST parsing of all 198 Python files on the M1 branch: **0 syntax errors**.
- No migrations were executed.
- No database or hosted service was contacted.

## 3. Reviewed commit and PR status

PR #54 is open and not merged:

- Head: `3ffba25`.
- Base: `main` at the reviewed remote baseline.
- Mergeability reported as mergeable, but merge state is blocked by required
  review/branch-protection gates.
- Reported checks passed:
  - quality
  - dependencies
  - CodeQL/analyze
  - Linux unit
  - Windows unit
- The only inspected PR review was an automated comment saying it could not
  complete its review because of quota. No human approval was present in the
  inspected review data.

M1 branch commits:

```text
5c9c1ae Create private clinic schema and verify transactional isolation
7e2bc99 Implement scoped visit transactions, API and desktop recovery
2618582 Verify remote PostgreSQL races and support managed HTTPS ingress
3ffba25 Publish Render desktop configuration and hosted smoke check
```

## 4. Positive implementation findings

### COMPATIBLE — centralized platform boundary

`src/clinic_management/api/platform.py:238–256` owns one `/api/v1` application
with shared routes for readiness, command status and WebSocket events. Feature
routes are injected rather than each feature creating its own API server.

`src/clinic_management/bootstrap/serve.py:25–68` defines a typed
`FeatureAdapters` seam for feature binding, identity, visibility and route
factories. This is the correct extension point for M5.

### COMPATIBLE — verified principal and clinic boundary

`src/clinic_management/api/platform.py:115–129` requires a Bearer token and
`X-Clinic-ID`, resolves the principal through the injected identity resolver and
rejects a principal whose clinic differs from the requested clinic.

The platform does not accept a client-provided role or principal object.

### COMPATIBLE — transaction-scoped connection

`src/clinic_management/infrastructure/persistence/postgres.py:39–61`:

- Bounds connection admission.
- Applies an 8-second statement timeout.
- Applies a 3-second lock timeout.
- Sets `clinic.tenant` transaction-locally.
- Closes the connection and releases the slot in all exits.

`src/clinic_management/infrastructure/persistence/transaction.py:54–77`
acquires one connection and binds all repositories, receipts and effects to it.

### COMPATIBLE — atomic audit/outbox lifecycle

`transaction.py:146–186` writes audit and outbox records through the same active
connection. `transaction.py:188–209` commits explicitly and closes/rolls back the
connection in the transaction lifecycle.

### COMPATIBLE — serialized idempotency namespace

`src/clinic_management/infrastructure/persistence/receipts.py:75–90` acquires a
PostgreSQL advisory transaction lock scoped by clinic, actor and command key,
including when the key is absent. It then looks up the committed receipt and
rejects a changed operation or digest.

The database primary key at
`supabase/migrations/20261130211145_clinic_foundation.sql:340–352` is
`(clinic_id, actor_id, command_key)`, matching the intended namespace.

### COMPATIBLE — safe desktop retry design

`src/clinic_management/desktop/clients/visit.py:48–92` keeps the original
idempotency key and expected version, queries `/commands/{key}` before replaying
a failed keyed write and reuses the original command payload.

`src/clinic_management/application/retry.py:49–90` applies a bounded deadline,
retry count and backoff. It does not permit keyed mutation retries without a
status lookup.

### COMPATIBLE — authorized outbox visibility

`src/clinic_management/application/gateway.py:25–38` filters command receipts
and event hints through the injected visibility function. The WebSocket handler
revalidates the principal and visibility during delivery at
`src/clinic_management/api/platform.py:210–235`.

### COMPATIBLE — schema tenant keys and money precision

M1's foundation migration defines all five billing tables with clinic-scoped
composite keys and `numeric(18,2)` money fields:

- `invoice`: lines 296–311.
- `invoice_line`: lines 313–331.
- `invoice_counter`: lines 333–338.
- `payment`: lines 354–368.
- `payment_reversal`: lines 370–383.

Payment/reversal deferred foreign keys point to command receipts, and the three
billing indexes are defined at lines 421–423.

## 5. Severity findings

## CRITICAL findings

### C1 — M5 must not use a second executable billing migration

**Status:** Verified conflict.
**Evidence:** M1 migration lines 296–383 already creates every M5 billing table;
M1 migration head is `20261130211329`. Local M5
[`migrations/0002_billing.sql`](../migrations/0002_billing.sql) recreates the
same tables and indexes.

**Impact:** Applying the local migration after M1 causes duplicate-table or
duplicate-index failures; applying it as an alternative omits M1's RLS, roles,
privileges, selected-clinic function and publication setup.

**Correction:** Retire the local executable migration and use M1's Supabase
migration head as the authoritative schema. Preserve relevant design notes in
migration documentation only.

### C2 — M1 receipt digests and local M5 digests are incompatible

**Status:** Verified incompatibility.
**Evidence:** M1 `receipts.py:31–42` hashes canonical JSON over:

```text
[operation, target, version, body]
```

Local M5 [`_helpers.py`](../src/clinic_management/application/billing/_helpers.py)
hashes:

```text
{"operation": operation, "payload": payload}
```

**Impact:** A real M5 workflow using M1's receipt repository would not compute
the same digest as the platform/API boundary. Retries can be treated as changed
payloads rather than authorized replays.

**Correction:** Use the shared M1 `command_digest()` helper and pass the exact
route target, invoice version and validated wire body. Add cross-implementation
digest tests.

### C3 — M5 API adapter duplicates the M1 security boundary

**Status:** Verified architectural conflict.
**Evidence:** M1 `api/platform.py:115–182` owns principal resolution,
correlation IDs and safe error mapping; `api/platform.py:238–256` owns route
registration. Local [`api/billing.py`](../src/clinic_management/api/billing.py)
reimplements header authentication, principal/clinic checks, correlation IDs,
command-status dispatch and error mapping.

**Impact:** Two independent authentication/error/command-status paths can diverge
on scopes, error codes, response envelopes and replay visibility.

**Correction:** Convert M5 to a feature route factory returning M1 `aiohttp`
`RouteDef` objects. Reuse `PlatformHTTP` middleware, injected principal,
correlation ID, command-status route and `ConnectedGateway`.

### C4 — `INVOICE_DRAFTED` is not in M1's event allowlist

**Status:** Verified contract mismatch.
**Evidence:** M1 `domain/shared/events.py:10–24` contains `INVOICE_ISSUED`,
`PAYMENT_RECORDED` and `PAYMENT_REVERSED`, but not `INVOICE_DRAFTED`. The local
M5 branch added it. M1 outbox SQL accepts text, but `DomainEvent` validation is
Python-side.

**Impact:** A draft command emitting the event after platform integration will
fail event construction on the M1 branch unless the shared event contract is
updated.

**Correction:** Coordinate one event-contract change and update platform event,
visibility and desktop tests. Do not maintain divergent allowlists.

## HIGH findings

### H1 — M5 repositories are not registered in M1's transaction binding

**Status:** Verified integration gap.
**Evidence:** M1 `transaction.py:34–49` defines the repository bundle and
`transaction.py:51` expects a `Bind` callback. `bootstrap/serve.py:25–33` exposes
`FeatureAdapters.bind`. The local M5 repository package has no binding in M1's
branch.

**Impact:** M5 workflow cannot run against the shared Postgres transaction until
its invoice, payment, numbering and billing-source adapters are constructed on
M1's active connection.

**Correction:** Add an M5-owned adapter binder through the M1 `FeatureAdapters`
seam. Do not create another transaction class or database pool.

### H2 — Local DB-API connection assumptions differ from M1's psycopg interface

**Status:** Verified compatibility risk.
**Evidence:** M1 uses `psycopg.Connection[DictRow]` and direct connection
`execute()` calls (`postgres.py:16`, `postgres.py:47–55`). Local M5 uses a custom
`DbConnection.cursor()` and tuple/mapping row helper in local
[`_db.py`](../src/clinic_management/infrastructure/persistence/billing/_db.py).

**Impact:** Local fake tests do not prove that actual psycopg `DictRow` values,
transaction timeouts, SQLSTATE exceptions or cursor ownership work through M1's
transaction.

**Correction:** Adapt the repository boundary to M1's `Session`/`DictRow` or
provide a tested compatibility wrapper at the M5 adapter boundary. Test with the
actual M1 transaction and psycopg driver in an isolated target.

### H3 — Local M5 receipt fake and error code differ from M1

**Status:** Verified difference.
**Evidence:** M1 raises `ConflictError(code="COMMAND_CONFLICT", message_key="command.key.conflict")`
at `receipts.py:85–88`. Local M5 tests use `IDEMPOTENCY_KEY_REUSED`.

**Impact:** API clients and tests can observe different conflict codes depending
on whether the fake or M1 adapter is active.

**Correction:** Adopt the M1 shared error code or record a reviewed alias/mapping
in the shared error contract, then update local fakes and tests.

### H4 — Local desktop billing recovery duplicates M1 transport/retry behavior

**Status:** Verified duplication.
**Evidence:** M1 `VisitClient.request()` at `desktop/clients/visit.py:48–92`
retains command keys, sets `If-Match`, performs command-status lookup and uses
`RetryPolicy`. Local [`desktop/clients/billing.py`](../src/clinic_management/desktop/clients/billing.py)
implements an independent recovery loop.

**Impact:** Different retry budgets, timeout semantics and status handling can
produce inconsistent desktop behavior.

**Correction:** Reduce the local client to a billing facade over M1 `VisitClient`
and keep only billing-specific projection/reconciliation behavior.

### H5 — M1's integration race test does not invoke the M5 workflow

**Status:** Verified limitation.
**Evidence:** `tests/integration/test_platform_postgres.py` constructs a
`CommandContext`, computes a digest and writes invoice/payment/receipt/audit/
outbox rows directly inside a fixture helper. It asserts one row and 600 DZD due,
but does not call `BillingWorkflowService.pay()`.

**Impact:** M1 evidence proves platform locking/receipt behavior for the fixture
operation, not M5's repository mappings, domain validation or workflow.

**Correction:** Add a real integration test that injects M5 `BillingWorkflow` and
its actual repository binder into M1 `PostgresTransactions`, then races two real
connections.

### H6 — Runtime dependency integration is pending

**Status:** Verified manifest difference.
**Evidence:** M1 adds `aiohttp==3.14.5` and `psycopg[binary]==3.3.9` to
`requirements.txt`; local M5 base still declares only `tzdata==2026.6`.

**Impact:** M5 cannot be wired to M1's API/driver without adopting M1's reviewed
pinned dependency update and lock file.

**Correction:** Integrate the M1 dependency manifest/lock through the approved
branch workflow. Do not independently regenerate a competing lock.

## MEDIUM findings

### M1 — Invoice-number formatting is application-only

**Status:** Verified design gap, not a defect.
**Evidence:** M1 schema contains `invoice_counter.last_value`, but no SQL format
constraint or number-generation function.

**Impact:** Application adapters must agree on `INV-YYYY-NNNNNNN`; different
feature bindings could generate different display values.

**Correction:** Keep the format in the shared/application contract and add a
number-generation test in the M5 platform integration suite.

### M2 — Command status has no explicit pending/failed wire state

**Status:** Verified contract limitation.
**Evidence:** M1 `ConnectedGateway.command_status()` returns
`CommandReceipt | None`; `api/platform.py:199–208` maps absent results to 404.

**Impact:** Desktop can distinguish committed from absent, but not pending,
failed or an unresolved transaction at the wire level.

**Correction:** Keep unresolved outcomes as UNKNOWN for now, or coordinate a
versioned command-status DTO before adding richer states.

### M3 — RLS/privilege tests are strong platform tests but not feature authorization

**Status:** Verified scope limitation.
**Evidence:** `supabase/tests/platform.sql` verifies schema count, anonymous
access denial, runtime privileges, selected clinic and rollback. M1's
`visible` callback is injected as a peer adapter.

**Impact:** It does not prove M5 cashier permissions, invoice visibility rules or
M4 assignment-to-billing-source checks.

**Correction:** Add M5/M2 authorization tests after the verified identity and
visibility adapter is available.

### M4 — Outbox publication is post-commit, but M5 event visibility is not wired

**Status:** Verified integration gap.
**Evidence:** M1 `outbox.py:10–32` dispatches committed rows and assigns a
publication cursor. `gateway.py:25–38` applies an injected visibility callback.
No M5-specific event visibility mapping is present in the reviewed branch.

**Correction:** Register invoice/payment/reversal visibility rules in the shared
feature adapter and test authorized/unauthorized hints.

### M5 — Local API route contract is not yet an `aiohttp` route factory

**Status:** Verified integration gap.
**Evidence:** M1 requires `Iterable[web.RouteDef]` from `FeatureAdapters.routes`;
local M5 exposes `BillingApi.handle()` instead.

**Correction:** Implement route handlers/factory against M1's `web.Request`,
`CommandContext`, `expected_version` and serialization helpers.

## LOW findings

### L1 — Duplicate Money display utility

Local M5 presenter provides `format_money`; a shared desktop presentation utility
may eventually be preferable. This is non-blocking and can be resolved during
M5 adaptation.

### L2 — Hosted verification cannot identify the deployed Git SHA

PR #54's description states the hosted smoke check proves endpoint readiness and
anonymous denial but cannot identify the deployed Git SHA. This is a release
traceability limitation, not a direct M5 correctness defect.

## 6. Testing assessment

### Strong existing M1 assertions

- All 198 M1 Python files parsed successfully under Python 3.14.
- CI reported green quality, dependencies, CodeQL/analyze and Linux/Windows unit
  checks.
- Platform storage tests assert advisory receipt locking, changed-payload
  rejection, transaction lifetime and rollback behavior.
- Platform bootstrap tests assert readiness failure/success, command-status 404,
  platform-only denial, route composition, TLS listener restrictions and
  publication activity.
- Connected transport tests assert same-key lost-response recovery, one payment
  effect, 400 DZD paid, 600 DZD due, command status, WebSocket hint delivery,
  unauthorized receipt hiding and reconnect revocation behavior.
- SQL tests assert 31-table schema count, anonymous access denial, runtime
  privilege restrictions, tenant isolation and rollback.

### Missing tests before M5 integration

1. Real M5 `BillingWorkflow.draft()` through M1 `PostgresTransactions`.
2. Real M5 `BillingWorkflow.issue()` with the M1 invoice counter.
3. Real M5 `BillingWorkflow.pay()` using two real connections and the M1 receipt
   repository.
4. Same-key replay after a dropped response using the actual M5 route.
5. Changed-payload conflict across the actual API and receipt repository.
6. Stale invoice version after replay lookup through M1.
7. Valid and excessive M5 reversals using invoice-then-payment locks.
8. M5 audit and outbox row atomicity after workflow failure.
9. `INVOICE_DRAFTED` publication and authorized visibility after the shared event
   decision.
10. M5 cashier authorization and cross-clinic invoice/payment denial.
11. Actual desktop billing actions through M1 `VisitClient` rather than the local
    synchronous facade.

## 7. M5-specific integration risks

- **Digest mismatch:** the highest risk for duplicate/rejected retries.
- **Duplicate API boundary:** risk of bypassing M1 principal and visibility logic.
- **Repository binding:** risk of code that passes unit fakes but is never called
  by the real transaction.
- **RLS and runtime role:** local SQL tests do not prove M1's RLS context setting.
- **Deferred receipt FK:** payment insertion must happen in the same transaction
  and commit after receipt insertion.
- **Event allowlist:** draft event can fail before commit if not coordinated.
- **Lock ordering:** any future route must preserve invoice then payment order.
- **Dependency lock:** M1's aiohttp/psycopg versions must be adopted together.
- **M2 authorization:** a synthetic `SECRETARY` cashier grant is not production
  approval.
- **M4 billing source:** service snapshots must come from the finalized visit and
  same patient/clinic transaction.

## 8. Conditions before integration

### Must resolve before local integration

1. Confirm PR #54 merge/review status and obtain the M1 branch in the working tree.
2. Retire the duplicate local migration path.
3. Agree on the canonical digest adapter and conflict code.
4. Decide whether `INVOICE_DRAFTED` is part of the shared event allowlist.
5. Decide the M5 `Bind` integration location without changing M1's transaction
   ownership.

### Can resolve during M5 adaptation

- psycopg `DictRow` mapper details.
- Billing repository registration.
- M1 route handler wiring.
- Desktop billing facade over `VisitClient`.
- Billing-specific event visibility.
- Workflow-level PostgreSQL integration tests.
- Presenter consolidation.

## 9. Final recommendation

**Safe to integrate with conditions.**

PR #54 is technically suitable as the M5 platform dependency based on the
reviewed implementation, tests and architecture. It should not be integrated as
an unreviewed blind merge and should not be treated as proof of M5 billing
correctness.

The M5 branch can proceed after the manual branch integration and the five
preconditions above are recorded. The first M5 adaptation commit should retire
`migrations/0002_billing.sql` and align receipt digest construction, followed by
repository binding and route/desktop adaptation.

No source files, branches, migrations, databases, staging area, commits, pushes
or PR reviews were modified or created by this review.
