# M5 — Shared Sprint 2 Platform Adaptation Report (Earlier Checkpoint)

> **Historical checkpoint:** This report records the earlier adaptation checkpoint
> and its original verification results. It is superseded by
> [M5_PLATFORM_ADAPTATION_FINAL_REPORT.md](M5_PLATFORM_ADAPTATION_FINAL_REPORT.md),
> which contains the later corrective GUI, coverage and M4 dependency updates.
>
> **Historical evidence only:** the figures in this document (including 870 passed,
> 1 skipped, 226 Mypy source files and 96.46% coverage) are retained exactly as
> recorded at that checkpoint. They are not the current verification results.

**Date:** 3 December 2026
**Repository:** `mohamedeghboudj/clinic-management-system`
**Branch:** `feature/s2-billing`
**Integration baseline:** `5aefff5`
**M1 platform commit:** `3ffba25`
**Preserved M5 backup:** `69a4232`
**Issues:** [#45](https://github.com/mohamedeghboudj/clinic-management-system/issues/45), [#46](https://github.com/mohamedeghboudj/clinic-management-system/issues/46)

## Executive summary

The M5 billing implementation was resumed from the interrupted adaptation session and
completed through the independent local adaptation steps that can be verified without
M2/M4 production adapters or an approved isolated PostgreSQL target.

Completed locally:

- Retired the duplicate executable `migrations/0002_billing.sql`.
- Documented M1's Supabase migrations as the sole Sprint 2 schema authority.
- Adapted billing DB helpers and mappings for M1's psycopg `Session`/`DictRow`
  connection boundary without taking transaction ownership.
- Added a binder wrapper that replaces only M5 billing repositories in M1's
  `Repositories` bundle and preserves peer-owned repositories and the shared
  `billing_source`.
- Reused M1's canonical command digest shape and `COMMAND_CONFLICT` receipt behavior.
- Added an aiohttp feature-route factory that uses M1's verified principal and
  correlation context rather than introducing another authentication boundary.
- Refactored the desktop billing facade to send keyed commands and recovery reads
  through the shared `VisitClient.request()` contract, including exact wire decoding
  for receipts, summaries, balances and Money values.
- Added focused binder, shared-route and desktop keyed-recovery tests.

The implementation is **not yet verified as a complete connected production feature**.
The real M5 workflow has not been run against PostgreSQL, no migration was executed,
and the final `FeatureAdapters` composition still requires the unavailable M2 identity/
authorization and M4 clinical billing-source adapters. The current result is suitable
for review as an explicitly incomplete integration change, not as final Sprint 2
acceptance evidence.

## Recovery and repository state

The interrupted session was recovered without switching branches or rewriting history.
The final worktree remains intentionally uncommitted and unstaged:

```text
## feature/s2-billing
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
?? src/clinic_management/api/billing_routes.py
?? src/clinic_management/application/billing/platform.py
?? src/clinic_management/application/contracts/commands.py
?? src/clinic_management/infrastructure/persistence/billing/platform.py
```

No source files were staged, committed, pushed, merged, rebased, reset or stashed.
`git diff --check` completed without whitespace errors.

The historical reports preserved in the checkout are:

- [`M5_PLATFORM_COMPATIBILITY_REPORT.md`](M5_PLATFORM_COMPATIBILITY_REPORT.md)
- [`M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md`](M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md)

The earlier `M5_SPRINT2_REPORT.md` and `M5_PLATFORM_ADAPTATION_STEP_REPORT.md` are
not present in the current checkout; this report consolidates the adaptation evidence
available after recovery.

## Checkpoint status

### 1. Database schema and migration alignment — completed locally

M1's ordered Supabase migrations remain authoritative:

- `supabase/migrations/20261130211145_clinic_foundation.sql`
- `supabase/migrations/20261130211329_outbox_publication.sql`

M1's foundation migration owns `invoice`, `invoice_line`, `invoice_counter`, `payment`
and `payment_reversal`, plus the shared clinic, patient, consultation, service,
membership, command-receipt, audit and outbox tables. The former local billing SQL
would duplicate these definitions, so `migrations/0002_billing.sql` is removed from
the working tree and its ownership decision is recorded in `migrations/README.md`.

No migration was executed and no shared or remote database was contacted.

### 2. PostgreSQL repositories and transaction binding — completed as an adapter layer

The billing repositories continue to receive a caller-owned connection and never
commit or roll back independently. `_db.py` accepts M1's psycopg `Session` as well as
the focused DB-API test double. Mapping remains clinic-scoped and uses M1 table and
column names.

The invoice repository preserves:

- clinic predicates on reads and writes;
- ordered immutable invoice lines;
- `FOR UPDATE` invoice locking;
- optimistic `version` predicates;
- exact `Decimal` reconstruction;
- patient-scoped paging.

The payment repository preserves:

- clinic-scoped payment and reversal queries;
- invoice-first/payment-second reversal lock order;
- immutable payment and reversal inserts;
- no independent transaction lifecycle.

The invoice counter now accepts either positional rows or mapping rows containing
`last_value`, matching psycopg `DictRow` behavior.

`infrastructure/persistence/billing/platform.py` provides
`bind_billing_repositories(base)`. It calls the peer binder once on the supplied M1
connection and replaces only `invoices`, `payments` and `numbers`; M1/M2/M4-owned
repositories and `billing_source` remain in the peer bundle.

This binder is unit-tested with a contract-compatible `Repositories` bundle. It has
not yet been exercised with a live `PostgresTransaction` because the concrete M2/M4
binder is unavailable and remote PostgreSQL execution is not approved.

### 3. Workflow, digest, receipts, events and locking — completed for local contracts

`application/contracts/commands.py` is now the shared canonical digest implementation:

```text
command_digest(operation, target, version, body)
```

It serializes `[operation, target, version, body]` with sorted JSON keys,
`ensure_ascii=False`, `allow_nan=False` and compact separators before SHA-256. The M1
receipt module imports this shared helper, preserving its old import surface for
existing callers.

The billing workflow now supplies explicit target, version and normalized body
components for draft, issue, pay and reverse commands. Local receipt fakes now emit
M1's `COMMAND_CONFLICT` code and `command.key.conflict` message key.

Existing workflow behavior remains intact and is covered locally:

- replay lookup before stale-version rejection;
- same-key replay without duplicate ledger effects;
- changed-payload conflict;
- invoice lock before payment lock for reversals;
- partial payment and exact outstanding balance;
- over-allocation rejection;
- invalid reversal rejection;
- atomic audit/outbox staging and rollback;
- invoice price snapshot immutability.

`INVOICE_DRAFTED` is present in the current shared Python event allowlist. The M1 SQL
outbox column is text-based and accepts the event value, but the application-level
visibility callback still needs the final M2/M4 feature visibility mapping.

### 4. Shared aiohttp API integration — route adapter completed, final composition pending

`api/billing_routes.py` supplies billing route definitions for M1's `web.RouteDef`
composition. The handlers use the request path, M1's middleware-provided principal
and M1's correlation ID. `BillingApi` retains the framework-neutral serializer and
adds route handlers that delegate to it; it does not resolve identity or create a
second server boundary.

The shared route test constructs M1 `make_app()`, installs the billing routes, sends a
synthetic authenticated `POST /api/v1/invoices`, and verifies a committed billing
receipt response.

The final production composition is still pending because a complete
`FeatureAdapters` bundle requires:

- M2's verified identity and clinic authorization adapter;
- M4's clinical repositories and finalized `billing_source` implementation;
- a composition module that constructs the policy, clock, UUID generator, workflow,
  command-status reader and route factory together.

No competing authentication middleware or API server was introduced.

### 5. Desktop integration — billing facade completed locally, live desktop flow pending

`desktop/clients/billing.py` now acts as a billing-specific facade over the shared
transport request contract used by M1 `VisitClient`:

- payment writes use `POST /invoices/{invoice_id}/payments`;
- the original idempotency key and invoice version are passed unchanged;
- summary and balance reads use shared GET requests;
- ambiguous payment outcomes query `/commands/{key}` using the original key;
- 404 status responses are treated as unresolved and retried within the bounded
  recovery budget;
- a found receipt triggers authorized summary and balance refetch;
- wire receipts, Money, summaries and balances are decoded with exact Decimal values;
- no new payment command is generated during recovery.

Focused tests verify the 400 DZD payment request shape, original-key retention,
unknown recovery, successful recovery and 600 DZD outstanding balance projection.

The actual desktop GUI composition and a live HTTP/WebSocket billing journey remain
unverified because the repository contains M1 transport infrastructure but no final
M5 screen/composition module.

## Files changed in the resumed adaptation

### Removed

- `migrations/0002_billing.sql` — duplicate executable billing schema retired in
  favor of M1's Supabase migration head.

### Modified

- `migrations/README.md` — records M1 migration ownership and prohibits the retired
  duplicate SQL.
- `src/clinic_management/api/billing.py` — adds shared-boundary aiohttp route handler
  factories and correlation propagation.
- `src/clinic_management/application/billing/_helpers.py` — delegates digest creation
  to the shared canonical helper.
- `src/clinic_management/application/billing/workflow.py` — supplies target/version/body
  digest components while preserving workflow behavior.
- `src/clinic_management/desktop/clients/billing.py` — uses the shared request transport,
  wire decoders, keyed payment and asynchronous recovery/refetch.
- `src/clinic_management/infrastructure/persistence/billing/_db.py` — accepts M1
  psycopg sessions alongside test doubles.
- `src/clinic_management/infrastructure/persistence/billing/_invoice_lines.py` — uses
  the shared connection type.
- `src/clinic_management/infrastructure/persistence/billing/invoice.py` — uses the
  shared connection type.
- `src/clinic_management/infrastructure/persistence/billing/numbering.py` — supports
  positional and `DictRow` counter results.
- `src/clinic_management/infrastructure/persistence/billing/payment.py` — uses the
  shared connection type.
- `src/clinic_management/infrastructure/persistence/receipts.py` — imports the shared
  command digest instead of maintaining a duplicate implementation.
- `tests/integration/test_platform_postgres.py` — imports the shared digest location.
- `tests/support/billing_workflow.py` — aligns fake receipt conflicts with M1.
- `tests/unit/api/test_billing_api.py` — adds a real M1 shared-app route test.
- `tests/unit/desktop/test_billing_client_presenter.py` — adds shared keyed transport
  and wire recovery doubles.
- `tests/unit/infrastructure/test_billing_persistence_mapping.py` — adds binder
  verification.

### Created

- `src/clinic_management/application/contracts/commands.py` — shared canonical digest.
- `src/clinic_management/application/billing/platform.py` — digest, receipt-code and
  transaction-factory bridge helpers.
- `src/clinic_management/infrastructure/persistence/billing/platform.py` — M1 binder
  wrapper for billing repositories.
- `src/clinic_management/api/billing_routes.py` — M1 aiohttp billing route factory.
- `docs/M5_PLATFORM_ADAPTATION_REPORT.md` — this consolidated report.
- `docs/M1_PR54_TECHNICAL_DEPENDENCY_REVIEW.md` remains an earlier preserved, untracked
  technical review supplied by the preceding work.

The existing M5 domain models, workflow, persistence mappings, presenters, fixtures
and D1–D4 tests were preserved rather than reimplemented.

## Verification evidence

All commands below ran in the existing `cms` environment using:

```text
C:\Users\PC\miniconda3\envs\cms\python.exe
Python 3.14.10
```

Installed platform versions observed:

- `aiohttp==3.14.5`
- `psycopg==3.3.9`

### Focused checks

- Billing persistence, workflow, API, desktop and platform verification tests:
  **passed**.
- Combined focused adaptation run before final regression: **63 passed**.
- Final desktop facade tests: **5 passed**.
- Final shared API tests: **10 passed**.

### Full regression and quality

```text
python -m ruff check src tests scripts
All checks passed.

python -m mypy src tests scripts
Success: no issues found in 226 source files.

python -m scripts.check_source
Source contracts: 0 violation(s).

python -m pytest -q
870 passed, 1 skipped in 6.37s.
```

The one skipped test is:

```text
tests/integration/test_platform_postgres.py::test_remote_race_and_delivery
Requires an isolated remote race fixture
```

Coverage:

```text
python -m pytest -q --cov=clinic_management --cov=tests.support --cov-report=term-missing
870 passed, 1 skipped
Total coverage: 96.46%
Required threshold: 80%
```

Additional checks:

- `scripts.check_repository`: **0 forbidden tracked artifacts**.
- `scripts.check_workflows`: **0 contract violations**.
- `scripts.check_secrets`: **0 candidates**.
- `deptry .`: **no dependency issues**.
- `pip_audit --requirement requirements-dev.txt --disable-pip`: **no known
  vulnerabilities**.
- `scripts.demo_model`: **passed**; demonstrated the 1,000 DZD invoice, 400 DZD
  payment, 600 DZD outstanding balance, denial and rollback.
- `git diff --check`: **passed**.

## Database and platform compatibility assessment

**Compatible locally:**

- authoritative M1 schema ownership;
- clinic-scoped SQL table names and composite keys;
- psycopg session/cursor usage and mapping-row conversion;
- one-connection transaction ownership;
- optimistic invoice version checks;
- invoice-first/payment-second reversal locks;
- canonical command digest bytes;
- shared `COMMAND_CONFLICT` behavior;
- M1 principal/correlation route boundary;
- VisitClient-compatible keyed writes and command-status recovery.

**Not yet proven:**

- actual `PostgresTransactions` running the M5 workflow with a real psycopg connection;
- RLS and runtime privileges for every billing operation;
- deferred payment/reversal receipt foreign keys at real commit time;
- concurrent same-key M5 payment behavior;
- real audit/outbox atomicity through M5 workflow calls;
- final event visibility for `INVOICE_DRAFTED`;
- full M2/M4 `FeatureAdapters` composition;
- two authorized desktop clients using the actual billing routes and WebSocket;
- hosted HTTPS/WSS acceptance.

## Remaining blockers and coordination

1. **M2 identity/authorization (#41):** required to construct the production resolver,
   verified principal and billing visibility callback. No competing identity adapter
   was implemented.
2. **M4 consultation/billing projection (#44):** required to provide the real
   transaction-bound `billing_source` and finalized consultation/service checks. No
   competing clinical implementation was implemented.
3. **Isolated PostgreSQL target:** required for the M5 workflow-level race and
   transaction tests. The existing M1 integration test remains skipped until an
   explicitly approved synthetic target is configured.
4. **Event visibility coordination:** M1's shared visibility callback must recognize
   billing invoice/payment entities and the coordinated `INVOICE_DRAFTED` event.
5. **Draft digest target confirmation:** the local draft digest uses the patient UUID
   as its deterministic target because an invoice UUID does not exist before drafting.
   This is deterministic and locally tested, but the final cross-feature route-target
   convention must be confirmed with M1 before merge.

## Unverified acceptance criteria

The following are deliberately not claimed as complete:

- remote migration execution;
- real PostgreSQL billing workflow and two-connection race;
- hosted platform smoke and WSS verification for M5 routes;
- live Supabase Auth verification;
- final M2 clinic authorization behavior;
- final M4 finalized consultation billing projection;
- independent human reviews;
- CI on both Windows and Linux for this uncommitted worktree;
- final GUI screen integration.

## Recommended commit boundaries

1. `chore(m5): retire duplicate billing migration`
   - delete `migrations/0002_billing.sql`;
   - update migration ownership documentation.
2. `refactor(m5): share platform command digest contract`
   - add `application/contracts/commands.py`;
   - update workflow, receipts and fake conflict behavior;
   - retain replay/stale-version tests.
3. `refactor(m5): bind billing repositories to platform transactions`
   - psycopg/DictRow-compatible connection boundary;
   - invoice/payment/counter mapping;
   - binder wrapper and tests.
4. `feat(m5): expose billing feature routes through platform middleware`
   - aiohttp route factory;
   - shared principal/correlation handling;
   - shared app route test.
5. `feat(m5): add VisitClient billing facade and recovery decoding`
   - keyed payment command;
   - command-status recovery;
   - summary/balance wire projections and tests.
6. `test(m5): verify billing workflow on isolated PostgreSQL`
   - actual BillingWorkflow;
   - same-key race;
   - rollback, audit, outbox, cross-clinic and 1,000/400/600 evidence.

Do not create these commits from this session; Git operations remain user-controlled.

## Draft pull request description

The repository pull request template was inspected at `.github/pull_request_template.md`.
The following draft preserves its headings, checklist and ordering.

### Problem and resulting behavior

Links: #45, #46

**BUILD / PORT / DESIGN:** BUILD and PORT integration; no new competing platform.

M5 billing/payment recovery is adapted to the M1 Sprint 2 platform. The duplicate
local billing migration is retired in favor of M1's Supabase schema. Billing
repositories use the shared transaction connection, the workflow uses the canonical
command receipt digest, billing routes are exposed through the shared aiohttp
boundary, and desktop payment recovery uses the shared keyed transport contract.

The local synthetic scenario remains: invoice total 1,000 DZD, payment 400 DZD,
outstanding 600 DZD, and same-key recovery without a duplicate payment.

### Contracts and consumers

- M1 schema and transaction infrastructure are authoritative.
- `command_digest(operation, target, version, body)` is shared from
  `application.contracts.commands`.
- Billing repositories are wrapped into M1's `Repositories` bundle through
  `bind_billing_repositories`.
- Billing route handlers consume M1's verified principal and correlation context.
- `BillingClient` sends keyed writes and recovery reads through the shared
  `VisitClient.request()` contract.
- Remaining consumers: M2 identity/authorization, M4 clinical billing source,
  final `FeatureAdapters` composition and isolated PostgreSQL verification.

### Verification

- Author verification commands/results:
  - `python -m ruff check src tests scripts` — passed.
  - `python -m mypy src tests scripts` — passed; 226 source files.
  - `python -m scripts.check_source` — passed; 0 violations.
  - `python -m pytest -q` — passed; 870 passed, 1 skipped.
  - `python -m pytest -q --cov=clinic_management --cov=tests.support` — passed;
    96.46% total coverage.
  - `python -m scripts.check_repository` — passed; 0 forbidden artifacts.
  - `python -m scripts.check_workflows` — passed; 0 violations.
  - `python -m scripts.check_secrets` — passed; 0 candidates.
  - `python -m deptry .` — passed; no dependency issues.
  - `python -m pip_audit --requirement requirements-dev.txt --disable-pip` — passed;
    no known vulnerabilities.
  - `python -m scripts.demo_model` — passed; 1,000/400/600 scenario.
- Independent test author and evidence:
  - Pending for M5; this historical checkpoint contains author verification only.
- Boundary, error, permission and state-transition cases:
  - Covered by existing billing workflow, API, persistence, platform and desktop
    unit/verification tests; final live identity and RLS evidence remains pending.
- Remote integration evidence when persistence is involved:
  - Not run. The isolated PostgreSQL race test remains skipped and no database was
    contacted.

### Required acceptance

- [ ] Typed functions and Google docstrings; maintained Python files <=500 lines.
- [x] CI checks, secret scan, dependency checks and coverage pass locally.
- [ ] M5 independent tester verification is complete; author verification is not independent evidence.
- [ ] Both assigned non-author reviewers approve the final changes.
- [x] Docs, contracts and dependencies updated; no secrets or real patient data.
- [x] Any unavailable dependency or design-only behavior is stated explicitly.

### Risks / follow-up

- Do not merge until M2 identity, M4 billing-source composition and final event
  visibility are supplied.
- Confirm the draft command digest target convention with M1.
- Run the actual M5 workflow against an approved isolated PostgreSQL target before
  claiming race, RLS, deferred-FK, audit or outbox acceptance.
- Treat this as a partial integration draft, not final acceptance evidence.

## Recommended next action

Review the uncommitted diff and the two historical technical reports. Then coordinate
with M1/M2/M4 to confirm the draft digest target and provide the final binder,
identity/visibility callback and billing-source implementation. After explicit approval
of an isolated synthetic PostgreSQL target, add the workflow-level race test and record
its results. Only then should the user stage and commit the changes in the boundaries
listed above.
