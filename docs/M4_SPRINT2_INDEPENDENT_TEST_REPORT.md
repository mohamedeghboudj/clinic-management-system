# M4 Sprint 2 Independent Test Report

## A. Executive summary

M5 independently tested M4's clinical care, prescriptions, billing-source projection,
authorization, replay and event-boundary behavior at commit
`7d18bb6b54956fc28b09fbb1d7912aefd0cebb65` on branch
`test/s2-m4-independent`.

The independent suite adds 13 collected test cases (10 test functions, including
four parametrized fixture cases). All 24 tests under `tests/independent/m4` pass,
including the existing 11 scheduling contract tests. The full repository suite
passes with 833 tests, and total branch coverage is 98.06%.

The in-memory and scripted-SQL evidence independently verifies the assigned
standalone M4 behaviors listed in Sections A-E of the assignment. No confirmed
standalone M4 implementation defect was reproduced. Two compatibility items
remain for integration coordination:

1. The M4 receipt fake returns `IDEMPOTENCY_KEY_REUSED` for changed-payload key
   reuse. That matches the checked-in error-code contract and design documents,
   but the reported M1/M5 `COMMAND_CONFLICT` behavior could not be compared
   against an M1 implementation in this worktree.
2. M4's digest is internally canonical, but cross-component digest compatibility
   with M1/M5 remains unverified because the other implementation is not present
   here.

The results are ready for submission as an independent M4 test contribution. A
later composed integration phase is still required before treating PostgreSQL,
identity-provider, RLS, M5 invoice and live event behavior as accepted.

## B. Tested environment

| Item | Evidence |
| --- | --- |
| Repository | `mohamedeghboudj/clinic-management-system` |
| Workspace | `C:\Ayyoub\clinic-management-system-m4-testing` |
| Branch | `test/s2-m4-independent` |
| Tested commit | `7d18bb6b54956fc28b09fbb1d7912aefd0cebb65` (`test(clinical): add headless fake-Tk fallback for displayless CI`) |
| Operating system | Windows |
| Python environment | Existing Conda environment `cms` |
| Python | 3.14.10 |
| Imported package | `C:\Ayyoub\clinic-management-system-m4-testing\src\clinic_management\__init__.py` |
| pytest | 9.2.0 |
| Ruff | 0.17.5 |
| mypy | 2.4.1 |
| coverage | 7.17.0 |
| pytest-cov | 7.1.0 |
| PyYAML | 6.0.3 |
| detect-secrets | 1.5.0 |

Every Python verification command used the existing environment executable:

```powershell
$env:PYTHONPATH = "$PWD\src"
C:\Users\PC\miniconda3\envs\cms\python.exe
```

The verified import checks were:

```text
package=C:\Ayyoub\clinic-management-system-m4-testing\src\clinic_management\__init__.py
Clinical import successful
Billing source import successful
```

The original M5 workspace was not accessed. No remote database or migration was
used.

## C. Baseline verification

### Baseline investigation

Before adding the new acceptance tests, the branch was clean and pointed at the
M4 commit above. The existing independent M4 directory contained the published
fixture and 11 scheduling contract tests. Existing author coverage reviewed
included:

- `tests/unit/application/test_clinical_workflow.py`
- `tests/unit/api/test_clinical_http_api.py`
- `tests/unit/infrastructure/test_clinical_postgres_repos.py`
- `tests/unit/infrastructure/test_clinical_postgres_edges.py`
- `tests/unit/infrastructure/test_clinical_fakes_edges.py`
- `tests/independent/m4/clinical_fixtures.py`
- The shared clinical ports, transaction bundle, connected-visit contract,
  permission rules and database design.

The meaningful gaps selected for independent testing were separate-scope
reloads, known-ID authorization checks, denied-operation state preservation,
multiple append-only amendments, replay after version advancement, event
visibility, commit-failure rollback, exact billing projection fields and
catalogue-price snapshot behavior.

### Import/environment correction

A first command using the PATH-selected Python failed because that interpreter did
not contain pytest, Ruff or mypy, and the workflow/secrets checks could not import
PyYAML or detect-secrets. No test result was taken from that interpreter. The
existing `cms` Conda environment was then configured, without installation or
mutation, and `PYTHONPATH` was set to the M4 worktree `src` directory. The
corrected interpreter imported the local M4 package shown in Section B and all
baseline verification completed successfully.

The previously reported editable-install path problem was therefore avoided by
explicitly binding every command to the existing `cms` executable and local
`PYTHONPATH`; the M5 workspace was not inspected.

### Corrected baseline results

| Command | Result |
| --- | --- |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m pytest -v tests/independent/m4` | **PASS** — 11 passed in 0.15s |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m pytest -q` | **PASS** — 820 passed in 3.82s |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m ruff check src tests scripts` | **PASS** — all checks passed |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m ruff format --check src tests scripts` | **PASS** — 210 files already formatted |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m mypy` | **PASS** — no issues in 206 source files |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m pytest --cov --cov-report=json` | **PASS** — 820 passed; 98.02% total coverage |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_coverage` | **PASS** — exit 0 |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_source` | **PASS** — `Source contracts: 0 violation(s)` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_repository` | **PASS** — `Forbidden tracked artifacts: 0` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_workflows` | **PASS** — `Workflow contracts: 0 violation(s)` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_secrets` | **PASS** — `Secret scan: 0 candidate(s)` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.demo_model` | **PASS** — foundation, visit, billing, denial and rollback demonstration passed |
| `git diff --check` | **PASS** — exit 0 |

## D. Independent testing scope

The tests were designed against the checked-in contracts rather than copied from
M4's application tests. The scope was:

- Assigned-doctor authorization and same-clinic assignment denial.
- Denial for a user without clinical grants and for a principal from another
  clinic, including valid known resource identifiers.
- Narrative protection in consultation and history projections.
- Denied-operation state, receipt, audit and event preservation.
- Finalization reload, optimistic-version rejection and invalid transitions.
- Append-only amendment preservation and ordering.
- Prescription ordering, reload, authorization and appointment-state rejection.
- `BillableVisitSource.snapshot(clinic_id, patient_id, consultation_id, service_id)`
  return shape, exact Decimal price, tenant/patient/finality/activity guards and
  narrative-free projection.
- Authorized replay, changed-payload key reuse, replay after version advancement,
  visibility checks and metadata-only events.
- Rollback after stale validation failure and after a synthetic commit failure.
- Internal digest canonicalization and differentiation of target/version inputs.

Evidence is deliberately divided below into:

- **Independent in-memory evidence:** deterministic `MemoryStore` and transaction
  behavior, not PostgreSQL isolation.
- **Independent scripted-SQL evidence:** `PostgresBillableVisitSource` mapping
  with a protocol-compatible SQL fake, not a live database.
- **Unverified integration:** behavior requiring M1/M2/M5 composition, PostgreSQL,
  RLS, hosted identity, HTTP/WebSocket transport or multiple clients.

## E. New test files and cases

### `tests/independent/m4/test_m4_clinical_acceptance.py`

This 425-line independent module contains seven test functions:

- `test_assigned_doctor_only_can_read_and_mutate_clinical_narrative`
  verifies an assigned doctor can operate, while an unassigned doctor, secretary
  and cross-clinic principal cannot read, finalize, amend or prescribe. It uses a
  finalized entry with a known ID to test non-disclosing authorization and asserts
  that denied operations leave the complete synthetic store unchanged.
- `test_finalized_consultation_reloads_and_rejects_stale_or_invalid_writes`
  verifies the final note and version reload from a new transaction scope, stale
  save rejection, finalization transition rejection and preservation of the latest
  note.
- `test_amendments_are_append_only_and_ordered_without_rewriting_original`
  appends two amendments and verifies original content, correction IDs and
  chronological replacement-content order remain intact.
- `test_prescription_reloads_in_order_and_rejects_unauthorized_or_ineligible_states`
  verifies two prescription items reload in their original order, unauthorized
  actors are denied without changing the complete store snapshot, a scheduled
  appointment is rejected without changing the complete store snapshot, and no
  partial prescription is written.
- `test_receipt_replay_conflict_visibility_and_metadata_only_events`
  verifies identical replay before and after a version advance, changed-payload
  rejection, authorized/unauthorized/cross-clinic visibility, consultation and
  prescription event visibility, exactly two successful events and absence of
  clinical narrative from event representations.
- `test_finalize_rollback_leaves_no_receipt_audit_or_event`
  verifies stale finalization leaves state unchanged and a transaction whose
  `commit` raises rolls back staged consultation, receipt, audit and event state.
- `test_clinical_digest_is_canonical_and_receipt_operation_is_stable`
  verifies key-order-independent canonical JSON hashing and digest changes for
  target/version changes.

### `tests/independent/m4/test_m4_billing_projection.py`

This 201-line independent module contains three test functions, with one
parametrized over four deterministic fixture states:

- `test_published_billing_projection_is_exact_and_narrative_free`
  verifies the published finalized consultation and active synthetic service
  produce exactly `1000.00 DZD`, reject wrong patient/clinic, draft consultation
  and inactive service, expose only `service_id`, `description` and `unit_price`,
  and retain the already-returned price after a catalogue update.
- `test_postgres_billing_source_uses_clinic_scoped_decimal_projection`
  verifies the PostgreSQL adapter's source contract against a deterministic
  protocol-compatible SQL fake, captures both executed SQL statements and bound
  parameters, checks clinic/consultation/service scoping and patient mismatch
  behavior, verifies expected response consumption, and preserves
  `Decimal("1000.00")` as DZD. This is scripted-SQL verification, not live
  PostgreSQL isolation or RLS verification.
- `test_published_fixture_states_are_deterministic`
  verifies the published finalized/draft consultation and active/inactive service
  fixture states.

Existing `tests/independent/m4/test_m4_scheduling_contract.py` was not modified.
No author test, production implementation, shared contract, dependency or
existing fixture was modified.

## F. Acceptance criteria traceability

| Requirement | Independent test | Expected result | Observed result | Status / evidence |
| --- | --- | --- | --- | --- |
| Assigned doctor can perform permitted clinical operations | `test_assigned_doctor_only_can_read_and_mutate_clinical_narrative`; lifecycle and prescription tests | Authorized assigned doctor succeeds | Start, finalize, read, amend and prescribe succeeded | **Verified in-memory** |
| Unassigned doctor denied | `test_assigned_doctor_only_can_read_and_mutate_clinical_narrative` | No protected read/write | Permission denial observed | **Verified in-memory** |
| User without clinical permission denied | Same test | No clinical read/write | Secretary denied | **Verified in-memory** |
| Cross-clinic known IDs denied | Same test; billing projection test | No resource or narrative disclosure | Permission/not-found denial observed | **Verified in-memory / source fake** |
| Denials do not mutate state or side effects | Authorization and prescription tests | No business, receipt, audit or event changes | Complete store snapshots unchanged for denied clinical operations and rejected prescriptions | **Verified in-memory** |
| Finalized note persists and reloads | `test_finalized_consultation_reloads_and_rejects_stale_or_invalid_writes` | Final note reloads with FINAL state/version | Note reloaded; version 2 | **Verified in-memory; not live PostgreSQL** |
| Stale expected version rejected | Lifecycle test | `ConcurrencyError` / `STALE_VERSION` | Rejected; latest note preserved | **Verified** |
| Invalid clinical transition rejected | Lifecycle and authorization tests | `InvalidTransitionError` | Re-finalization/finalized edit rejected | **Verified** |
| Amendments append without rewriting original | Amendment test | Original plus ordered corrections | Two ordered amendments; original preserved | **Verified in-memory** |
| Prescription item ordering preserved | Prescription test | Reload order equals request order | `First`, `Second` order preserved | **Verified in-memory** |
| Prescription reload and authorization | Prescription test | Issued prescription reloads; unauthorized calls denied | Issued reload and denials passed | **Verified in-memory** |
| Invalid prescription appointment state rejected | Prescription test | No issue from ineligible appointment | `InvalidTransitionError`; no prescription | **Verified in-memory** |
| Finalized consultation produces billable source | `test_published_billing_projection_is_exact_and_narrative_free` | `ServiceSnapshot` returned | Snapshot returned | **Verified with published fake** |
| PostgreSQL source uses clinic/ID bindings | `test_postgres_billing_source_uses_clinic_scoped_decimal_projection` | Queries bind clinic and requested consultation/service IDs; mismatched patient/clinic are rejected | Captured SQL contained clinic predicates; bindings matched; patient mismatch raised `NotFoundError`; foreign clinic rejected before SQL | **Verified with scripted SQL only; not live PostgreSQL/RLS** |
| Wrong patient/clinic rejected | Billing projection test and scripted SQL test | Not found/non-disclosing failure | `NotFoundError` observed | **Verified with published fake and scripted SQL** |
| Draft and inactive service rejected | Billing projection test | Draft invalid transition; inactive not found | Both observed | **Verified with published fake** |
| Exact Decimal price preserved | Billing projection and scripted SQL tests | `Decimal("1000.00")`, DZD | Exact amount/currency observed | **Verified; no invoice persistence claim** |
| Published 1,000 DZD fixture satisfies shared contract | Billing projection test | Correct signature and safe snapshot | Passed invocation and field assertions | **Verified standalone** |
| Clinical narrative/prescription not in billing projection | Billing projection test | Only three safe fields | Dataclass field set exactly matched | **Verified standalone** |
| Authorized same-key replay | Receipt test | Original receipt returned once | Equality with original receipt | **Verified in-memory** |
| Changed payload key reuse | Receipt test | Conflict and no mutation | `IDEMPOTENCY_KEY_REUSED` observed | **Verified M4 fake; cross-component code pending** |
| Replay after version advancement | Receipt test | Original receipt still returned | Replay passed after save to version 1 | **Verified in-memory** |
| Unauthorized receipt/event visibility | Receipt test | False/no protected detail | Unassigned and foreign principals suppressed | **Verified through `is_visible`; no command-status endpoint in M4 standalone** |
| Clinical events metadata-only | Receipt test | Authorized event hint, no narrative | Two events; no note/medication text | **Verified in-memory** |
| Atomic rollback | Rollback test | No partial state/receipt/audit/event | Stale and synthetic commit failure rolled back | **Verified fake transaction; not PostgreSQL** |

## G. Defects and compatibility findings

### F-01 — Receipt conflict-code compatibility risk

- **Severity:** Medium integration risk; not a confirmed standalone M4 defect.
- **Expected contract:** The checked-in error catalogue defines
  `IDEMPOTENCY_KEY_REUSED` as the conflict for reusing a command key with a
  different payload (`docs/contracts/error-codes.md:18`). The connected-visit
  contract says mismatched input raises `ConflictError`
  (`docs/contracts/connected-visit.md:53`). The database and billing designs also
  use `IDEMPOTENCY_KEY_REUSED`.
- **M4 observed behavior:** `tests/support/clinical_transaction.py:102` raises
  `ConflictError(code="IDEMPOTENCY_KEY_REUSED")`; the independent replay test
  reproduced and asserted that code.
- **Reported concern:** M1's PostgreSQL receipt implementation and adapted M5
  code were reported to use `COMMAND_CONFLICT`.
- **Independent comparison:** M1's implementation is not present in this
  worktree, and the M5 workspace was not accessed. Direct comparison was not
  executed.
- **Reproduction:** Run
  `C:\Users\PC\miniconda3\envs\cms\python.exe -m pytest -v tests/independent/m4`
  and inspect `test_receipt_replay_conflict_visibility_and_metadata_only_events`.
  The changed note with the original key raises `ConflictError` and the observed
  code is `IDEMPOTENCY_KEY_REUSED`.
- **Impact:** A composed client or error mapper branching on
  `COMMAND_CONFLICT` could behave differently from the standalone M4 fake and
  checked-in contract.
- **Recommended next action:** M1, M4 and M5 owners should agree one published
  code, update the shared error catalogue/contract if needed, and add a composed
  receipt test. Do not silently change M4 production code as part of this report.

### F-02 — Canonical command-digest compatibility risk

- **Severity:** Low-to-medium integration risk; no standalone failure.
- **M4 implementation:** `src/clinic_management/application/clinical/codec.py:28`
  hashes the JSON array `[operation, target, version, dict(body)]` using
  `sort_keys=True`, `ensure_ascii=False`, `allow_nan=False` and compact
  separators. Clinical commands call this helper from
  `src/clinic_management/application/clinical/service.py:120`, `:218` and `:263`,
  and from `src/clinic_management/application/clinical/amendments.py:98` and
  `:178`.
- **Independent observation:** The independent digest test confirms stable
  output when object key order changes and different output when target or version
  changes. Prescription items are normalized in source order before digesting.
- **Potential mismatch:** The helper does not add clinic or actor to the JSON
  preimage and uses the qualified Python operation name rather than an HTTP route.
  The receipt key itself is scoped by clinic and actor in the M4 fake, and the
  database design separately requires clinic/actor scoping, so this is not
  demonstrated as a local security defect. It is a compatibility question if a
  PostgreSQL or M5 implementation hashes additional fields or serializes values
  differently.
- **Recommended next action:** Compare the exact canonical preimage and encoding
  against M1/M5 before composed replay testing. Add a shared digest vector test
  covering Unicode, nulls, arrays, Decimal strings and UUID strings.

### Confirmed standalone defects

None reproduced by the final independent M4 suite. The scripted SQL test is a
mocked adapter test and is not evidence that a live PostgreSQL defect is absent.

## H. Final verification results

### Independent and full-suite counts

- New independent test functions: **10**.
- New collected independent test cases: **13** (seven clinical cases plus six
  billing cases after parametrization).
- Existing independent M4 cases retained: **11** scheduling cases.
- Final `tests/independent/m4`: **24 passed, 0 failed, 0 skipped**.
- Final complete suite: **833 passed, 0 failed, 0 skipped**.
- Final total branch coverage: **98.06%**.
- Coverage threshold: **80.00%**, passed.
- Mandatory per-module coverage gate: **passed** (`scripts.check_coverage`, exit 0).

### Final commands and actual results

All commands below were run after the independent tests were complete, with the
existing `cms` Python executable and `PYTHONPATH` correction described in Section B.
Every command exited 0.

| Command | Result |
| --- | --- |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m pytest -v tests/independent/m4` | **PASS** — 24 passed in 0.56s |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m ruff check src tests scripts` | **PASS** — all checks passed |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m ruff format --check src tests scripts` | **PASS** — 212 files already formatted |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m mypy` | **PASS** — no issues in 208 source files |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m pytest --cov --cov-report=json` | **PASS** — 833 passed; 98.06% coverage |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_coverage` | **PASS** — exit 0 |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_source` | **PASS** — `Source contracts: 0 violation(s)` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_repository` | **PASS** — `Forbidden tracked artifacts: 0` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_workflows` | **PASS** — `Workflow contracts: 0 violation(s)` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.check_secrets` | **PASS** — `Secret scan: 0 candidate(s)` |
| `C:\Users\PC\miniconda3\envs\cms\python.exe -m scripts.demo_model` | **PASS** — visit and 1,000/400/600 DZD billing demonstration passed |
| `git diff --check` | **PASS** — exit 0 |

`git status --short` at completion contained only the two new independent test
files and this report. No existing source, author test, fixture, dependency or
workflow was modified.

## I. Unverified and blocked integration requirements

The following were not claimed as passed:

- Live PostgreSQL persistence and row-lock behavior.
- Actual PostgreSQL transaction atomicity and rollback under connection failure.
- PostgreSQL RLS, runtime privileges and production role/grant data.
- Direct comparison with M1's production receipt implementation.
- M2 production identity, enabled-account, membership and assignment resolution.
- M4/M5 repository-binder composition on one production connection.
- Actual M5 invoice creation using M4's `BillableVisitSource`.
- M5 invoice-line immutable price behavior after catalogue updates.
- Hosted HTTPS and authenticated WebSocket delivery.
- Live outbox dispatch, retry and reconnect behavior.
- Multi-workstation concurrent replay/race behavior.
- Production database migrations and remote synthetic integration data.

The PostgreSQL billing test uses a protocol-compatible scripted SQL session. It
captures both SQL statements and bound parameters, checks clinic and identifier
bindings, validates patient mismatch handling, and confirms all expected scripted
responses are consumed. The published billable fixture and `MemoryStore` tests
are deterministic fakes. They verify application boundaries and projections, not
live PostgreSQL isolation or RLS.

## J. Independent testing conclusion

At the tested M4 commit, the assigned standalone clinical acceptance criteria for
authorization/isolation, clinical lifecycle, prescriptions, billing-source
projection and local receipt/event behavior were independently verified with all
24 M4 independent tests passing. The tests preserve meaningful assertions for
security boundaries, stale state, append-only history, ordering, exact money,
replay and rollback.

No M4 production defect was silently changed. The only findings are the two
explicit compatibility risks in Section G. Before final combined acceptance, the
team should resolve the receipt error-code decision and publish shared canonical
digest vectors, then execute the blocked live integration requirements in Section
I. This report does not approve, merge or otherwise change PR #55.

## K. Recommended PR #55 comment

> M5 independent testing completed for M4 at `7d18bb6b54956fc28b09fbb1d7912aefd0cebb65`.
>
> Added independent tests under `tests/independent/m4/` covering assigned-doctor authorization and cross-clinic isolation, protected narrative access, finalization/reload and stale versions, append-only amendments, prescription ordering and invalid transitions, the published 1,000 DZD billing-source contract, exact Decimal pricing, narrative-free projections, replay after version advancement, changed-payload key reuse, event visibility and transaction rollback.
>
> Results: `pytest -v tests/independent/m4` — **24 passed**; full `pytest --cov --cov-report=json` — **833 passed**, **98.06%** coverage; Ruff, Ruff format, mypy, coverage, source, repository, workflow and secret checks, model demo and `git diff --check` all passed with exit 0.
>
> The M4 standalone evidence uses deterministic in-memory and scripted-SQL fakes; no live PostgreSQL, RLS, M1 receipt adapter, M2 identity integration, M5 invoice composition, hosted WebSocket or multi-workstation behavior was executed. The receipt fake reports `IDEMPOTENCY_KEY_REUSED`, matching the checked-in error contract, but the reported M1/M5 `COMMAND_CONFLICT` difference requires cross-team resolution. Canonical digest compatibility also requires shared M1/M5 vectors.
>
> Conclusion: standalone M4 acceptance behavior is independently verified at this commit. Please complete the listed composed live-integration checks and resolve the two compatibility items before final merge.

## Changed files

Created only:

- `tests/independent/m4/test_m4_clinical_acceptance.py`
- `tests/independent/m4/test_m4_billing_projection.py`
- `docs/M4_SPRINT2_INDEPENDENT_TEST_REPORT.md` (this report)

No Git or GitHub mutation was performed: no stage, commit, push, branch switch,
merge, rebase, reset, stash, worktree operation or PR/comment operation was used.
