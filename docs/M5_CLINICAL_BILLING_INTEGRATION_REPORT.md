# M5 Clinical-to-Billing Integration Report

**Date:** 5 December 2026
**Repository:** `mohamedeghboudj/clinic-management-system`
**Branch:** `feature/s2-billing`
**Baseline:** `c28433f` (`merge(clinical): integrate M4 Sprint 2 clinical implementation`)

## Executive summary

This checkpoint composes the merged M4 clinical adapters with the existing M5 billing
workflow and M1 transaction boundary without introducing M2 or M3 infrastructure.
The implementation is locally verified with synthetic fixtures and contract-compatible
adapters. It has not connected to PostgreSQL, run migrations, or contacted a remote
service.

The safe local scope now includes:

- one M1-compatible repository binder that composes M4 clinical/catalog/billing-source
  adapters and M5 invoice/payment/number adapters on the same connection; the binder
  intentionally preserves all peer-owned repository slots for later M2/M3 composition;
- M4's billable source wired to the M5 draft workflow through the shared
  `BillableVisitSource` port;
- one canonical command-digest implementation used by clinical and billing workflows;
- the integrated M1 receipt contract, `COMMAND_CONFLICT`, on all four M5 commands, with translation of the historical M4 spelling at the receipt boundary;
- composed clinical/billing event visibility checks for invoice, payment and reversal
  resources;
- a lazy M1 `FeatureAdapters` composition helper exposing the M4 and M5 route groups;
- focused integration tests covering price snapshots, finalized-visit guards, clinic
  isolation, repository composition and billing visibility.

The result is **locally integrated and regression-tested**, but it is not final Sprint 2
acceptance. M2 identity integration, the production peer binder for repositories outside
M4/M5, live PostgreSQL/RLS verification, authenticated HTTPS/WSS delivery and final
desktop shell composition remain outside this checkpoint. The composition helpers are
production-shaped seams, but they are not a substitute for those remaining adapters.

## Sprint 2 traceability

The supplied D1-D5 checklist, connected-visit contract, database design, billing design
and previous platform handoffs provide the local acceptance criteria. The original
GitHub issue bodies for #45 and #46 could not be retrieved. The titles and detailed
acceptance wording of those issues have not been reconstructed.

| Requirement | Implementation | Local test evidence | Status and remaining dependency |
|---|---|---|---|
| D1 deterministic finalized source and exact DZD snapshots | `tests/support/billing_fixtures.py`, M4 billing source, immutable invoice lines | `test_billing_snapshot_fixtures.py`, `test_clinical_billing_integration.py`, clinical payment recovery integration | Implemented and locally verified. The 1,000/400/600 scenario uses exact money. |
| D2 clinic-scoped invoice/line, numbering, payment and reversal mappings | `infrastructure/persistence/billing/`, shared transaction binder | `test_billing_persistence_mapping.py`, `test_billing_persistence_edges.py`, infrastructure composition tests | Implemented but awaiting collective integration verification of PostgreSQL row/advisory locks, privileges, RLS and races. M1 owns connection lifecycle and migrations. |
| D3 draft, issue, pay, reverse, authorized replay, snapshots and atomic effects | `application/billing/workflow.py`, `platform.py`, `api/billing_routes.py` | `test_billing_workflow.py`, `test_billing_workflow_edges.py`, clinical/payment integration | Implemented and locally verified, including stale version, overpayment, excessive reversal, failed outbox rollback and changed-payload denial. Production concurrency belongs to D2. |
| D4 invoice, payment, receipt and unknown outcome | desktop billing client, presenter and view, `scripts/billing_gui_demo.py` | `test_billing_gui_demo.py`, `test_billing_recovery_states.py`, `test_actual_http_payment_response_loss_recovers_through_shared_status` | Implemented and locally verified with real Tk controls and local HTTP. Reconciliation fetches authorized summary and ledger-derived balance. Shared-shell/hosted verification is external. |
| D5 author verification, documentation and PR draft | CI scripts, independent M4 evidence, this report | Local results below, M4 tests at `2d66eed` | Implemented and locally verified for author handoff. Independent M5 testing, reviews and merge acceptance are blocked by external reviewers and collective evidence. |

Procurement expansion and a second identity, transaction, receipt or migration system
are outside the original Sprint 2 billing scope.

## Work completed and file inventory

### New files

| File | Purpose |
|---|---|
| [`integration.py`](../src/clinic_management/infrastructure/persistence/integration.py) | Composes M4 clinical/catalog/billing-source adapters with M5 billing adapters over the shared M1 `Session`. |
| [`connected_features.py`](../src/clinic_management/bootstrap/connected_features.py) | Provides lazy M4/M5 workflow, route and visibility composition for the M1 `FeatureAdapters` seam. |
| [`test_clinical_billing_integration.py`](../tests/unit/application/test_clinical_billing_integration.py) | Tests finalized-source billing behavior, immutable price snapshots, source rejection and billing visibility. |
| [`test_clinical_billing_integration.py`](../tests/unit/infrastructure/test_clinical_billing_integration.py) | Tests repository slot replacement, peer preservation and same-connection binding. |
| [`test_connected_features.py`](../tests/unit/bootstrap/test_connected_features.py) | Tests lazy composition and the combined clinical/billing route count. |
| [`clinical_payment_recovery_fixtures.py`](../tests/unit/application/clinical_payment_recovery_fixtures.py) | Supplies shared synthetic M4/M5 transaction and HTTP fixtures, including response-loss simulation. |
| [`test_clinical_payment_recovery_integration.py`](../tests/unit/application/test_clinical_payment_recovery_integration.py) | Exercises the actual ClinicalService/BillingWorkflowService path and shared desktop recovery transport. |
| [`test_command_digest_compatibility.py`](../tests/unit/application/test_command_digest_compatibility.py) | Pins canonical digest vectors and M4-wrapper equivalence. |
| [`test_billing_recovery_states.py`](../tests/unit/desktop/test_billing_recovery_states.py) | Verifies unresolved payment state, key retention and duplicate-write prevention. |
| [`M5_CLINICAL_BILLING_INTEGRATION_REPORT.md`](./M5_CLINICAL_BILLING_INTEGRATION_REPORT.md) | Records implementation scope, evidence and remaining blockers. |

### Modified files

| File | Change |
|---|---|
| [`codec.py`](../src/clinic_management/application/clinical/codec.py) | Delegates M4 clinical command hashing to the shared canonical digest helper. |
| [`queries.py`](../src/clinic_management/application/clinical/queries.py) | Adds clinic-scoped billing invoice, payment and reversal visibility checks and fails closed when billing adapters are absent. |
| [`commands.py`](../src/clinic_management/application/contracts/commands.py) | Accepts general mapping bodies while preserving the canonical digest bytes. |
| [`payment.py`](../src/clinic_management/infrastructure/persistence/billing/payment.py) | Adds an adapter-level clinic-scoped reversal lookup used by visibility checks. |
| [`fields.py`](../src/clinic_management/infrastructure/observability/fields.py) | Allows both the canonical platform code and historical producer code in sanitized observability fields. |
| [`test_m4_clinical_acceptance.py`](../tests/independent/m4/test_m4_clinical_acceptance.py) | Updates the M4 changed-payload replay assertion to the composed conflict contract. |
| [`clinical_transaction.py`](../tests/support/clinical_transaction.py) | Updates the M4 in-memory receipt fake to emit `COMMAND_CONFLICT`. |
| [`error-codes.md`](../docs/contracts/error-codes.md) | Identifies the integrated code and the historical M4 spelling. |
| [`billing-procurement.md`](../docs/design/billing-procurement.md) | Aligns the billing design's changed-payload conflict examples. |
| [`billing_gui_demo.py`](../scripts/billing_gui_demo.py) | Provides the standalone Tkinter invoice, payment, normal-response and lost-response recovery demonstration. |
| [`billing.py`](../src/clinic_management/desktop/views/billing.py) | Retains the original payment key, exposes unknown outcomes and blocks duplicate payment writes until recovery. |
| [`test_billing_view.py`](../tests/unit/desktop/test_billing_view.py) | Covers successful refresh, safe errors and recovery transitions. |
| [`test_billing_gui_demo.py`](../tests/unit/test_billing_gui_demo.py) | Covers normal and lost-response synthetic GUI paths and 1,000/400/600 DZD projections. |

Additional modified files in the final audit:

- `src/clinic_management/application/billing/platform.py` and `workflow.py` connect the legacy mapper to draft, issue, pay and reverse.
- `tests/unit/application/test_billing_workflow.py` exercises the normalized conflict through draft and verifies original-receipt replay.

The GUI corrections also extend the already listed demo, view, recovery-state and GUI tests.
A refresh or recovery failure now retains the pending key and prevents new financial
commands. The demo uses a distinct key per legitimate submission and resolves
status by that key. Its receipt history belongs solely to the synthetic demo transport.

No production M2 or M3 implementation, migration, dependency, deployment or Git
operation was added or performed. The existing M1/M4/M5 production files outside the
listed changes were preserved. The 16 modified tracked files and 10 new files were verified with
`git status --short`; no files were staged.

## Integration flow

The intended composed path is:

```text
M1 PostgresTransactions
  -> bind_clinical_billing_repositories(peer_bind)
     -> M4 clinical repository, service catalog and BillableVisitSource
     -> M5 invoice, payment and invoice-number repositories
  -> ClinicalService and BillingWorkflowService
  -> clinical_aiohttp_routes + billing_routes
  -> M1 platform authentication, gateway visibility and outbox transport
```

The repository composition is lazy with respect to database access: constructing the
feature bundle does not open a connection. A connection is acquired only when the M1
transaction factory enters a transaction. Every composed repository receives that same
connection, and transaction ownership remains with M1.

The route composition helper creates 9 clinical routes and 6 billing routes, for 15
feature route definitions in total. It does not install a competing HTTP middleware,
identity provider, desktop shell or database lifecycle.

## Implementation details

### Shared repository composition

[`integration.py`](../src/clinic_management/infrastructure/persistence/integration.py)
adds two explicit composition helpers:

- `bind_clinical_repositories(base)` calls the complete peer binder first, then replaces
  only `clinical`, `catalog` and `billing_source` with M4 adapters created from the
  supplied M1 `Session`.
- `bind_clinical_billing_repositories(base)` wraps that result with the existing M5
  billing binder, replacing only `invoices`, `payments` and `numbers`.

Every replaced adapter receives the exact connection acquired by
`PostgresTransactions`; none owns commit, rollback or connection closure. The peer
binder remains responsible for all other repository slots.

### Clinical-to-billing source integration

M4's `PostgresBillableVisitSource` remains the production projection boundary. It:

1. requires the requested clinic to match its bound clinic;
2. verifies the consultation exists and belongs to the requested patient;
3. requires `ConsultationStatus.FINAL`;
4. verifies the service exists and is active;
5. converts the persisted price to exact `Decimal` money; and
6. returns only `ServiceSnapshot(service_id, description, unit_price)`.

M5's `BillingWorkflowService.draft()` consumes that source inside the same transaction
and converts each snapshot into an immutable invoice line. Tests prove the synthetic
1,000 DZD price remains on the invoice after the catalogue object is changed to 1,250
DZD, and that draft or foreign-clinic sources fail before billing writes.

### Canonical digest and conflict code

[`commands.py`](../src/clinic_management/application/contracts/commands.py)
remains the single SHA-256 implementation for
`[operation, target, version, body]`, with sorted keys, UTF-8, `ensure_ascii=False`,
`allow_nan=False` and compact separators. M4's clinical helper now delegates to it,
while preserving the established clinical import surface.

M5 follows M1's accepted receipt implementation. The canonical integrated response is
`COMMAND_CONFLICT`. Identical authorized replay returns the stored receipt before the
stale-version check. The M1 repository rejects changed operation or digest under
the same namespace. All four M5 commands now route through the platform lookup helper.
It translates only historical `IDEMPOTENCY_KEY_REUSED` errors and preserves other
conflicts. Previously the normalization function had no production caller.
M4's original independent evidence at `2d66eed` used the historical code. Ask M1/M4
to review the catalog, billing design, observability allowlist, clinical receipt fake
and exact changed-payload assertion together. M4 approval is outstanding.

### API and event visibility

[`connected_features.py`](../src/clinic_management/bootstrap/connected_features.py)
provides a lazy `ConnectedFeatures` composition object and
`compose_connected_features(...)`. It creates M4 `ClinicalService` and M5
`BillingWorkflowService` over one `PostgresTransactions` factory and returns the
clinical route factory concatenated with the M5 billing routes.

M4 `ClinicalQueries.is_visible()` now recognizes:

- `BillingWorkflow.draft` and `INVOICE_DRAFTED`;
- `BillingWorkflow.issue` and `INVOICE_ISSUED`;
- `BillingWorkflow.pay` and `PAYMENT_RECORDED`; and
- `BillingWorkflow.reverse` and `PAYMENT_REVERSED`.

Invoice visibility resolves an invoice directly. Payment visibility resolves the parent
invoice through the payment lookup. Reversal visibility resolves the reversal and then
its payment parent. All checks use clinic-scoped repository lookups and the policy's
`BILLING_READ` grant. Missing or unauthorized resources return `False` through the
existing non-disclosing visibility boundary. If a clinical-only transaction does not
expose billing adapters, the visibility path now fails closed rather than raising
`NotImplementedError`. Billing visibility remains a composition seam in
`ClinicalQueries` for this checkpoint because M1 exposes one `Visible` callback; a
separate dispatcher is not justified until a complete feature composition exists.

The composition helper is intentionally not wired into the executable M2 identity
configuration in this checkpoint. It provides the reviewed seam without inventing an
identity resolver or unrelated repository implementations. It should be consumed by the
M2/M3 application composition only after a complete peer binder and production policy
resolver are available.

## Dedicated tests

Added focused tests:

- [`test_clinical_billing_integration.py`](../tests/unit/infrastructure/test_clinical_billing_integration.py)
  verifies M4-only and complete M4/M5 binder slot replacement, peer preservation and
  same-connection binding.
- [`test_clinical_billing_integration.py`](../tests/unit/application/test_clinical_billing_integration.py)
  verifies finalized-source invoice creation, immutable 1,000 DZD price snapshots,
  draft/foreign source rejection and billing receipt visibility/isolation behavior.
  The visibility test uses a synthetic transaction double with clinic-scoped invoice
  and payment lookup functions; it does not claim live PostgreSQL visibility.
- [`test_connected_features.py`](../tests/unit/bootstrap/test_connected_features.py)
  verifies lazy visibility denial before route binding and composition of all 15
  clinical/billing route definitions.
- [`test_clinical_payment_recovery_integration.py`](../tests/unit/application/test_clinical_payment_recovery_integration.py)
  runs the actual `ClinicalService` → finalized M4 source → `BillingWorkflowService`
  path and a real aiohttp/shared `VisitClient` response-loss recovery scenario. The
  test uses synthetic persistence, but production application services, HTTP routes,
  middleware and desktop transport are exercised.
- [`test_command_digest_compatibility.py`](../tests/unit/application/test_command_digest_compatibility.py)
  verifies published vectors for Unicode, nulls, ordered arrays, dictionary ordering,
  UUID strings, fixed Decimal monetary strings, operation, target and version changes.
- [`test_billing_recovery_states.py`](../tests/unit/desktop/test_billing_recovery_states.py)
  verifies ambiguous payment state, original-key retention and no second submission.
- [`test_billing_gui_demo.py`](../tests/unit/test_billing_gui_demo.py) verifies separate
  normal-response and lost-response paths, 1,000/400/600 DZD projections, same-key
  recovery and one-payment replay behavior. The graphical window remains a manual
  Tkinter demonstration; these tests do not claim manual GUI execution.

The independent assertion still requires a conflict with one exact code. Its local expected spelling follows M1. The original M4 test commit remains available for comparison.
The boundary evidence is split deliberately: M4 independent tests cover assigned doctor
authorization, finalized reload, stale versions, append-only amendments, ordered
prescriptions, denied clinical access, rollback and narrative safety; M5 tests cover
billing authorization, overpayment, invalid reversal, replay, stale billing versions
and rollback; the composed tests cover only the combined finalized-source and recovery
path.

### Exact added integration test cases

The latest full suite passed each of these added cases:

- `test_actual_clinical_to_billing_path_uses_finalized_source_and_replays_once` —
  actual M4 finalization, M4 billable source, M5 invoice/payment workflow, 400 DZD
  payment, 600 DZD balance and same-key replay with one payment.
- `test_actual_http_payment_response_loss_recovers_through_shared_status` — actual
  local HTTP routes and shared `VisitClient` transport, lost response, original-key
  recovery, refreshed projections and no duplicate payment.
- `test_finalized_clinical_snapshot_becomes_immutable_billing_line` — finalized
  consultation and immutable 1,000 DZD catalogue-price snapshot.
- `test_unfinalized_or_foreign_clinical_source_cannot_create_invoice` — rejected
  unfinalized and cross-clinic billing-source requests.
- `test_clinical_query_visibility_composes_billing_receipt_authorization` — invoice,
  payment and reversal visibility with clinic and permission isolation.
- `test_clinical_binder_replaces_only_m4_slots` and
  `test_clinical_billing_binder_composes_all_feature_slots_on_one_connection` —
  M4/M5 binder composition, peer-slot preservation and shared-connection behavior.
- `test_shared_and_clinical_digest_match_published_vectors` (three parametrized
  vectors) and `test_digest_is_independent_of_mapping_order_but_sensitive_to_identity_fields` —
  canonical Unicode, null, ordered-array, mapping-order, UUID, monetary-string and
  identity-field compatibility.
- `test_payment_transport_exhaustion_enters_recovery_without_reposting` and
  `test_demo_view_distinguishes_normal_and_lost_response_paths` — unknown-outcome
  state, original-key retention, normal/lost scenario separation and duplicate-write
  prevention.

The full suite includes the GUI, recovery, digest and composed HTTP tests listed above.

### Local graphical demonstration

Launch the standalone standard-library Tkinter demonstration from the repository root:

```powershell
conda activate cms
$env:PYTHONPATH = "C:\Ayyoub\clinic-management-system"
python -m scripts.billing_gui_demo
```

The window exposes invoice number/status, total, paid and outstanding amounts, a
400.00 DZD payment field, payment-method selection, a visible scenario selector,
`Record payment`, `Recover lost response` and a readable receipt. Select **Normal
response** to demonstrate the direct 1,000/400/600 DZD path. Select **Lost response
(recovery required)** to demonstrate the unknown-outcome message, retained command
key, disabled payment control, same-key recovery and refreshed 400/600 projection.
The automated tests verify these transitions; no manual GUI execution is claimed in
this checkpoint.

### Manual GUI acceptance

Launch a fresh demo for each scenario using the command above. The initial issued invoice is
`INV-2026-0000001`, total 1,000.00 DZD, paid 0.00 and outstanding 1,000.00.
**Record payment** is enabled and **Recover lost response** is disabled.

1. Choose **Normal response**, enter 400.00, choose CASH and record. Expect a readable
   receipt with key, payment ID, version and commit time. Paid becomes 400.00 and
   outstanding becomes 600.00. Recovery stays disabled.
2. In a new window leave **Lost response (recovery required)** selected. Record
   400.00. Expect "Payment may already have been recorded. Use Recover lost response."
   Payment is disabled and recovery enabled. Click recovery once. Expect the original
   receipt, paid 400.00 and outstanding 600.00. The pending key clears. Recovery
   is disabled and payment enabled. Enter 600.00 and record a legitimate second
   payment. Expect its own receipt and zero outstanding, then payment disabled.

The Windows tests invoked the actual Tk button bindings in withdrawn windows.
They checked both scenarios, balances, receipt display, key retention and the second
payment. This was automated control verification. Human visual inspection is pending.

### Collective PostgreSQL verification

The two M5 tests select an existing issued invoice and membership in the nominated clinic.
They can pick the same invoice on a later scenario or rerun. Fixed command keys
(including 9001 through 9004) can replay previous results. Before enabling either
gate, the collective team must own a disposable synthetic database and separately
identified fixtures per scenario. Verify membership, actor, clinic, currency, invoice
status, initial expected version 0, opening 1,000.00 balance and empty payment ledger.
Allocate unique command namespaces per run or reprovision independently. Verify
one payment, one corresponding receipt, one version advance and matching audit/outbox
facts after the race. Compare ledger counts, balance, version, receipt and side effects
before and after an invalid payment or reversal. Confirm cross-clinic denial using
real runtime grants/RLS. Assign fixture provisioning and cleanup to the session owner.
Do not enable the gates against arbitrary clinic records. No migration, new database
test framework or remote run forms part of this checkpoint.

## Verification evidence

All commands below used the existing `cms` Conda environment with Python 3.14.10.

| Command | Result |
|---|---|
| `python -m ruff check src tests scripts` | **Passed** — all checks passed |
| `python -m ruff format --check src tests scripts` | **Passed** — 271 files already formatted |
| `python -m mypy` | **Passed** — no issues found in 267 source files |
| `python -m pytest --cov --cov-report=json` | **Passed** — 950 collected, 947 passed, 0 failed, 3 skipped; 97.27% total coverage |
| `python -m scripts.check_coverage` | **Passed** — mandatory per-module coverage gate satisfied |
| `python -m scripts.check_source` | **Passed** — 0 violations |
| `python -m scripts.check_repository` | **Passed** — 0 forbidden tracked artifacts |
| `python -m scripts.check_workflows` | **Passed** — 0 violations |
| `python -m scripts.check_secrets` | **Passed** — 0 candidates |
| `python -m scripts.demo_model` | **Passed** — foundation and 1,000/400/600 DZD demonstration succeeded |
| `git diff --check` | **Passed** — exit 0 |

Additional CI checks passed locally: `python -m scripts.requirements_input`,
`python -m pylint src tests scripts` (10.00/10), `python -m deptry .` and
`python -m build --no-isolation` (wheel and source archive). The dependency
advisory audit requiring network access remains a CI check. Local author validation
includes synthetic application state, actual loopback HTTP and actual Tk control
invocation. No manual GUI walkthrough or hosted identity, transport or storage
evidence is included.

Three skipped tests remain intentionally gated:

- two M5 workflow PostgreSQL tests requiring `CLINIC_TEST_BILLING_WORKFLOW=1` and an
  approved isolated fixture;
- one platform PostgreSQL race test requiring an isolated remote race fixture.

No database connection, migration, deployment or remote integration was performed.

## Remaining dependencies and acceptance blockers

1. **M2 identity/authorization:** supply the production resolver, membership state,
   assignments and reviewed grants; do not use a synthetic resolver in deployment.
2. **Peer repository binder:** supply the complete non-M4/M5 M1/M2/M3 binder to
   `compose_connected_features()`; the local checkpoint intentionally does not invent
   missing people, facilities or scheduling adapters.
3. **PostgreSQL integration:** execute the gated actual-workflow tests only against an
   explicitly approved isolated synthetic database. Verify 1,000/400/600 behavior,
   same-key race, changed-payload rejection, rollback, RLS isolation and reversal.
4. **Event delivery:** verify outbox dispatch, billing event allowlist, authorized
   WebSocket hints and desktop refresh after commit/reconnect.
5. **Desktop composition:** wire the existing billing GUI/view into the final shared
   desktop shell; this checkpoint does not replace M1's shell or authentication. The
   standalone Tkinter demo now displays the invoice total, paid amount, outstanding
   balance, payment method/input, readable receipt and recovery controls. Its synthetic
   response-loss path produces an explicit unknown-outcome message, retains the command
   key, blocks a second payment submission and refreshes the projection after recovery.
   Manual GUI verification of every control transition remains unclaimed; automated
   state-transition coverage is present.
6. **Acceptance process:** obtain M5 independent testing, two human reviews, final CI,
   hosted HTTPS/WSS evidence and the required GitHub workflow checks on the final head.

## Scope and non-claims

- The actual M4 `ClinicalService` → M4 billable source → M5 billing workflow path is
  verified with deterministic synthetic persistence, and the composed HTTP/desktop
  response-loss recovery test uses the real application services, routes and shared
  transport. The prepared live PostgreSQL workflow tests remain skipped.
- The route composition helper creates route definitions and workflow instances, but
  the executable application still requires M2 identity and a complete peer binder.
- No M2 or M3 production code was implemented.
- No migration was modified or executed.
- No remote database or deployment was accessed.
- No Git mutation was performed: no stage, commit, push, merge, rebase, reset, stash,
  branch switch or PR operation.
- Local tests use deterministic synthetic persistence and identities; they do not prove
  PostgreSQL RLS, production privileges, hosted event delivery or final M2 identity
  integration. The response-loss test does exercise the shared local HTTP/desktop
  transport against real M4/M5 application services.

This report records a local functional integration checkpoint, not final Sprint 2
acceptance or merge approval.


## Integration ownership and publication

| Owner | Required component | How M5 consumes it and what remains |
|---|---|---|
| M2 | Production principal, active clinic membership, staff/patient identity, roles, permissions and assignment facts | The routes take the platform principal and the services apply policy. Supply real identity/membership repositories, then verify allowed and denied projections, receipts and hints. |
| M3 | Clinic facilities, rooms and appointments in the connected visit | The binder preserves these peer slots. Compose the production adapters and check real scheduling/check-in, clinic scoping and the appointment-to-consultation handoff. Direct standalone payment requires no substitute scheduling implementation. |
| M1 with M2/M3/M4/M5 | Complete repository binder, executable route registration, authenticated desktop shell, gateway and outbox dispatcher | The local factory provides 9 clinical and 6 billing routes. Plug the signed-in billing view into the shared shell. Verify hosted HTTPS requests, WSS hints, reconnect and authorized refresh with two clients. |
| Collective team and reviewers | Disposable PostgreSQL fixtures, independent M5 tests, two human reviews and final CI | Run the agreed collective session using the safeguards above. M5 independently tested M4 at `2d66eed`; the M4 report records 24 independent-directory cases. That evidence cannot serve as independent M5 acceptance. |

**Local ancestry.** Feature HEAD and backup point to `c28433f`. Merge `5aefff5`
incorporated M1 `3ffba25`, and HEAD includes M4 `2d66eed`. Both cached main refs
point to `f6b063b` and are ancestors of HEAD (15 feature-side commits, zero
cached main-side commits). M1 reports a later merge on the server. These local
references cannot establish the remote merge strategy or subsequent changes.

**Owner synchronization.** Review and personally preserve the complete dirty tree,
including untracked tests and this report, before integration. Fetch origin yourself,
inspect `git log --left-right --cherry-pick --oneline HEAD...origin/main` and compare
the merge base and file diffs. A squash merge may contain equivalent platform changes
with different commit IDs. Integrate in a reviewable checkout, manually reconcile
receipt codes, command digest, visibility and transaction composition, and rerun the
gates on the synchronized head. No fetch or Git mutation was performed here.

**Proposed commit** — `feat(billing): integrate clinical snapshots and recover keyed payments`

**Draft PR title** — Integrate M5 billing with finalized clinical visits and recover lost payment receipts

**Draft PR description**

- Addresses [#45](https://github.com/mohamedeghboudj/clinic-management-system/issues/45) and [#46](https://github.com/mohamedeghboudj/clinic-management-system/issues/46).
- Composes M1 transactions, M4 finalized service snapshots and M5 billing routes. Preserves exact DZD prices, clinic isolation, authorized replay and atomic financial effects.
- Exercises the real local HTTP/desktop recovery path and both Tk payment scenarios. See the verification table for counts and gated PostgreSQL cases.
- Requests peer review of the shared digest, visibility checks, conflict-code catalog and independent M4 expectation. Collective PostgreSQL, identity, hosted desktop verification, independent M5 testing and human reviews remain open.
