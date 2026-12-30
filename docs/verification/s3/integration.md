# Sprint 3 desktop integration

**30 December 2026 · Candidate only. Distribution on hold.** The sprint timebox has ended. The team still needs to review the feature changes and the final integrated revision. Earlier component reports describe their own commits. Use this record for the combined run.

## Source and review order

Base `b3496f6` includes #73 and #74. The combined source tree at `95a6481` uses the following heads. The integration commit adds this record and the cross-panel test.

| Order | Pull request and head | Scope |
| --- | --- | --- |
| 1 | #72 `455f16c` into #71 `5a83949` | Independent billing tests. #72 already contains this billing head. |
| 2 | #75 `8457f82` | Session host, navigation, packaging and preferences |
| 3 | #76 `5555348` | Access and patients |
| 4 | #77 `fab3d54` | Scheduling and appointment selection |
| 5 | #70 `729d127` | Clinical workspace |
| 6 | #71 with #72 included | Billing and recovery |
| 7 | Integration into main | Refresh from accepted main. Review only this record and the integration test. |

Recheck after any change. Keep the integration PR in draft through the feature merges. Squash merges change history. Bring main into the integration branch, compare the resulting tree with main and stop on any unreviewed product difference. Repeat the suite and obtain fresh approvals.

## Repeat the checks

Use the locked Python 3.14 environment with Tk and a display. Linux CI runs pytest under Xvfb. Leave database test settings unset for the offline run.

```sh
python -m pytest -v tests/integration/test_s3_desktop.py
python -m pytest -q -rs tests/independent/m5/test_s3_by_m1.py tests/unit/desktop/test_schedule_safety.py tests/unit/desktop/test_access_panel_security.py tests/unit/desktop/test_clinical_context_verification.py
python -m pytest -q -rs --cov --cov-report=json
python -m scripts.check_coverage
```

The six new cases use real Tk and production panel factories with a disconnected job queue and synthetic principals. Five cases check every allowed and forbidden route for the five roles. The sixth starts with an invoice, selects a different appointment through scheduling, verifies the exact selection in billing, then changes clinic and delivers late callbacks. These tests exercise local UI boundaries. Server authorization needs separate evidence.

## Observed on the combined candidate

| Check | Result | Limit |
| --- | --- | --- |
| Windows suite | 1,203 passed, 7 skipped, 96.86% coverage. Coverage gate passed. | Project Conda environment with the signed Windows Python 3.14.7 runtime for Tk. Local application control blocked the environment's Tk library. |
| Static checks | Ruff, formatting, mypy, Pylint, source, repository, workflow, requirements, deptry and secret checks passed. | Repeat on the final head. |
| Development API | Readiness 200. Unauthenticated staff request 401. | Earlier individual demo sign-ins cover all seven aliases. Repeat on the release build. |
| Isolated PostgreSQL | Both [platform](../../../supabase/tests/platform.sql) and [payment atomicity](../../../supabase/tests/payment_atomicity.sql) SQL checks passed on the test project. Zero clinic rows before and after rollback. | SQL assertions alone do not cover separate Python connections or a restore. |
| Extracted Windows preview | Fresh extraction and smoke launch exited 0. SHA-256 `9A76DDABA0C5C71998A91E700F8F16E6FCD4A2121308E84CF075A4FEF4F27B1D`. Runtime sources, packaging and public defaults matched the candidate. | Existing preview built from the same source tree. Build a fresh archive from accepted main and check it on a clean workstation. |

## Separate PostgreSQL run on f5e30d9

All seven cases passed on 30 December in 132.82 seconds against the separate Supabase test project with project Conda Python 3.14.10. The offline suite passed 1,203 tests. The seven skipped there passed in this separate run, giving 1,210 distinct passing cases across two profiles. Coverage of 96.86% applies to the offline run only.

The test process used verified TLS with separate application, dispatcher and fixture logins. It used temporary synthetic subjects and a fresh test clinic. Run this only with the isolated profile from the [test setup](../../runbooks/synthetic-clinic.md).

| Test file | Passed | Behavior exercised |
| --- | --- | --- |
| `tests/integration/test_platform_postgres.py` | 1 | Concurrent command, single committed payment, WebSocket hint and receipt |
| `tests/independent/m5/test_sprint2_postgres_payment.py` | 1 | Two sessions, one command and one set of side effects |
| `tests/integration/test_billing_workflow_postgres.py` | 3 | Recovery, reversal rollback, cross-clinic isolation and competing reversals |
| `tests/integration/test_scheduling_postgres_races.py` | 1 | Doctor and room overlap, adjacent slots and stale edits |
| `tests/integration/test_connected_visit.py` | 1 | Loopback Python HTTP service, remote PostgreSQL, synthetic tokens, access denial, completed visit and 600 DZD outstanding |

After cleanup, the test database had no clinics, people, Auth subjects, patients, appointments, consultations, invoices, payments, receipts, audit entries or outbox events. Temporary login roles and policies were removed. The four migrations and both service roles remained. This run did not exercise hosted sign-in or restore a backup.

## Release evidence still required

- Repeat the isolated checks on the final accepted revision with a fresh fixture. Include both `tests/integration` and `tests/independent/m5/test_sprint2_postgres_payment.py`. Record zero database skips.
- Follow [S1–S8](../../requirements.md) on one [Windows build](../../../packaging/README.md) across two workstations. Verify permission denials, revocation, conflicting bookings, preserved clinical history, payment reconciliation, reconnect, accessibility, clean install and rollback.
- Record the first hosted scheduling read separately, at least 30 warm reads, failures and nearest-rank p50 and p95. Keep measurements separate from synthetic timing tests.
- Rehearse [isolated restoration](../../runbooks/release-recovery.md). Record elapsed time, data gap, restored permissions, history, ledger, audit, receipts and outbox. Compare the original and restored balances.
- Attach sanitized results, final commit and archive hash to the integration review. Record independent verification and the Product Owner's explicit release or hold decision before distribution. Never publish secrets, identifiers from real records, clinical text or raw requests.
