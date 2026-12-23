# M5 Sprint 2 — Independent review corrections

## Findings and corrections

1. **Reversal permission failure.** The reversal workflow locked the parent invoice and then ran `SELECT ... FOR UPDATE` on `clinic_app.payment`. The runtime role has `SELECT` and `INSERT` on that append-only table, but no `UPDATE` privilege; PostgreSQL therefore rejected the row lock. Reversal now locks only the invoice, re-reads the immutable payment with a clinic-scoped `SELECT`, checks that its `invoice_id` matches the locked invoice, loads its prior reversals, validates the remaining amount, inserts a reversal, and advances the invoice version. Reversal, version, command receipt, audit and outbox writes remain in one transaction. No database permissions changed. Every reversal for a payment reaches the same parent invoice lock, so competing transactions serialize before reading prior reversals. The matching payment read prevents a stale preliminary lookup from directing a reversal to a different invoice.
2. **Wrong stale-version type.** `check_version` raised `InvalidTransitionError` for version mismatch. It now raises `ConcurrencyError(code="STALE_VERSION")`, a `ConflictError` subtype that maps to HTTP 409. Malformed expected versions still raise `ValidationError`. Receipt lookup still precedes version comparison, preserving identical authorized replay after a later invoice version.
3. **Unreliable PostgreSQL fixture.** The shared setup created an `ISSUED` invoice without number, issue timestamp or due date. The setup now supplies all three. Each M5 database scenario creates its own unique issued invoice with a 1,000 DZD line and fresh command keys. The fixture verifies the `platform-test-<clinic UUID>` clinic name before creating rows. The admin cleanup removes reversal rows before payments. The runbook requires cleanup in a `finally` step, including after test failure; the runtime role intentionally has no DELETE privilege. Test-created rows stay inside the disposable clinic until that cleanup runs.

## Verification design and guarantees

The independent same-key payment race still asserts one payment, receipt, audit entry and outbox event, plus 600 DZD outstanding. Local recovery tests pass unchanged. The workflow PostgreSQL tests cover 1,000 DZD invoice → 400 DZD payment → 100 DZD reversal → 700 DZD outstanding, identical reversal replay after version advancement, changed-key conflict, overpayment and over-reversal errors, unchanged balance/version/business/effect counts after rejection, and cross-clinic invisibility. The new two-session reversal race submits distinct 250 DZD reversals against a 400 DZD payment. It expects one receipt, one `STALE_VERSION`, one persisted reversal, and 850 DZD outstanding; a retry at the current version must receive `reversal.exceeds_payment` without new rows or effects. These real PostgreSQL tests are prepared but have **not** been executed against a database.

## Changed-file inventory

| File | Change |
| --- | --- |
| `src/clinic_management/application/billing/_helpers.py` | Clinic-scoped payment re-read and parent check; typed stale-version error. |
| `src/clinic_management/application/billing/workflow.py` | Pass locked invoice ID to payment re-read. |
| `src/clinic_management/infrastructure/persistence/billing/payment.py` | Remove payment `FOR UPDATE` query. |
| `supabase/tests/race_fixture_setup.sql` | Valid issued invoice fields. |
| `supabase/tests/race_fixture_cleanup.sql` | Delete reversals before payments. |
| `tests/integration/test_billing_workflow_postgres.py` | Unique invoices and keys, rejection snapshots, replay and reversal race. |
| `tests/independent/m5/test_sprint2_postgres_payment.py` | Use the shared fresh-invoice setup; independent assertions remain intact. |
| `tests/support/billing_workflow.py` | Remove obsolete payment-lock fake. |
| `tests/unit/application/test_billing_workflow.py` | Assert invoice-only lock sequence. |
| `tests/unit/application/test_billing_workflow_edges.py` | Assert typed concurrency, reversal without payment lock, and parent mismatch rejection. |
| `tests/unit/infrastructure/test_billing_persistence_mapping.py` | Assert payment reads contain no row lock. |
| `docs/runbooks/connected-platform.md` | Document M5 opt-in and admin cleanup. |
| `docs/M5_INDEPENDENT_REVIEW_FIXES_REPORT.md` | This report. |

## Local results

All commands used `C:\Users\PC\miniconda3\envs\cms\python.exe` in place of `python`, because `python` was absent from this PowerShell session's `PATH`.

| Command | Actual result |
| --- | --- |
| `python -m pytest -q tests/independent/m5/test_sprint2_payment_recovery.py` | 4 passed; independent tests unchanged. |
| `python -m pytest -q -rs tests/independent/m5/test_sprint2_postgres_payment.py tests/integration/test_billing_workflow_postgres.py` | 4 skipped; opt-in database flag unset, no database contacted. |
| `python -m pytest --cov --cov-report=term-missing --cov-report=json` | Initial run: 942 passed, 5 skipped, 2 GUI failures and 7 temp-directory errors; 96.83% coverage. Failures were local Tcl initialization and denied host temp access. |
| `python -m pytest -q --cov --cov-report=term-missing --cov-report=json -k 'not test_bound_payment_and_recovery_buttons'` | Workspace temp directory: 949 passed, 5 skipped, 2 GUI tests deselected; 97.32% coverage. The temp directory was removed before scanner checks. |
| `python -m scripts.check_coverage` | Passed on the final 97.32% coverage JSON. |
| `python -m ruff check src tests scripts` | Passed. |
| `python -m ruff format --check src tests scripts` | Passed. |
| `python -m mypy` | Passed, 269 source files. |
| `python -m scripts.check_source` | Passed after removing temporary test fixtures; 0 violations. |
| `python -m scripts.check_repository` | Passed; 0 forbidden tracked artifacts. |
| `python -m scripts.check_workflows` | Passed; 0 violations. |
| `python -m scripts.check_secrets` | Passed after temporary fixture removal; 0 candidates. |
| `python -m scripts.demo_model` | Passed; 1,000/400/600 scenario. |
| `git diff --check` | Passed. |

The two deselected GUI tests cannot initialize Tcl in this local shell despite the installed `init.tcl`; they are unrelated to the billing changes and remain a local verification limitation. The five skipped tests comprise four M5 PostgreSQL tests and one shared platform PostgreSQL test. No remote database was contacted, and no migration or deployment ran.

## Remaining acceptance work

Run the prepared tests in a coordinated session against an explicitly approved disposable PostgreSQL clinic, then run admin fixture cleanup in `finally`. Confirm actual runtime grants, RLS, concurrent reversal ordering, rollback and 1,000/400/100/700 balance on that target. Complete M2 identity and authorization composition, M4 clinical billing-source integration, event visibility, desktop/hosted integration, CI and human re-review. Resolve local Tcl test execution or obtain CI evidence for the two GUI tests. **Full Sprint 2 acceptance is not claimed.** No branch, stage, commit, push, merge or PR action was performed.
