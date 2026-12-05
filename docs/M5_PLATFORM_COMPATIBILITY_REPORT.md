# M5 — Pre-commit Platform Compatibility Review

**Review date:** 2 December 2026  
**Repository:** `mohamedeghboudj/clinic-management-system`  
**Local branch:** `feature/s2-billing`  
**Local base:** `f6b063b98369b4951251b8b01b64b1d2ab693bbc`  
**M1 branch reviewed:** `origin/feature/s2-platform-sync`  
**M1 reviewed commit:** `3ffba25bd1f4e9fd0198c99ef5208472b8b52522`  
**Pull request:** [#54](https://github.com/mohamedeghboudj/clinic-management-system/pull/54)  
**Review mode:** Investigation only; no files, branches, migrations, databases or Git history were modified.

## Executive conclusion

The local M5 implementation is **not safe to publish as a draft PR unchanged**.

The most important finding is that M1 PR #54 already owns the complete private
Supabase foundation migration, including all five billing tables and their
indexes. The local [`migrations/0002_billing.sql`](../migrations/0002_billing.sql)
would duplicate tables that already exist at M1 migration head
`20261130211329`. It must not be applied and should be retired or converted into
a non-executable design/reference artifact after coordination.

The local billing persistence adapters also assume a generic DB-API connection
and local `clinic_app` SQL style, while M1's platform supplies a psycopg
`DictRow` connection, transaction-scoped tenant setting, RLS, shared repository
binding and a shared `PostgresReceiptRepository`. The local workflow uses a
custom digest shape and a framework-neutral API/desktop adapter that duplicate
M1's platform responsibilities.

The correct integration direction is to adapt M5 to M1's platform interfaces,
not merge two platform implementations. The local domain/application behavior
is useful, but the persistence, API and desktop adapter layers require
coordination before commit and publication.

## 1. Current repository status

The local working tree is dirty with uncommitted M5 work. The branch was not
switched, staged, committed, pushed or rebased during this review.

Current local changes include:

- `migrations/0002_billing.sql`
- `migrations/README.md` modifications
- `src/clinic_management/domain/shared/events.py` modification adding
  `INVOICE_DRAFTED`
- Local application billing workflow and helpers.
- Local PostgreSQL billing adapters.
- Local framework-neutral API adapter.
- Local desktop billing client and presenter.
- Synthetic billing fixtures and D1–D4 tests.

The M1 branch is a remote-tracking ref only. It was inspected with `git show`,
`git diff`, `git log` and `git ls-tree`; it was not checked out.

## 2. M1 branch and PR status

PR #54 is open and not merged into `main`.

Observed metadata:

- Branch: `feature/s2-platform-sync`.
- Head: `3ffba25bd1f4e9fd0198c99ef5208472b8b52522`.
- Base: `main`.
- Merge state: reported mergeable, but blocked by required review/merge gates.
- Reported successful checks: quality, Linux/Windows unit, dependencies, CodeQL and analyze.
- No human approval was present in the inspected PR review data; the only review
  was an automated comment stating that the reviewer could not complete its
  review because of quota.

M1 branch commits reviewed:

```text
5c9c1ae Create private clinic schema and verify transactional isolation
7e2bc99 Implement scoped visit transactions, API and desktop recovery
2618582 Verify remote PostgreSQL races and support managed HTTPS ingress
3ffba25 Publish Render desktop configuration and hosted smoke check
```

## 3. Database schema comparison — highest priority

### 3.1 M1 already defines every M5 billing table

M1's [`supabase/migrations/20261130211145_clinic_foundation.sql`](https://github.com/mohamedeghboudj/clinic-management-system/blob/3ffba25/supabase/migrations/20261130211145_clinic_foundation.sql)
defines these tables:

| Table | M1 lines | Local migration lines | Finding |
|---|---:|---:|---|
| `invoice` | 296–311 | 7–23 | Duplicate table definition |
| `invoice_line` | 313–331 | 25–51 | Duplicate table definition |
| `invoice_counter` | 333–338 | 53–58 | Duplicate table definition |
| `payment` | 354–368 | 60–77 | Duplicate table definition |
| `payment_reversal` | 370–383 | 79–95 | Duplicate table definition |

M1's migration also defines the shared tables required by billing, including
`clinic`, `patient`, `membership`, `consultation`, `service` and
`command_receipt`, in the same migration head.

### 3.2 Table and column compatibility

The five billing table definitions are materially equivalent between M1 and
local `0002_billing.sql`:

- Same table names under the `clinic_app` schema after migration search-path
  resolution.
- Same clinic-scoped composite primary keys:
  - `(clinic_id, id)` for invoices, lines, payments and reversals.
  - `(clinic_id, year)` for the invoice counter.
- Same invoice columns, including currency, lifecycle status, number, dates,
  void metadata and version.
- Same invoice-line columns, ordered position, source service and source
  consultation links.
- Same exact numeric precision:
  - `numeric(18,2)` for unit price, discount, payment and reversal amounts.
  - `numeric` for quantity and tax rate.
- Same payment methods and invoice status check values.
- Same composite foreign keys to clinic-scoped parent rows.
- Same deferred command-receipt foreign keys for payment and reversal idempotency.
- Same actor/idempotency unique constraints.
- Same three billing indexes:
  - `patient_invoices`
  - `invoice_payments`
  - `payment_reversals`

The M1 schema also adds the operational constraints and privilege model around
these tables. At M1 lines 427–437 it creates `clinic_runtime` and
`clinic_dispatch`, grants scoped runtime privileges and restricts outbox updates.
At lines 446–478 it enables tenant RLS and adds the command-receipt and outbox
version/digest checks.

### 3.3 Differences and conflicts

The following differences matter even where the billing table columns match:

1. **Migration location and lifecycle — CRITICAL**
   - M1 uses Supabase migration head
     `20261130211329`, composed from the foundation migration plus the outbox
     publication migration.
   - Local `0002_billing.sql` is a separate `BEGIN`/`COMMIT` script with no
     Supabase migration revision metadata.
   - Applying local `0002_billing.sql` after M1 would fail with duplicate-table
     errors.
   - Applying it before M1 would conflict with the foundation migration's same
     table names and expected grants/RLS.

2. **Schema qualification — HIGH**
   - Local adapters hard-code `clinic_app.invoice` and related names, which is
     compatible with M1's private schema.
   - Local migration comments say it depends on a future foundation revision,
     but M1's actual foundation revision already includes the billing tables.

3. **RLS and grants — HIGH**
   - M1's migration applies tenant RLS to all tables with `clinic.tenant`.
   - Local migration creates tables and indexes but does not reproduce M1's
     role creation, grants, RLS, selected-clinic function, append-only/least-
     privilege model or publication sequence.
   - Retaining local migration as an executable migration would produce an
     incomplete and conflicting schema.

4. **Invoice-number semantics — MEDIUM**
   - Both schemas contain `invoice_counter(clinic_id, year, last_value)`.
   - Neither M1 SQL nor the local SQL constrains or stores the formatted string
     beyond the invoice `number` column.
   - The local application decision is `INV-YYYY-NNNNNNN`; M1 does not encode
     that formatting in SQL. This should remain an application-level coordinated
     decision.

5. **Event constraint — HIGH**
   - M1's migration has `event_type text NOT NULL` but no PostgreSQL event-type
     check constraint.
   - M1's Python `EVENT_TYPES` allowlist at the reviewed commit does **not** include
     `INVOICE_DRAFTED`.
   - Local M5 added `INVOICE_DRAFTED` to its local allowlist. This event is not
     accepted by the M1 branch's Python event module until the shared event
     contract is coordinated.

### 3.4 Migration recommendation

**Do not apply or publish `migrations/0002_billing.sql` as an executable migration.**

Recommended disposition after approval:

- Retire the duplicate local migration from the implementation path.
- Preserve the schema comparison and M1 migration dependency in the compatibility
  report or a reviewed migration note.
- Treat M1's Supabase migration head `20261130211329` as the authoritative schema
  source.
- Adapt M5 repositories to M1's already-created tables and grants.

This is a proposed change only; no deletion or modification was performed during
this investigation.

## 4. Transaction compatibility

### 4.1 Compatible foundations

M1's [`PostgresTransaction`](https://github.com/mohamedeghboudj/clinic-management-system/blob/3ffba25/src/clinic_management/infrastructure/persistence/transaction.py)
provides the shared transaction shape expected by the M5 workflow:

- One psycopg connection per workflow transaction.
- Tenant setup through `SELECT set_config('clinic.tenant', %s, true)`.
- Statement timeout of 8 seconds.
- Lock timeout of 3 seconds.
- Repository bundle bound to the same connection.
- `invoices`, `payments`, `numbers` and `billing_source` properties.
- `receipts` bound to the same connection.
- `stage_audit()` and `stage_event()`.
- Explicit `commit()` and rollback/connection close behavior.

This matches the conceptual `VisitTransaction` boundary, but the concrete M1
class is not type-compatible with every local adapter assumption yet.

### 4.2 Incompatibilities

#### CRITICAL — local DB-API adapter interface is not M1's concrete interface

M1 uses psycopg connections with `DictRow` results and direct connection
`execute()` calls at:

- `postgres.py:16` — `Session = psycopg.Connection[DictRow]`.
- `postgres.py:47–53` — `conn.execute(...)` and tenant setup.
- `transaction.py:70–73` — binding repositories and receipts.
- `transaction.py:150–185` — audit/outbox writes via `self.connection.execute()`.

Local billing adapters instead require a custom connection protocol exposing
`cursor()`, with helper functions in
[`_db.py`](../src/clinic_management/infrastructure/persistence/billing/_db.py)
calling `cursor.execute()` and `fetchone/fetchall`.

M1's psycopg connection does have compatible cursor capabilities at the driver
level, but the local adapters do not consume the existing `Session`/`DictRow`
contract and their row-shape assumptions were only tested with local fakes.
This must be adapted and real-connection tested before integration.

#### HIGH — repository registration is absent

M1's `Repositories` bundle in `transaction.py:34–49` expects one binding function
to construct all feature adapters, including `invoices`, `payments`, `numbers`
and `billing_source`. The local M5 adapters are not registered in M1's
`FeatureAdapters.bind` path. A simple PR merge would leave the workflow using
M1's composition without M5 repositories.

#### HIGH — M1 receipt adapter is authoritative and local workflow fakes are not

M1's `PostgresReceiptRepository.lock_and_find()` at `receipts.py:75–90`:

- Validates 32-byte digests.
- Sets an advisory transaction lock based on clinic, actor and command key.
- Reads the actor/clinic/key-scoped receipt.
- Returns the receipt before stale-version validation.
- Raises `COMMAND_CONFLICT` for operation/digest mismatch.

This is the correct platform implementation. The local test receipt fake uses
`IDEMPOTENCY_KEY_REUSED` and the local workflow's custom digest shape. The real
M1 adapter must replace the fake; error-code and digest compatibility require
coordination.

#### COMPATIBLE — transaction commit and staged effects

M1's transaction stages audit/outbox rows on the same connection and commits once.
The local workflow stages receipt, audit and event before `tx.commit()`, which is
architecturally aligned. This still requires integration testing with the real
M1 transaction.

## 5. Repository compatibility

### Invoice repository

Local [`PostgresInvoiceRepository`](../src/clinic_management/infrastructure/persistence/billing/invoice.py):

- Uses `clinic_app.invoice` and `clinic_app.invoice_line`.
- Includes clinic predicates.
- Uses `FOR UPDATE` for invoice locks.
- Uses `UPDATE ... WHERE clinic_id ... AND version = %s RETURNING version`.
- Derives summaries from the payment ledger.

These SQL statements target the same table/column model M1 created at migration
lines 296–338 and use the same billing indexes.

### Payment repository

Local [`PostgresPaymentRepository`](../src/clinic_management/infrastructure/persistence/billing/payment.py):

- Uses the same payment and reversal columns as M1.
- Uses `FOR UPDATE` for payment reversal locking.
- Provides local `get()` and `get_for_update()` methods not present in the
  published `PaymentRepository` protocol.

The adapter-level lookup is conceptually compatible with the required reversal
lock order, but it must be exposed through M1's repository binding and tested on
real psycopg rows.

### CRITICAL — local adapters are not yet M1-bound

M1's transaction binding is the integration point. The local M5 adapter package
is currently instantiated only by local tests; there is no M1 `Bind`/feature
adapter implementation that constructs these repositories on the M1 connection.
Do not publish this as if the remote repository path were wired.

### MEDIUM — real row and exception behavior is unverified

Local mapping tests use tuple/mapping fakes. M1 uses psycopg `DictRow`,
`psycopg.errors` and transaction-level `OperationalError` handling. The local
adapter's broad driver exception translation and cursor lifecycle must be tested
against M1's actual connection in an isolated environment.

## 6. Command receipt and idempotency compatibility

### M1 behavior

M1's receipt repository uses:

```text
command_digest(operation, target, version, body)
```

It serializes `[operation, target, version, body]` with sorted JSON keys,
UTF-8 encoding, `allow_nan=False` and SHA-256. It also serializes missing-key
races with a PostgreSQL advisory transaction lock.

The receipt table enforces:

- Primary key `(clinic_id, actor_id, command_key)`.
- 32-byte request digest check.
- Deferred payment/reversal receipt foreign keys.
- Result type and version storage.

### CRITICAL — local digest is incompatible

Local [`digest()`](../src/clinic_management/application/billing/_helpers.py)
hashes:

```text
{"operation": operation, "payload": payload}
```

It does not include M1's separate route target and version fields in the same
canonical array. Consequently, a local M5 workflow using the real M1 receipt
repository cannot safely replay a command previously hashed by the API platform,
and the platform's digest expectations cannot be asserted from the local digest.

The workflow must be adapted to call the shared M1 `command_digest()` with:

- The exact qualified operation, e.g. `BillingWorkflow.pay`.
- The route target, e.g. invoice UUID or payment UUID.
- The expected invoice version.
- The canonical validated request body.

The existing local fake tests should be updated to use the same digest helper.

### HIGH — local conflict code differs

Local test receipt behavior uses `IDEMPOTENCY_KEY_REUSED`; M1 raises
`COMMAND_CONFLICT`. The shared error-code catalog currently documents
`IDEMPOTENCY_KEY_REUSED`, while M1's concrete adapter uses `COMMAND_CONFLICT`.
This requires one coordinated error-code decision before committing M5 API
behavior.

### COMPATIBLE — replay ordering

Both the local workflow design and M1 receipt implementation perform replay
lookup before stale-version rejection. This is correct and should be preserved.

## 7. Event compatibility

### CRITICAL — `INVOICE_DRAFTED` is not accepted by M1's event module

The local M5 change adds `INVOICE_DRAFTED` to
[`src/clinic_management/domain/shared/events.py`](../src/clinic_management/domain/shared/events.py).
The M1 branch still has the original allowlist, which contains `INVOICE_ISSUED`,
`PAYMENT_RECORDED` and `PAYMENT_REVERSED`, but not `INVOICE_DRAFTED`.

M1's database does not add an event-type check constraint, so SQL insertion would
not reject the string. However, Python event construction on the merged platform
would reject it via `DomainEvent.__post_init__`, and the platform's outbox and
change-hint layers would carry an event the shared code does not currently
recognize.

The local event change must be coordinated as a shared contract update in the
M1 integration. It cannot remain only on the M5 branch.

## 8. API integration compatibility

### M1 API composition

M1's `make_app()` in `src/clinic_management/api/platform.py:238–256` owns:

- `/api/v1/health/ready`.
- `/api/v1/commands/{key}`.
- `/api/v1/events`.
- Authentication middleware.
- Correlation IDs.
- Error mapping.
- Principal resolution.
- Feature route injection.

M1's `FeatureAdapters` in `src/clinic_management/bootstrap/serve.py:25–33`
expects a route factory receiving `PostgresTransactions` and a `Bind` function.
M1's `application()` passes feature routes through
`adapters.routes(PostgresTransactions(runtime, adapters.bind))`.

### CRITICAL — local API adapter duplicates platform responsibilities

Local [`BillingApi`](../src/clinic_management/api/billing.py) independently:

- Validates bearer and clinic headers.
- Generates correlation IDs.
- Maps errors.
- Owns command-status dispatch.
- Dispatches billing paths.

M1's platform already owns these concerns. Registering local `BillingApi.handle()`
inside M1 without refactoring would create a competing request boundary and could
double-validate or diverge from M1's principal, error and command-status behavior.

### HIGH — route registration is not wired

M1 requires `Iterable[web.RouteDef]` feature routes. The local adapter exposes a
framework-neutral `handle()` method and does not provide an `aiohttp.web.RouteDef`
factory. It is not directly pluggable into `FeatureAdapters.routes`.

### COMPATIBLE — public route shapes and headers

The local adapter and M1 platform agree on:

- `/api/v1` prefix.
- Bearer authentication model.
- `X-Clinic-ID`.
- `Idempotency-Key` on mutations.
- Quoted `If-Match` versions.
- Correlation IDs.
- Stable error categories and command receipts.

This compatibility is structural only; route registration and platform ownership
still need a coordinated integration implementation.

## 9. Desktop integration compatibility

### M1 desktop behavior

M1's [`VisitClient`](https://github.com/mohamedeghboudj/clinic-management-system/blob/3ffba25/src/clinic_management/desktop/clients/visit.py)
already provides the platform transport:

- Validated API URL construction under `/api/v1`.
- Bearer and clinic headers.
- Idempotency-Key retention.
- Quoted If-Match headers.
- Shared `RetryPolicy`.
- Command-status lookup at `/commands/{key}`.
- Same-key retry after response loss.
- HTTP error mapping.
- Authenticated WebSocket subscription.
- Reconnect/refetch callback behavior.
- Duplicate event suppression.

### HIGH — local billing client duplicates M1 recovery

Local [`desktop/clients/billing.py`](../src/clinic_management/desktop/clients/billing.py)
implements its own synchronous `recover_payment()` loop and `RecoveryState`,
while M1's `VisitClient.request()` and `RetryPolicy.run()` already implement
same-key command recovery and transport retries.

The local billing client should be reduced to a billing-specific facade/presenter
that delegates command execution and recovery to M1's `VisitClient`, rather than
shipping a second transport/retry implementation.

### MEDIUM — local presenter is compatible but not composed

Local [`desktop/presenters/billing.py`](../src/clinic_management/desktop/presenters/billing.py)
formats authorized billing DTOs and does not perform calculations, which is
compatible with M1's thin-client architecture. It currently has no integration
with `VisitClient`, GUI-thread callbacks or event-driven refetch.

### HIGH — dependency manifests are incomplete locally

M1 adds `aiohttp==3.14.5` and `psycopg[binary]==3.3.9` to runtime requirements.
The local repository's [`requirements.txt`](../requirements.txt) still contains
only `tzdata==2026.6`. The local framework-neutral adapters do not require those
packages yet, but M5 cannot be wired to M1's platform without consuming M1's
approved locked dependencies.

Do not independently add or regenerate dependency locks before coordinating the
shared platform merge.

## 10. Event and outbox integration

M1's `PostgresTransaction.stage_event()` inserts the event into
`clinic_app.outbox_event` on the same connection. M1's outbox dispatcher later
assigns publication numbers and marks rows delivered in a separate dispatch
transaction.

M1's `ConnectedGateway` filters change hints through the current `visible`
function before returning receipts or events. The M1 platform does not currently
recognize the local `INVOICE_DRAFTED` value in its Python allowlist.

The local M5 event staging call is structurally compatible for
`INVOICE_ISSUED`, `PAYMENT_RECORDED` and `PAYMENT_REVERSED`, but not for
`INVOICE_DRAFTED` until the shared event allowlist is merged.

## 11. Reusable integration tests and evidence

### Reusable platform tests

The following M1 tests can be reused as platform fixtures after M5 route/repository
wiring, but they do not automatically verify the local BillingWorkflow:

- `tests/integration/test_platform_postgres.py`
  - Uses real PostgreSQL adapters and two concurrent workers.
  - Exercises a synthetic same-key payment fixture and asserts one payment row,
    one receipt and 600 DZD due.
  - Current fixture writes SQL directly rather than invoking M5's workflow.
- `tests/verification/test_connected_transport.py`
  - Exercises M1's `VisitClient`, `RetryPolicy`, command-status lookup and
    WebSocket change delivery with a synthetic peer adapter.
  - It verifies transport behavior, not M5 invoice/payment persistence.
- `tests/verification/test_platform_storage.py`
  - Verifies receipt digest locking, transaction lifetime, scoped storage and
    publication cursors.
- `tests/verification/test_platform_retry.py`
  - Verifies bounded retries and status lookup before replaying a keyed command.
- `tests/verification/test_platform_bootstrap.py`
  - Verifies readiness, route composition, identity/visibility injection and
    platform-only startup behavior.
- `supabase/tests/payment_atomicity.sql`
  - Verifies table-level deferred receipt constraints and atomic ledger/effect
    behavior with synthetic rows.
- `supabase/tests/platform.sql`
  - Verifies 31-table schema count, RLS/privilege restrictions and rollback.

### Evidence classification

- **Platform evidence:** M1's checks prove the shared connection, receipt,
  outbox, transport and authorization infrastructure.
- **Not M5 workflow evidence:** M1's SQL race fixture does not call
  `BillingWorkflowService.draft/issue/pay/reverse`; its payment SQL is a peer
  fixture implementation.
- **Required M5 evidence:** Wire the real M5 repositories and workflow into the
  M1 `Bind`/route factories, then repeat the two-connection payment race using
  the actual workflow.

## 12. Other teammate dependencies

| Issue | Current status | Available in PR #54 | Remaining |
|---|---|---|---|
| #40 | Open | Shared DB session, transaction, receipt storage, API platform, migrations, outbox and readiness | Review/merge, M5 repository binding, identity adapter, final route registration |
| #41 | Open | No production Supabase identity/membership adapter in the inspected PR; M1 has `PendingIdentity` in the standalone serve bootstrap | Verified principal resolver, approved cashier/payment grants, direct authorization evidence |
| #44 | Open | No clinical feature implementation in PR #54; only the `FeatureAdapters` extension point | Finalized visit source, clinical repositories and billing-source binding |
| #47 | Open | Shared desktop `VisitClient`, retry and WebSocket reconnect code is present | Integration with billing actions/presenters, actual GUI composition and two-workstation run |

## 13. Critical issues before committing

### CRITICAL

1. **Do not commit or publish local `migrations/0002_billing.sql` as an executable
   migration.** M1 already creates all five billing tables and indexes in its
   Supabase foundation migration.
2. **Do not merge the local API adapter as a second request boundary.** Refactor
   billing routes into M1's `aiohttp` feature-route factory and use M1's
   middleware/principal/correlation/error handling.
3. **Align the local workflow digest with M1's `command_digest(operation, target,
   version, body)`.** Current local and platform digests are incompatible.
4. **Coordinate `INVOICE_DRAFTED`.** M1's event allowlist does not include it;
   either add it in the shared event contract and tests or omit draft outbox
   publication under an approved decision. Do not silently ship divergent
   allowlists.
5. **Bind the M5 repositories into M1's `PostgresTransaction` repository bundle
   and test them with real psycopg `DictRow` connections.** Local fake-only
   adapter tests are insufficient for publication.

### HIGH

1. Resolve M1 versus local conflict code (`COMMAND_CONFLICT` versus
   `IDEMPOTENCY_KEY_REUSED`) through a shared error-code decision.
2. Consume M1's locked `aiohttp`/psycopg runtime dependencies through the shared
   dependency-lock update; do not add a parallel lock independently.
3. Replace the local synchronous desktop recovery client with a billing facade on
   M1 `VisitClient` and `RetryPolicy`.
4. Add real workflow-level integration tests to M1's PostgreSQL race/atomicity
   fixtures; M1's current SQL race is not proof of M5 workflow behavior.
5. Verify M1's `PostgresTransaction.commit()` and connection close semantics with
   the M5 workflow, especially receipt FK deferral and audit/outbox staging.

## 14. Issues safe to defer until PR #54 merges

### MEDIUM

- Refactor framework-neutral API serialization into M1 route factories after the
  platform branch is merged.
- Integrate billing presenters with M1's GUI-thread refresh callback and WebSocket
  change hints.
- Add invoice/balance event visibility rules to the M1 `visible` adapter.
- Add command status pending/failed state DTOs if the team extends the current
  `CommandReceipt | None` contract.
- Update `docs/runbook.md` with the final approved migration head and hosted alias.
- Re-run full CI after dependency lock and platform merge.

### LOW

- Consolidate duplicate Money formatting helpers if the desktop design selects a
  shared locale utility.
- Add a public API package export after route composition is finalized.
- Improve report cross-links after the integration PR is accepted.

## 15. Exact proposed file modifications

No modifications were made during this review. The following are proposals only:

1. **Retire or relocate** [`migrations/0002_billing.sql`](../migrations/0002_billing.sql)
   because M1's Supabase migration already owns the billing tables.
2. **Update** [`migrations/README.md`](../migrations/README.md) to identify
   `20261130211329` as the authoritative M1 head and remove the local executable
   migration path.
3. **Modify** [`src/clinic_management/application/billing/_helpers.py`](../src/clinic_management/application/billing/_helpers.py)
   so the digest delegates to M1's `command_digest` shape, or move the canonical
   helper into the shared application/infrastructure port.
4. **Modify** [`src/clinic_management/application/billing/workflow.py`](../src/clinic_management/application/billing/workflow.py)
   only as needed to pass route target/version/body components expected by the
   shared digest and to use the coordinated conflict code.
5. **Modify** [`src/clinic_management/api/billing.py`](../src/clinic_management/api/billing.py)
   to expose an M1-compatible `aiohttp.web.RouteDef` factory instead of owning
   authentication, correlation, command status and error middleware.
6. **Modify** [`src/clinic_management/infrastructure/persistence/billing/invoice.py`](../src/clinic_management/infrastructure/persistence/billing/invoice.py),
   [`payment.py`](../src/clinic_management/infrastructure/persistence/billing/payment.py),
   [`_db.py`](../src/clinic_management/infrastructure/persistence/billing/_db.py) and
   [`_mapping.py`](../src/clinic_management/infrastructure/persistence/billing/_mapping.py)
   to consume M1 psycopg `Session`/`DictRow` behavior and repository binding.
7. **Modify** [`src/clinic_management/desktop/clients/billing.py`](../src/clinic_management/desktop/clients/billing.py)
   to become a billing-specific facade over M1 `VisitClient`, not a second retry
   and command-status transport.
8. **Modify** [`src/clinic_management/domain/shared/events.py`](../src/clinic_management/domain/shared/events.py)
   through a coordinated shared-contract change if `INVOICE_DRAFTED` is retained.
9. **Add or modify** M5 integration tests to invoke the real workflow through the
   M1 transaction/repository binding, rather than SQL-only fixture writes.

These changes are intentionally not applied in this investigation-only review.

## 16. Recommended commit boundaries and messages

After coordination and approval, use small reviewable commits:

1. `refactor(m5): align billing digest with platform receipt contract`
   - Shared canonical digest shape, conflict code and focused replay tests.
2. `refactor(m5): bind billing repositories to platform transactions`
   - psycopg row/session compatibility, repository registration and adapter tests.
3. `chore(m5): retire duplicate billing migration`
   - Remove/relocate the duplicate local SQL and update migration ownership docs.
4. `feat(m5): register billing routes in platform composition`
   - Route factory only; reuse M1 auth, error, correlation and command-status
     middleware.
5. `feat(m5): integrate billing recovery with VisitClient`
   - Billing-specific facade/presenter over the shared desktop transport.
6. `test(m5): verify workflow against isolated platform PostgreSQL`
   - Real two-connection payment race, rollback, receipt replay, audit/outbox and
     600 DZD balance evidence.

Do not create these commits until the contract decisions and M1 PR integration
path are approved.

## 17. Recommended integration strategy

1. Keep the current branch and working tree untouched while M1 PR #54 remains
   unmerged.
2. Coordinate the five critical items above with M1, especially migration
   ownership, digest shape, event allowlist, route factory and repository binding.
3. After PR #54 merges, update local `feature/s2-billing` from the reviewed main
   using the team's approved normal merge/update procedure; do not rebase or force
   push.
4. Retire the duplicate migration before any isolated database execution.
5. Register M5 repositories in the M1 `FeatureAdapters.bind` function.
6. Convert M5 route handlers to M1 `aiohttp` feature routes and reuse
   `PlatformHTTP` for identity, headers, correlation IDs, errors and command status.
7. Replace the local billing client transport with a facade over `VisitClient` and
   `RetryPolicy`.
8. Add the real workflow-level PostgreSQL tests and run them only against the
   approved isolated synthetic target.
9. Re-run the full quality suite, hosted smoke check and two-workstation journey.
10. Obtain independent M1 testing and required M2/M3 human reviews before opening
    or publishing the draft PR.

## 18. Draft PR safety decision

**Current decision: NO — not safe to publish as a draft PR unchanged.**

Reasons:

- Duplicate executable migration conflicts with M1's authoritative schema head.
- M5 digest is incompatible with M1 receipt persistence.
- Local API adapter duplicates M1's platform boundary.
- Local desktop recovery duplicates M1 `VisitClient`/`RetryPolicy`.
- M5 repositories are not registered in M1's transaction bundle.
- `INVOICE_DRAFTED` diverges from M1's event allowlist.
- Real workflow-level PostgreSQL verification is not present.

The local implementation is valuable as an application/domain and adapter draft,
but it requires the coordinated integration changes above before even a draft PR
should be published.

## Recommended next action

Stop here and coordinate with M1 before modifying code. The first decision needed
is migration ownership: retire the local executable billing migration and target
M1's `20261130211329` Supabase head. Then coordinate the digest contract,
`INVOICE_DRAFTED` event decision, M5 repository binding and M1 route/desktop
integration points. Resume implementation only after those decisions are recorded.
