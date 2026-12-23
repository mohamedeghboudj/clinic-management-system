# M5 — Final Sprint 2 Platform Adaptation Report

**Date:** 3 December 2026
**Repository:** `mohamedeghboudj/clinic-management-system`
**Branch:** `feature/s2-billing`
**Integration baseline:** `5aefff5`
**M1 platform commit:** `3ffba25`
**Preserved M5 backup:** `69a4232`
**Assigned issues:** [#45](https://github.com/mohamedeghboudj/clinic-management-system/issues/45), [#46](https://github.com/mohamedeghboudj/clinic-management-system/issues/46)
**Report status:** Final corrective local adaptation report with read-only M4 PR #55 dependency review; no Git operations performed

## 1. Executive summary

The M5 billing/payment-recovery implementation was adapted to the integrated M1
Sprint 2 platform without replacing the existing M5 domain behavior or introducing
competing transaction, authentication or desktop transport infrastructure.

The following checkpoints are complete and locally verified:

1. M1 Supabase schema ownership was adopted and the duplicate executable billing
   migration was retired.
2. Billing repositories were made compatible with the shared psycopg session and
   mapping-row boundary while retaining caller-owned transaction lifecycle.
3. Billing repository binding was added as a wrapper around M1's `Repositories`
   binder, replacing only M5 billing slots.
4. Billing workflow digest construction now uses the canonical shared command digest.
5. Receipt conflict behavior was aligned with M1's `COMMAND_CONFLICT` contract.
6. Existing replay, stale-version, payment allocation, reversal and rollback behavior
   was preserved and regression-tested.
7. Billing aiohttp routes were exposed through M1's shared middleware boundary.
8. Desktop billing writes and recovery were adapted to the shared `VisitClient.request`
   contract with original-key recovery and exact Decimal wire decoding.
9. Added the M5-owned billing view coordinator for invoice loading, issuance, partial
   payment, reversal, error/loading/recovery states and authorized refresh.
10. Prepared gated workflow-level PostgreSQL tests using the actual M5 workflow,
    M1 transactions and M5 binder.
11. Added focused route, binder, desktop facade, desktop view and platform bridge tests.
12. Full local quality, regression, security, dependency and model checks passed,
    including the mandatory per-module coverage gate.

The result is **locally complete for the independently implementable adaptation layer**,
but it is **not final connected Sprint 2 acceptance evidence**. The actual M5 workflow
has not been executed against PostgreSQL, no migration was run, and final composition
still depends on M2 identity/authorization, M4's finalized billing source, event
visibility coordination and an approved isolated PostgreSQL target.

No source code changes were made for this report. This report update performed no
Git operations. Current staging and commit state remains under the user's control.

## 2. Historical repository snapshot

The following status listing is a historical snapshot captured during the adaptation
checkpoint. It is not a current staging or worktree result and must not be used to
infer the present Git index state. The duplicate migration was retired in that
checkpoint:

```text
 D migrations/0002_billing.sql
 M migrations/README.md
 M src/clinic_management/api/billing.py
 M src/clinic_management/application/billing/_helpers.py
 M src/clinic_management/application/billing/workflow.py
 M src/clinic_management/desktop/clients/billing.py
 M src/clinic_management/infrastructure/persistence/billing/_db.py
 M src/clinic_management/infrastructure/persistence/billing/_invoice_lines.py
 M src/clinic_management/infrastructure/persistence/billing/invoice.py
 M src/clinic_management/infrastructure/persistence/billing/numbering.py
 M src/clinic_management/infrastructure/persistence/billing/payment.py
 M src/clinic_management/infrastructure/persistence/receipts.py
 M tests/integration/test_platform_postgres.py
 M tests/support/billing_workflow.py
 M tests/unit/api/test_billing_api.py
 M tests/unit/desktop/test_billing_client_presenter.py
 M tests/unit/infrastructure/test_billing_persistence_mapping.py
?? docs/M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md
?? docs/M5_PLATFORM_ADAPTATION_REPORT.md
?? docs/M5_PLATFORM_ADAPTATION_FINAL_REPORT.md
?? src/clinic_management/api/billing_routes.py
?? src/clinic_management/application/billing/platform.py
?? src/clinic_management/application/contracts/commands.py
?? src/clinic_management/infrastructure/persistence/billing/platform.py
```

`git diff --check` passed. The final report does not delete or replace earlier
reports. Preserved reports include:

- [`M5_PLATFORM_COMPATIBILITY_REPORT.md`](M5_PLATFORM_COMPATIBILITY_REPORT.md)
- [`M5_PLATFORM_ADAPTATION_REPORT.md`](M5_PLATFORM_ADAPTATION_REPORT.md)
- [`M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md`](M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md)

The older `M5_SPRINT2_REPORT.md` and `M5_PLATFORM_ADAPTATION_STEP_REPORT.md` are not
present in this checkout; their available implementation evidence is consolidated in
[M5_PLATFORM_ADAPTATION_REPORT.md](M5_PLATFORM_ADAPTATION_REPORT.md) and this report.

## 3. Completed implementation checkpoints

### 3.1 Database schema alignment — completed

M1's ordered Supabase migrations are the sole Sprint 2 schema authority:

- `supabase/migrations/20261130211145_clinic_foundation.sql`
- `supabase/migrations/20261130211329_outbox_publication.sql`

The foundation migration owns the five M5 billing tables:

- `invoice`
- `invoice_line`
- `invoice_counter`
- `payment`
- `payment_reversal`

It also owns the shared clinic-scoped parent tables, command receipts, audit records,
outbox records, roles, indexes, constraints and RLS policies required by billing.

**Confirmation:** the duplicate executable [0002_billing.sql](../migrations/0002_billing.sql)
has been retired from the working tree. Its design information is preserved by the
migration ownership documentation in [migrations/README.md](../migrations/README.md).
No migration was executed and no database was contacted.

### 3.2 PostgreSQL repository and transaction adaptation — completed locally

The billing persistence adapters remain transaction-scoped and do not commit or
rollback independently. They accept M1's psycopg `Session` boundary as well as the
existing focused DB-API test doubles.

Implemented compatibility details:

- M1 `Session` connections are used through transaction-owned cursors.
- Mapping rows, including psycopg `DictRow`, are supported by row reconstruction.
- Invoice, line, payment, reversal and counter SQL uses M1's `clinic_app` schema.
- Clinic predicates remain present on every billing read/write path.
- Invoice writes preserve optimistic `version` predicates.
- Invoice reads and payment reversal paths retain `FOR UPDATE` locking.
- Reversal locking remains invoice first, payment second.
- Money values are reconstructed as exact `Decimal`-backed `Money` objects.
- Invoice numbers are allocated using the M1 `invoice_counter` table and can read
  either positional or mapping-style `last_value` results.
- No repository owns connection closure, commit or rollback.

The binder in [billing/platform.py](../src/clinic_management/infrastructure/persistence/billing/platform.py)
wraps the shared M1 `Bind` function, calls the peer binder on the same connection,
and replaces only `invoices`, `payments` and `numbers`. M2/M4-owned repositories and
the shared `billing_source` remain in the peer bundle.

**Locally verified:** binder construction with a contract-compatible `Repositories`
bundle; persistence mappings, SQL statements, locks, optimistic saves and error paths.

**Not yet verified:** a real M5 workflow invocation through live
`PostgresTransactions`, RLS, runtime privileges, deferred receipt foreign keys or
PostgreSQL concurrency.

### 3.3 Canonical digest and receipt integration — completed locally

[commands.py](../src/clinic_management/application/contracts/commands.py) provides the
single canonical implementation:

```text
command_digest(operation, target, version, body)
```

It serializes `[operation, target, version, body]` using sorted keys, UTF-8,
`ensure_ascii=False`, `allow_nan=False` and compact separators, then returns SHA-256.
The M1 receipt module imports this shared helper, avoiding a duplicate digest
implementation while retaining the existing receipt import surface.

The billing workflow now hashes explicit normalized components for:

- `BillingWorkflow.draft`
- `BillingWorkflow.issue`
- `BillingWorkflow.pay`
- `BillingWorkflow.reverse`

The local fake receipt repository now returns M1's:

```text
code=COMMAND_CONFLICT
message_key=command.key.conflict
```

Replay remains before stale-version rejection. Same-key replay does not create a
second financial effect, and changed payload reuse remains a conflict.

**Important coordination point:** draft has no invoice UUID before creation. The local
implementation uses the patient UUID as its deterministic target. This is locally
consistent and tested, but the final cross-feature draft target convention must be
confirmed with M1 before merge.

### 3.4 Payment locking and event contract — locally implemented

Payment and reversal behavior preserves:

- invoice row locking before balance validation;
- payment locking after the parent invoice lock for reversals;
- optimistic invoice version advancement on payment and reversal;
- over-allocation rejection;
- invalid reversal rejection;
- same-key replay and changed-key conflict behavior.

`INVOICE_DRAFTED` is in the current Python `EVENT_TYPES` allowlist alongside the
existing shared events. M1's outbox table stores event types as text, so the SQL
column itself does not reject the value.

**Still required:** the shared application visibility callback must explicitly map
billing invoice/payment/reversal resources and `INVOICE_DRAFTED` to authorized
visibility. Final event delivery and desktop refresh for this event remain unverified.

### 3.5 API integration — route adapter complete, composition pending

[api/billing_routes.py](../src/clinic_management/api/billing_routes.py) supplies M1
`web.RouteDef` registrations for:

- `POST /api/v1/invoices`
- `POST /api/v1/invoices/{invoice_id}/issue`
- `POST /api/v1/invoices/{invoice_id}/payments`
- `POST /api/v1/payments/{payment_id}/reversals`
- `GET /api/v1/invoices/{invoice_id}`
- `GET /api/v1/invoices/{invoice_id}/balance`

[api/billing.py](../src/clinic_management/api/billing.py) uses the request path and
M1 middleware-provided principal and correlation ID. It does not authenticate tokens,
resolve clinic membership or create a second API server. M1's shared platform remains
the owner of those concerns and of the command-status endpoint.

**Locally verified:** a synthetic authenticated request through M1 `make_app()` and
billing route factory; wire validation and response serialization.

**Still required:** production `FeatureAdapters` composition with M2 identity,
M4 workflow/source adapters, policy, clock, ID generator and command-status lookup.

### 3.6 Desktop client, payment recovery and M5-owned billing view — locally complete, final app composition pending

The billing client in [desktop/clients/billing.py](../src/clinic_management/desktop/clients/billing.py)
now delegates through the shared `VisitClient.request()` contract:

- payment command: `POST /invoices/{invoice_id}/payments`;
- original `Idempotency-Key` is retained;
- original invoice `If-Match` version is retained;
- invoice summary and balance use shared GET requests;
- ambiguous outcomes query `GET /commands/{key}`;
- 404 means the command is still unresolved and recovery continues within the
  bounded budget;
- a found receipt triggers summary and balance refetch;
- wire receipts, summaries, balances and Money use exact Decimal decoding;
- recovery never posts a replacement payment command.

**Locally verified:** keyed request shape, lost-response recovery, no duplicate
repost, receipt decoding, summary/balance decoding and 600 DZD outstanding projection.

The M5-owned view coordinator in [desktop/views/billing.py](../src/clinic_management/desktop/views/billing.py)
provides display state and actions for invoice loading, issuance, partial payment,
payment reversal, loading/error states, unresolved payment outcomes and authorized
refresh. A real Tkinter graphical window is provided by
[scripts/billing_gui_demo.py](../scripts/billing_gui_demo.py). Its synthetic payment
recovery and receipt display were demonstrated manually. However, clear unknown-
outcome messaging and duplicate-submission prevention were not fully confirmed
through manual GUI testing; they are covered by automated tests and remain a manual
acceptance follow-up. The window uses the existing billing client, presenter and view
coordinator with a synthetic in-memory transport; it does not own authentication, SQL
or business calculations.

The actual production desktop shell/window composition and live two-workstation
HTTP/WebSocket billing acceptance remain dependent on the shared application shell
and M2/M4 integrations. The standalone graphical demonstration is independently
runnable locally. M1's `VisitClient` owns the actual retry, command-status and
WebSocket transport; M5 owns the billing facade, presenter and GUI view.

## 4. Every modified, created and removed file

### Removed

| File | Purpose | Final status |
|---|---|---|
| [migrations/0002_billing.sql](../migrations/0002_billing.sql) | Duplicate local executable billing schema | Retired as an uncommitted deletion |

### Modified source and documentation

| File | Purpose of change |
|---|---|
| [migrations/README.md](../migrations/README.md) | Documents M1 Supabase migration ownership and prohibits the duplicate SQL. |
| [api/billing.py](../src/clinic_management/api/billing.py) | Adds M1-bound aiohttp handler factories and correlation propagation while retaining framework-neutral validation/serialization. |
| [application/billing/_helpers.py](../src/clinic_management/application/billing/_helpers.py) | Delegates request digest creation to the canonical shared helper. |
| [application/billing/workflow.py](../src/clinic_management/application/billing/workflow.py) | Supplies explicit target/version/body digest components without changing business operations. |
| [desktop/clients/billing.py](../src/clinic_management/desktop/clients/billing.py) | Adds keyed VisitClient-style payment writes, async status recovery, exact wire decoders and summary/balance refetch. |
| [persistence/billing/_db.py](../src/clinic_management/infrastructure/persistence/billing/_db.py) | Accepts M1 psycopg sessions alongside focused DB-API test doubles. |
| [persistence/billing/_invoice_lines.py](../src/clinic_management/infrastructure/persistence/billing/_invoice_lines.py) | Uses the shared connection type for line inserts. |
| [persistence/billing/invoice.py](../src/clinic_management/infrastructure/persistence/billing/invoice.py) | Uses the shared connection type for invoice persistence. |
| [persistence/billing/numbering.py](../src/clinic_management/infrastructure/persistence/billing/numbering.py) | Supports mapping-style counter rows from psycopg `DictRow`. |
| [persistence/billing/payment.py](../src/clinic_management/infrastructure/persistence/billing/payment.py) | Uses the shared connection type for payment/reversal persistence. |
| [persistence/receipts.py](../src/clinic_management/infrastructure/persistence/receipts.py) | Imports the shared canonical digest instead of defining a duplicate. |
| [tests/integration/test_platform_postgres.py](../tests/integration/test_platform_postgres.py) | Imports the canonical digest from the shared contract module. |
| [tests/support/billing_workflow.py](../tests/support/billing_workflow.py) | Aligns fake receipt conflict code/message with M1. |
| [tests/unit/api/test_billing_api.py](../tests/unit/api/test_billing_api.py) | Adds shared M1 app/route-factory verification. |
| [tests/unit/desktop/test_billing_client_presenter.py](../tests/unit/desktop/test_billing_client_presenter.py) | Adds keyed payment, wire recovery, malformed-wire and no-repost coverage. |
| [tests/unit/desktop/test_billing_view.py](../tests/unit/desktop/test_billing_view.py) | Covers M5-owned loading, ready, issue, partial payment, reversal, error and recovery view states. |
| [tests/unit/infrastructure/test_billing_persistence_mapping.py](../tests/unit/infrastructure/test_billing_persistence_mapping.py) | Adds repository-binder verification. |
| [tests/unit/application/test_billing_workflow.py](../tests/unit/application/test_billing_workflow.py) | Covers platform digest, conflict normalization and transaction-factory bridges. |

### Created source and report files

| File | Purpose |
|---|---|
| [application/contracts/commands.py](../src/clinic_management/application/contracts/commands.py) | Canonical command digest shared by workflow, API/platform receipts and tests. |
| [application/billing/platform.py](../src/clinic_management/application/billing/platform.py) | Application-level digest, transaction-factory and conflict-code bridge helpers. |
| [persistence/billing/platform.py](../src/clinic_management/infrastructure/persistence/billing/platform.py) | M1 repository-bundle wrapper that replaces only M5 billing repositories. |
| [api/billing_routes.py](../src/clinic_management/api/billing_routes.py) | M1 aiohttp feature route factory for billing endpoints. |
| [desktop/views/billing.py](../src/clinic_management/desktop/views/billing.py) | M5-owned billing GUI state coordinator for invoice/payment/reversal/recovery actions. |
| [scripts/billing_gui_demo.py](../scripts/billing_gui_demo.py) | Runnable Tkinter graphical billing window with normal and simulated lost-response payment flows, paid/outstanding summary and readable receipt display. |
| [tests/integration/test_billing_workflow_postgres.py](../tests/integration/test_billing_workflow_postgres.py) | Prepared, explicitly gated workflow-level PostgreSQL integration scenarios. |
| [tests/unit/test_billing_gui_demo.py](../tests/unit/test_billing_gui_demo.py) | Verifies synthetic 1,000/400/600 and no-duplicate recovery demonstration behavior. |
| [docs/M5_PLATFORM_ADAPTATION_REPORT.md](M5_PLATFORM_ADAPTATION_REPORT.md) | Prior consolidated adaptation report; preserved. |
| [docs/M5_PLATFORM_ADAPTATION_FINAL_REPORT.md](M5_PLATFORM_ADAPTATION_FINAL_REPORT.md) | This final report. |
| [docs/M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md](M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md) | Preserved read-only technical review of M1 PR #54. |

The existing M5 domain models, workflow business rules, persistence mappings,
presenters, fixtures and D1–D4 tests were preserved rather than reimplemented.

M4 PR #55 was reviewed read-only at `7d18bb6b54956fc28b09fbb1d7912aefd0cebb65`.
That review is summarized in section 7 below; no M4 source or tests were copied into
this worktree.

## 5. Actual verification results

All checks used the existing Conda `cms` environment:

```text
Interpreter: C:\Users\PC\miniconda3\envs\cms\python.exe
Python: 3.14.10
Installed platform dependencies: aiohttp 3.14.5, psycopg 3.3.9
```

### Formatting, typing and source contracts

```text
python -m ruff check src tests scripts
All checks passed.

python -m mypy src tests scripts
Success: no issues found in 231 source files.

python -m scripts.check_source
Source contracts: 0 violation(s).
```

### Full pytest and coverage

```text
python -m pytest -q --cov=clinic_management --cov=tests.support --cov-report=json
891 passed, 3 skipped
Total coverage: 97.10%
Required threshold: 80%

python -m scripts.check_coverage
passed; every measured module satisfies the mandatory 80% branch/statement gate
```

The three skipped tests are intentionally gated:

```text
tests/integration/test_billing_workflow_postgres.py::test_actual_workflow_payment_race_and_recovery
tests/integration/test_billing_workflow_postgres.py::test_actual_workflow_reversal_rollback_and_cross_clinic_isolation
Requires an explicitly approved isolated billing workflow fixture

tests/integration/test_platform_postgres.py::test_remote_race_and_delivery
Requires an isolated remote race fixture
```

The prepared workflow tests are not reported as passed. They are syntax/type
validated and skipped because no approved target was configured.

The final local test run includes the existing billing workflow, persistence,
API, desktop, platform storage, retry, bootstrap and connected transport tests. It
does not constitute live PostgreSQL or hosted acceptance.

### Repository and security checks

| Check | Result |
|---|---|
| `scripts.check_repository` | Passed; 0 forbidden tracked artifacts |
| `scripts.check_workflows` | Passed; 0 contract violations |
| `scripts.check_secrets` | Passed; 0 candidates |
| `deptry .` | Passed; no dependency issues |
| `pip_audit --requirement requirements-dev.txt --disable-pip` | Passed; no known vulnerabilities |
| `scripts.demo_model` | Passed; 1,000 DZD total, 400 DZD paid, 600 DZD outstanding, denial and rollback |
| `git diff --check` | Passed |

## 6. Local verification versus unverified functionality

### Completed and locally verified

- Duplicate executable billing migration retirement.
- M1 schema/table ownership documentation.
- Billing SQL and row mapping against contract-compatible M1 session/row shapes.
- Shared transaction binder shape and repository slot replacement.
- Canonical digest bytes and local receipt conflict behavior.
- Workflow replay, stale-version, overpayment, reversal and lock-order tests.
- Shared aiohttp route registration through M1 `make_app()` with synthetic identity.
- Keyed desktop payment request and no-duplicate recovery behavior.
- Actual Tkinter graphical demo with separate normal-payment and simulated lost-response flows.
- Visible paid amount, outstanding amount, readable receipt and unresolved-outcome messaging.
- Exact Decimal Money, invoice summary and balance decoding.
- M5-owned billing view states for loading, ready, saving, error and recovery.
- Prepared workflow-level PostgreSQL integration tests with explicit skip gates.
- Full local regression and quality checks listed above.

### Blocked or unverified

- Real M5 workflow through a live M1 `PostgresTransactions` connection.
- PostgreSQL RLS, runtime grants and deferred receipt foreign-key behavior.
- Same-key concurrent M5 payment race using the actual workflow.
- Atomic receipt, payment, audit and outbox commit/rollback using the actual workflow.
- Final M2 verified identity, membership and authorization behavior.
- Final M4 finalized consultation billing projection and `billing_source`.
- Final `FeatureAdapters` composition in a deployable application module.
- Authorized billing event visibility for invoice/payment/reversal resources.
- End-to-end `INVOICE_DRAFTED` delivery and desktop refresh.
- Hosted HTTPS/WSS billing acceptance.
- Wiring the standalone M5 billing GUI into the final shared desktop application shell.
- Live interactive normal-payment and lost-response flows against real M1 HTTP/WebSocket transport.
- M5 independent tester verification and required human reviews.
- M5 GitHub CI on the final staged/committed head.

## 7. M4 PR #55 technical compatibility review

M4 PR #55 was reviewed read-only at commit `7d18bb6b54956fc28b09fbb1d7912aefd0cebb65`.
Its independent testing was completed separately at `2d66eed` and pushed to
`feature/s2-clinical`; no M4 files were copied into this worktree. M4's report is
`docs/M4_SPRINT2_INDEPENDENT_TEST_REPORT.md` on that branch.

M1 PR #54 was last observed approved, clean and open at commit `3ffba25`. Its merge
state must be rechecked before any integration claim. No M1 or M4 merge is claimed by
this report.

### Positive compatibility findings

- `PostgresClinicalRepository`, `PostgresServiceCatalogRepository` and
  `PostgresBillableVisitSource` use an M1-compatible `SqlSession.execute(...).fetchone()`
  boundary and do not own commit/rollback.
- M4's `BillableVisitSource.snapshot()` signature exactly matches the shared port:
  `(clinic_id, patient_id, consultation_id, service_id) -> ServiceSnapshot`.
- The billable source validates clinic binding, consultation patient ownership,
  finalized consultation status, active service status and exact Decimal price
  conversion at `clinical_catalog.py:161-202`.
- Clinical consultation writes support `FOR UPDATE OF c` and optimistic version
  updates at `clinical_repo.py:119-133` and `177-210`.
- M4's source fixture publishes a finalized consultation, active 1,000 DZD service,
  inactive service and draft consultation cases in
  `tests/independent/m4/clinical_fixtures.py`.
- M4 provides a Tkinter `ClinicalViewFrame` with a headless fake-Tk fallback, and
  wraps the shared VisitClient request contract in `ClinicalApiClient`.
- M4's clinical route factory returns shared-platform-compatible route definitions.

### Critical/high compatibility finding

**HIGH integration compatibility risk — M4's clinical test receipt fake still emits `IDEMPOTENCY_KEY_REUSED`.**

At `tests/support/clinical_transaction.py:91-105`, changed command reuse raises
`ConflictError(code="IDEMPOTENCY_KEY_REUSED", message_key="command.key.conflict")`.
M1's PostgreSQL receipt repository and the adapted M5 fake use
`COMMAND_CONFLICT`. This is an integration test-contract inconsistency and can mask divergent
client/API assertions when composed with M1/M5. M4 should import the shared canonical
digest and use the shared conflict code before integration; it is not a confirmed
standalone M4 production defect.

### Medium compatibility findings

**MEDIUM — M4 maintains a duplicate digest helper.**

`application/clinical/codec.py:28-52` implements the same array-based digest shape as
M1/M5 but under `clinical_command_digest`. Its bytes are structurally compatible,
but duplicate implementations can drift. M4 should delegate to
`application.contracts.commands.command_digest` after coordination, or explicitly
prove byte equality with a shared contract test.

**MEDIUM — M4's production binder is a tuple, not the complete M1 `Repositories` binder.**

`bind_clinical_adapters()` at `clinical_catalog.py:237-250` returns only clinical,
catalog and billing-source adapters. That is suitable as a component factory, but it
cannot be passed directly to M1 `FeatureAdapters.bind`. Integration requires one
composition binder that combines M1/M4/M5 repositories on the same connection and
preserves M5's invoice/payment/number repositories and M4's billing source.

**MEDIUM — M4 event visibility does not cover M5 billing events.**

M4's query visibility at `queries.py:154-173` recognizes consultation, prescription
and amendment operations/events only. It does not attempt to recognize
`INVOICE_DRAFTED`, invoice, payment or reversal visibility. M2/shared composition
must combine M4 visibility with M5 billing visibility rather than selecting only one
feature callback.

**MEDIUM — M4 event allowlist lacks `INVOICE_DRAFTED`.**

M4's remote `domain/shared/events.py:10-24` contains the existing event set but not
`INVOICE_DRAFTED`. The integrated M5 working tree already contains that event. The
shared event module must be reconciled once, not left branch-specific.

**MEDIUM — M4's billing-source snapshot does not lock the consultation/service rows.**

The source performs scoped reads at `clinical_catalog.py:171-190` without `FOR UPDATE`.
This is safe for immutable invoice price snapshots if service/catalog updates are
constrained by policy, but under concurrent service changes the final snapshot
semantics should be confirmed with M1/M4. At minimum, add a focused concurrency or
price-snapshot test proving the selected price is the one committed into the invoice
line.

### M4 independent testing gaps and plan

### M4 independent testing — completed separately by M5

M4 independent testing was completed separately on M4's branch and was not mixed into
this M5 worktree:

- Tested baseline: `7d18bb6`.
- Independent testing commit: `2d66eed`.
- Contribution pushed directly to `feature/s2-clinical`.
- 13 new independent test cases.
- 24 independent-directory tests passed.
- 833 full-suite tests passed.
- 98.06% coverage.
- All six GitHub CI checks passed.
- No confirmed standalone M4 implementation defects.
- Report: `docs/M4_SPRINT2_INDEPENDENT_TEST_REPORT.md` on M4's branch.

The testing covered assignment and clinic isolation, finalized consultation and
service-source behavior, stale-version and append-only clinical operations, ordered
prescriptions, denied clinical access, and Tkinter/headless desktop behavior.

The receipt conflict-code discrepancy and duplicate canonical digest implementation
remain **integration compatibility risks** for the composed M1/M4/M5 system. They are
not being reported here as confirmed standalone M4 implementation defects. M4 testing
does not constitute independent verification of M5.

## 8. Remaining M2/M4 dependencies and database/event requirements

### M2 / issue #41

M2 must supply the production identity resolver and clinic authorization behavior:

- verified Supabase principal;
- active clinic membership;
- permission/grant evaluation;
- assignment and field visibility facts;
- billing command-status authorization;
- billing event visibility callback.

M5 does not implement a competing identity or authorization component.

### M4 / issue #44

M4 must supply the finalized clinical billing projection:

- transaction-bound `billing_source`;
- finalized consultation/patient relationship validation;
- active service lookup;
- service description and exact catalogue price snapshot;
- shared repository construction on the M1 connection.

M5 does not implement a competing clinical adapter.

### Event visibility

`INVOICE_DRAFTED` is accepted by the current Python event allowlist and is stored in
the text-based outbox model. Before merge, the shared visibility callback and any
platform event tests must recognize this event and enforce clinic/resource
authorization. The desktop must receive only authorized hints and refetch current
permitted projections after reconnect or event delivery.

### Database integration

Before claiming final acceptance, an explicitly approved isolated synthetic target
must verify:

- ordered M1 migrations at revision `20261130211329`;
- M5 workflow-level draft, issue and pay operations;
- PostgreSQL `DictRow` mappings and exact numeric values;
- RLS tenant isolation and runtime privileges;
- deferred command-receipt foreign keys;
- invoice counter allocation under concurrency;
- invoice-then-payment lock ordering;
- same-key race with exactly one payment;
- rollback of payment, receipt, audit and outbox together;
- post-commit outbox publication and authorized desktop refresh.

No such target was used in this session.

## 9. Exact acceptance criteria remaining unverified

The following acceptance criteria remain explicitly unverified:

1. The actual `BillingWorkflow` runs successfully through M1's live
   `PostgresTransactions` and repository binder.
2. Two concurrent real PostgreSQL requests using the same payment key create one
   payment, one receipt and one invoice version advancement.
3. The connected scenario is proven through the actual M5 workflow: 1,000 DZD total,
   400 DZD payment and 600 DZD outstanding.
4. Repeating the same payment command after a lost response is proven against the
   real API and database, with no duplicate ledger effect.
5. Changed-payload reuse is proven through the real M1 receipt repository and billing
   route.
6. Stale invoice versions are proven after authorized replay lookup against live
   persistence.
7. Payment over-allocation and invalid reversals are proven through live PostgreSQL.
8. Receipt, business row, audit and outbox writes roll back atomically in live
   persistence.
9. Cross-clinic invoice/payment isolation is proven with live RLS and runtime roles.
10. M1/M2 identity, clinic membership and permission checks protect all billing routes.
11. Billing event visibility, including `INVOICE_DRAFTED`, is proven for authorized
    and unauthorized principals.
12. Two authorized desktop clients complete the real HTTP/WebSocket refresh journey.
13. Hosted HTTPS/WSS and deployment readiness are proven for the integrated M5 routes.
14. Final shared desktop shell/window composition wires the standalone M5 billing GUI into the application.
15. Required M5 independent tester verification, human reviews and final CI checks are complete.

## 10. Recommended logical commit boundaries

The user retains Git ownership. The following boundaries are recommendations only:

1. `chore(m5): retire duplicate billing migration`
   - delete `migrations/0002_billing.sql`;
   - update migration ownership documentation.
2. `refactor(m5): share canonical command digest contract`
   - add `application/contracts/commands.py`;
   - update workflow, receipt adapter and local fake conflict behavior.
3. `refactor(m5): bind billing repositories to shared transactions`
   - psycopg/DictRow compatibility;
   - counter mapping;
   - M1 binder wrapper and persistence tests.
4. `feat(m5): expose billing routes through shared platform middleware`
   - billing route factory;
   - principal/correlation propagation;
   - shared-app route test.
5. `feat(m5): add VisitClient billing facade and recovery decoding`
   - keyed payment request;
   - status lookup;
   - exact summary/balance decoding;
   - no-duplicate recovery tests.
6. `feat(m5): add billing view coordinator`
   - invoice loading and details;
   - issue, partial payment and reversal actions;
   - loading/error/recovery state transitions and tests.
7. `test(m5): verify billing workflow on isolated PostgreSQL`
   - live workflow race;
   - RLS/cross-clinic checks;
   - rollback, receipt, audit, outbox and 1,000/400/600 evidence.

## 11. Final draft pull request description

The repository template at `.github/pull_request_template.md` was inspected. The
following draft preserves its headings, checklist and ordering.

### Problem and resulting behavior

Links: [#45](https://github.com/mohamedeghboudj/clinic-management-system/issues/45), [#46](https://github.com/mohamedeghboudj/clinic-management-system/issues/46)

**BUILD / PORT / DESIGN:** BUILD and PORT integration; no competing platform.

M5 billing and payment recovery are adapted to the M1 Sprint 2 platform. The duplicate
local billing migration is retired in favor of M1's Supabase schema. Billing
repositories use the shared transaction connection, the workflow uses the canonical
command receipt digest, billing routes are exposed through the shared aiohttp boundary,
desktop payment recovery uses the shared keyed transport contract, and the M5-owned
billing view coordinator now covers invoice details, issuance, partial payment,
reversal, loading/error and unresolved-payment states.

The local synthetic scenario remains: invoice total 1,000 DZD, payment 400 DZD,
outstanding 600 DZD, with same-key recovery designed to avoid a duplicate payment.

### Contracts and consumers

- M1 migrations and transaction infrastructure are authoritative.
- `command_digest(operation, target, version, body)` is shared from
  `application.contracts.commands`.
- `bind_billing_repositories(base)` replaces only M5 billing slots in M1's
  `Repositories` bundle.
- Billing routes consume M1's verified principal and correlation ID.
- `BillingClient` delegates keyed writes, status lookup and refetches to the shared
  `VisitClient.request()` contract.
- Remaining consumers/dependencies: M2 identity/authorization, M4 clinical
  billing-source, final `FeatureAdapters` composition, desktop shell wiring and
  isolated PostgreSQL execution.

### Verification

- Author verification commands/results:
  - `python -m ruff check src tests scripts` — passed.
  - `python -m mypy src tests scripts` — passed; 231 source files.
  - `python -m scripts.check_source` — passed; 0 violations.
  - `python -m pytest -q --cov=clinic_management --cov=tests.support --cov-report=json` — passed; 891 passed, 3 skipped; 97.10% total coverage.
  - `python -m scripts.check_coverage` — passed; mandatory per-module coverage gate satisfied.
  - `python -m scripts.check_repository` — passed; 0 forbidden artifacts.
  - `python -m scripts.billing_gui_demo` — launch command for the standalone Tkinter GUI; Tkinter runtime availability verified locally.
  - `python -m pytest -q tests/unit/test_billing_gui_demo.py` — passed; synthetic normal/lost-response GUI transport scenarios.
  - `python -m scripts.check_workflows` — passed; 0 violations.
  - `python -m scripts.check_secrets` — passed; 0 candidates.
  - `python -m deptry .` — passed; no dependency issues.
  - `python -m pip_audit --requirement requirements-dev.txt --disable-pip` — passed; no known vulnerabilities.
  - `python -m scripts.demo_model` — passed; 1,000/400/600 scenario.
- Independent test author and evidence:
  - M5 independent tester verification: pending for M5; the separately performed M4 testing is not M5 independent verification.
- Boundary, error, permission and state-transition cases:
  - Local workflow, API, persistence, platform and desktop tests pass; final live
    identity/RLS/remote database evidence remains pending.
- Remote integration evidence when persistence is involved:
  - Not run. The isolated PostgreSQL race remains skipped and no database was contacted.

### Required acceptance

- [ ] Typed functions and Google docstrings; maintained Python files <=500 lines.
- [ ] M5 GitHub CI checks pass on the final staged head.
- [ ] M5 independent tester verification is complete; local author verification is not independent evidence.
- [ ] Both assigned non-author reviewers approve the final changes.
- [x] Docs, contracts and dependencies updated; no secrets or real patient data.
- [x] Any unavailable dependency or design-only behavior is stated explicitly.

### Risks / follow-up

- Do not merge until M2 identity, M4 billing-source composition and final event
  visibility are supplied.
- Confirm the draft command digest target convention with M1.
- Run the actual M5 workflow against an approved isolated PostgreSQL target before
  claiming race, RLS, deferred-FK, audit or outbox acceptance.
- Complete shared desktop-shell composition, hosted HTTPS/WSS verification and independent review.
- Treat this as a partial platform integration until those criteria are completed.

## 12. Recommended next action

The current implementation can be captured in a safe local checkpoint commit for
review and backup; the user controls that Git operation. That checkpoint is not final
Sprint 2 acceptance and must not be represented as merged or release-ready.

Before final PR acceptance or merge, coordinate the M1/M2/M4 composition, resolve the
shared digest/conflict and event-visibility contracts, run the prepared workflow tests
against an explicitly approved isolated PostgreSQL target, complete hosted
HTTPS/WSS and multi-desktop evidence, obtain M5 independent verification and required
human reviews, and recheck M1 PR #54's merge state.
