# Sprint 3 independent verification of M4

**Verdict: failed.** M5 verified assigned-doctor access, the two-session stale-write guard, finalized-record protection, API denials and preservation of history in the local workflow. Four desktop acceptance assertions failed. The restore comparison, authenticated hosted workflow and shared-shell integration remain blocked.

- Independent verifier: Ayyoub (M5), 22 December 2026.
- Scope: [issue #68](https://github.com/mohamedeghboudj/clinic-management-system/issues/68) and [PR #70](https://github.com/mohamedeghboudj/clinic-management-system/pull/70). PR #70 was open and unmerged with the exact head below.
- Accepted kickoff: `5fabeb955d504204054c422ba9d8a2a009e5d294`.
- Tested M4 HEAD: `147111a5ee326843fef8eae05514fad3ac4a49bc`, abbreviated `147111a` in the matrix.
- Checkout: `C:\Ayyoub\clinic-management-system-s3-m4-verify`, branch `test/s3-m5-verify-m4`. The initial Git status was clean. Final tracked diff and index were clean, with only the three independent deliverables listed below as untracked files. The reference checked for the stacked PR base was `origin/feature/s3-clinical-desktop`.
- Environment: Windows 11, Conda `cms`, Python 3.14.10, pytest 9.2.0, real Win32 Tcl/Tk 8.6.13. The Python executable was `C:\Users\PC\miniconda3\envs\cms\python.exe`. Both `clinic_management` and its clinical panel imported from this verification checkout's `src` directory.

## Evidence matrix

| story | scenario | build SHA | environment | setup | command or action | expected | observed | pass/fail/blocked | independent verifier | evidence link |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| #68 / S4 | A. Assigned doctor opens checked-in appointment | `147111a` | Win32 Tk + loopback HTTP + memory workflow | Checked-in synthetic visit, assigned doctor | Select visit and click Start | Selection alone is read-only. Explicit start uses correct patient, appointment, consultation and version. | Only GETs on selection. Start created the linked draft at v0, confirmed by the receipt, Tk state and a fresh repository read. | Pass | Ayyoub (M5) | [Test](../../../tests/independent/m4/test_s3_by_m5.py#L124) |
| #68 / S7 | B. Two-session stale save and explicit recovery | `147111a` | Win32 Tk + loopback HTTP + memory workflow | Two HTTP sessions for the assigned doctor | Save in B, save stale in A, Compare, Reload, then Save | Stale write rejected, newer commit intact, local draft available during comparison, no implicit retry. | HTTP 409 on v0. Store unchanged by stale save and by Compare/Reload. Compare showed B's note beside A's draft. Explicit Reload replaced the editor with B's version. Another Save advanced to v2. | Pass | Ayyoub (M5) | [Test](../../../tests/independent/m4/test_s3_by_m5.py#L158) |
| #68 / S4 | C. Final content and authorized correction | `147111a` | Loopback HTTP + memory workflow | Finalized synthetic note at v1 | PATCH with current version, then test authorized amendment route | Finalized note and original entry remain unchanged. Corrections append. | HTTP 409 `INVALID_TRANSITION`, unchanged note, version, entry and store on rejection. Amendment cases in G preserved the original. | Pass | Ayyoub (M5) | [Finality](../../../tests/independent/m4/test_s3_by_m5.py#L202), [amendments](../../../tests/independent/m4/test_s3_by_m5.py#L417) |
| #68 / S1 | D. Secretary reads directly and selects in desktop | `147111a` | Loopback HTTP + Win32 Tk | Synthetic secretary | GET consultation, patient history and entry. Select restricted visit in Tk. | Denial payload has no clinical content. Desktop stays empty. | All three GETs returned 403 with safe error fields. Note and history stayed empty in Tk. | Pass | Ayyoub (M5) | [API](../../../tests/independent/m4/test_s3_by_m5.py#L236), [Tk](../../../tests/independent/m4/test_s3_by_m5.py#L254) |
| #68 / S1 | E. Unassigned doctor and other clinic denied | `147111a` | Loopback HTTP + Win32 Tk | Unassigned doctor in same clinic and doctor in a different clinic | Same three direct GETs and desktop selection | Server denies reads without private data, desktop stays empty. | Same-clinic actor received 403. Other-clinic actor received 404 on consultation and entry and 403 on history. All payloads stayed metadata-only and private desktop data stayed empty. Other-clinic editor control failed separately. | Pass | Ayyoub (M5) | [API](../../../tests/independent/m4/test_s3_by_m5.py#L236), [Tk](../../../tests/independent/m4/test_s3_by_m5.py#L254) |
| #68 / S1 | E. Controls after hidden consultation lookup | `147111a` | Win32 Tk + loopback HTTP | Other-clinic doctor, consultation GET returns 404 | Deliver failed selection lookup | Editor disabled for unavailable context. | Editor was enabled with empty text. | Fail | Ayyoub (M5) | [Finding 4](#finding-4--editable-state-after-a-hidden-consultation) |
| #68 / S7 | F. Patient and appointment callback isolation, in-flight cancellation, epoch, sign-out and close | `147111a` | Win32 Tk + loopback HTTP + test-local jobs | Completed responses queued for Tk, one in-flight HTTP response held behind an event | Switch patient or appointment, advance epoch, cancel work and close twice | No old clinical text renders in a new context. Pending work is cancelled and repeat close is safe. | Old queued callbacks were dropped. In-flight read cancelled. Inactive epoch suppressed rendering. Sign-out cancelled queued work and destroyed the panel once. | Pass | Ayyoub (M5) | [Context changes](../../../tests/independent/m4/test_s3_by_m5.py#L276), [in-flight read](../../../tests/independent/m4/test_s3_by_m5.py#L299), [sign-out](../../../tests/independent/m4/test_s3_by_m5.py#L323) |
| #68 / S1 | F. Unsubmitted private form fields on context switch | `147111a` | Win32 Tk + loopback HTTP | Open prior patient's finalized history and type synthetic form inputs | Switch to another patient | Clear the old context's clinical forms. | Main note cleared. Correction reason, replacement and medication input stayed populated. | Fail | Ayyoub (M5) | [Finding 1](#finding-1--private-form-inputs-survive-a-patient-switch) |
| #68 / S7 | F. Expired authentication | `147111a` | Win32 Tk + real VisitClient + loopback HTTP | Expire previously valid synthetic session | Refresh through real HTTP | 401 clears private state and calls the host expiration hook. | 401 and private-state clearing confirmed. Hook called zero times. | Fail | Ayyoub (M5) | [Finding 3](#finding-3--http-401-does-not-expire-the-desktop-session) |
| #68 / S7 | B/F. Latest unsaved edit on reconnect | `147111a` | Win32 Tk + loopback HTTP | Type two edits at the same server version | Refresh without saving | Most recent editor text survives the read-only refresh. | Editor reverted to the first unsaved edit. Store stayed unchanged. | Fail | Ayyoub (M5) | [Finding 2](#finding-2--reconnect-restores-an-older-unsaved-edit) |
| #68 / S4, S5 | G. Preserved history and service handoff | `147111a` | Loopback HTTP + memory workflow + Win32 Tk | Finalized note, two amendments, one two-line prescription and one active service | Reopen with another authorized session, inspect relationships and publish service | Original stable, amendments ordered and linked, prescription and service references correct. | Original and first correction retained. Ordered amendment and prescription links verified from a fresh read. Catalogue and billing-source projection matched, with only service IDs added to the host selection. | Pass | Ayyoub (M5) | [History](../../../tests/independent/m4/test_s3_by_m5.py#L417), [handoff](../../../tests/independent/m4/test_s3_by_m5.py#L469) |
| #65, #68 / S7 | Shared shell and installed desktop | `147111a` | Real shared shell pending | Shared contract absent from tested revision | Mount and exercise integrated launcher, including two session activations | Job, selection, expiration and shutdown behavior through actual shell. | Structural test host exercised. The tested revision lacked the M1 shell, and a read-only GitHub comparison for `feature/s3-desktop-shell` returned 404. | Blocked | Ayyoub (M5) | [#65](https://github.com/mohamedeghboudj/clinic-management-system/issues/65) |
| #68 / S1 | Development host public smoke | Deployed SHA unverified | Development Render API | No staff identity | `python -m scripts.check_hosted_platform` | Ready response, anonymous HTTP and event upgrade rejected. | Readiness OK, both anonymous requests returned 401. | Pass | Ayyoub (M5) | [Smoke script](../../../scripts/check_hosted_platform.py) |
| #68 / S4, S7 | Hosted authenticated workflow and PostgreSQL integration | `147111a` local | Hosted App/Auth and isolated PostgreSQL | Synthetic accounts and approved fixture unavailable | Two-workstation desktop flow and opt-in PostgreSQL tests | Verified authenticated deployment and committed persistence. | Public smoke exercised independently. No authenticated hosted or opt-in PostgreSQL evidence. | Blocked | Ayyoub (M5) | [Skip ledger](#skipped-tests) |
| #68 / S8 | H. Isolated restore | `147111a` local | M1-operated recovery target | Approved isolated target and before snapshot pending | Compare before and after the operator's restore | Original, amendments, prescription, service references and grants match within recorded recovery point. | Checklist ready. Target and before/after records unavailable. | Blocked | Ayyoub (M5) | [Restore checklist](#isolated-clinical-restore-checklist) |

## Execution and scope

The kickoff diff covered seven files. Reviewed the panel, its layout and helper protocols, the presenter changes, both author test modules and M4's evidence. Reviewed the inherited clinical client and view, HTTP route registration and middleware, clinical workflow and authorization, in-memory and SQL persistence paths, Sprint 2 independent clinical and billing-projection tests, and the [connected visit contract](../../contracts/connected-visit.md), [requirements](../../requirements.md), [permissions](../../permissions.md) and [restore runbook](../../runbook.md).

M4 author tests use fake transport or directly invoke HTTP handlers. The M5 suite uses real aiohttp routing, platform error serialization, VisitClient, ClinicalApiClient and ClinicalService on loopback. Synthetic identity resolution and in-memory repositories are fixtures. Desktop cases use real Tk widgets with a test-local host and manually scheduled jobs. Delay cases hold either a completed Tk callback or an actual HTTP response. The shell test doubles do not certify the integrated M1 background worker, live identity, WSS reconnect, an installed desktop or peer usability. The service handoff is a host selection and a billing-source projection. Durable invoice-line references are on the restore checklist.

### Local reproduction

From the independent worktree in PowerShell with `cms` activated, set process-local library and temporary paths. The Conda runtime originally reported `Can't find a usable init.tcl` even with its library path set. The worktree-local copies loaded with the existing Conda binaries. The first baseline also produced seven fixture setup errors because the default Windows temporary location was inaccessible. Moving the process temporary directory into the ignored `.tools` directory resolved those errors.

```powershell
$m5Repo = (Get-Location).Path
$m5Tk = Join-Path $m5Repo '.tools/m5-tk'
$m5Temp = Join-Path $m5Repo '.tools/m5-temp'
New-Item -ItemType Directory -Force $m5Tk, $m5Temp | Out-Null
Copy-Item -LiteralPath "$env:CONDA_PREFIX/Library/lib/tcl8.6", "$env:CONDA_PREFIX/Library/lib/tk8.6" -Destination $m5Tk -Recurse -Force
$env:TCL_LIBRARY = Join-Path $m5Tk 'tcl8.6'
$env:TK_LIBRARY = Join-Path $m5Tk 'tk8.6'
$env:TEMP = $m5Temp
$env:TMP = $m5Temp
$env:PYTHONPATH = Join-Path $m5Repo 'src'
python -m pytest -q -rs tests/independent/m4/test_s3_by_m5.py
python -m pytest --cov --cov-report=json -rs
python -m scripts.check_coverage
```

### Results

| Run | Result |
| --- | --- |
| Initial baseline with default Windows temporary path | 1,026 passed, seven skipped and seven setup errors due to `WinError 5` on the temporary directory. |
| Baseline before independent changes, after using worktree-local Tcl/Tk and temporary paths | 1,033 passed, seven skipped, one Tk cleanup warning. Total statement/branch coverage 96.69%. Per-module coverage gate passed. |
| Focused acceptance | 14 passed, four failed in 6.21 s. No skips or warnings. |
| Full regression with independent tests | 1,047 passed, four failed, seven skipped, one warning in 60.63 s. All four failures are the same independent assertions as in the focused run. |

The first full run also encountered a loopback timeout during service handoff when Windows attempted Tk variable cleanup on a worker thread. The test harness now collects Tk cycles on the Tk thread, and the focused and full reruns both passed service handoff. The final full run reported the same Tk variable cleanup warning as the baseline during the existing scheduling desktop test.

Combined statement and branch coverage increased from 96.69% to 96.75%. `python -m scripts.check_coverage` passed at baseline and after the independent suite. The gate requires at least 80% branch coverage for each measured module with branches, and 80% statement coverage for branch-free modules.

| M4 changed production module | Baseline branches covered | Final branches covered |
| --- | ---: | ---: |
| `desktop/panels/clinical.py` | 97/116 (83.62%) | 98/116 (84.48%) |
| `desktop/panels/_clinical_helpers.py` | 26/30 (86.67%) | 27/30 (90.00%) |
| `desktop/panels/_clinical_layout.py` | 20/22 (90.91%) | 20/22 (90.91%) |
| `desktop/presenters/clinical.py` | 25/30 (83.33%) | 27/30 (90.00%) |

### Quality and repository checks

| Gate | Observed |
| --- | --- |
| `python -m ruff check src tests scripts` | Passed. |
| `python -m ruff format --check src tests scripts` | Passed, 332 files formatted. |
| `python -m mypy` | Passed, 328 files checked. |
| `python -m pylint --persistent=no src tests scripts` | Passed, 10.00/10. |
| `python -m deptry .` | Passed, zero dependency declaration issues. |
| `python -m scripts.check_source` and `python -m scripts.check_secrets` | Passed, zero source violations and zero secret candidates. |
| `python -m scripts.check_repository`, `python -m scripts.check_workflows`, `python -m scripts.requirements_input` | Passed. |
| `python -m build --no-isolation` and `python -m scripts.demo_model` | Source distribution and wheel built. In-memory visit demonstration passed. |
| `python -m pip_audit --requirement requirements.txt` and `python -m pip_audit --requirement requirements-dev.txt --disable-pip` | Both passed with network access after sandboxed requests failed. The audit reported no known vulnerabilities for either lock. |
| `python -m scripts.check_coverage` | See the regression and coverage results. |
| `git diff --check` | Passed. Each untracked deliverable also checked with `git diff --no-index --check`. |

Windows results above are local. The Ubuntu and Windows Actions matrix and GitHub CodeQL require the PR workflow and were outside this local run.

### Skipped tests

The seven integration cases have the same status as the clean baseline. No isolated fixture opt-in was enabled.

| Test location | Count | Reason |
| --- | ---: | --- |
| [Independent Sprint 2 payment test](../../../tests/independent/m5/test_sprint2_postgres_payment.py#L24) | 1 | Requires approved synthetic platform-test clinic and billing flag. |
| [Billing PostgreSQL workflow](../../../tests/integration/test_billing_workflow_postgres.py#L212) | 3 | Requires an approved isolated billing workflow fixture. |
| [Connected visit](../../../tests/integration/test_connected_visit.py#L241) | 1 | Requires a disposable database and the explicit connected-visit test flag. |
| [Platform PostgreSQL](../../../tests/integration/test_platform_postgres.py#L174) | 1 | Requires an isolated remote race fixture. |
| [Scheduling PostgreSQL races](../../../tests/integration/test_scheduling_postgres_races.py#L63) | 1 | `TEST_DATABASE_URL` was unset. |

## Findings

### Finding 1 · Private form inputs survive a patient switch

**High.** Expected all patient-specific working fields to clear on an accepted switch. The main note and entry state cleared. The correction reason, replacement and unfinished prescription input from the previous patient remained on screen.

The panel resets presenter context with [`show`](../../../src/clinic_management/desktop/panels/clinical.py#L144), which leaves widget-owned form variables populated. The hook that clears them is [`clear_all`](../../../src/clinic_management/desktop/panels/_clinical_layout.py#L206), currently used on [close](../../../src/clinic_management/desktop/panels/clinical.py#L484). Clear those buffers at the accepted context boundary and on access loss. Keep rejected switches consistent with the current selection and draft.

```powershell
python -m pytest -q tests/independent/m4/test_s3_by_m5.py::test_patient_switch_clears_unsubmitted_clinical_forms
```

### Finding 2 · Reconnect restores an older unsaved edit

**High.** Expected the latest typed text to survive a read-only reconnect. After two edits the cache still held the first text. Refresh rendered that older text into the editor, losing the second edit without any server write.

[`_on_note_edited`](../../../src/clinic_management/desktop/panels/clinical.py#L269) updates the cached draft only on the first change. [The refresh path](../../../src/clinic_management/desktop/presenters/clinical.py#L431) re-emits that state even when the server version is unchanged. Update the local buffer on every edit while keeping the dirty status, and render refreshes from the latest local buffer.

```powershell
python -m pytest -q tests/independent/m4/test_s3_by_m5.py::test_second_unsaved_edit_survives_reconnect_refresh
```

### Finding 3 · HTTP 401 does not expire the desktop session

**Medium.** Expected a real HTTP 401 to clear loaded notes and notify the host once. The panel cleared the note and presenter data. The host received zero notifications.

[`VisitClient._exchange`](../../../src/clinic_management/desktop/clients/visit.py#L124) returns a typed authentication exception with a generic code. [The presenter](../../../src/clinic_management/desktop/presenters/clinical.py#L84) retains the code and [the panel](../../../src/clinic_management/desktop/panels/clinical.py#L453) only recognizes `UNAUTHENTICATED`. Normalize HTTP 401 to the stable authentication category at the desktop boundary, then verify shell expiration when #65 is wired. The inherited transport and M4's new host hook are both involved.

```powershell
python -m pytest -q tests/independent/m4/test_s3_by_m5.py::test_expired_http_session_clears_note_and_notifies_host
```

### Finding 4 · Editable state after a hidden consultation

**Medium.** Expected read-only controls when the selected consultation could not be loaded. The API sent a metadata-only 404 and the private fields stayed empty. The note editor was enabled because a failed consultation lookup looked like an unstarted appointment.

[`_load_context_with_consultation`](../../../src/clinic_management/desktop/panels/clinical.py#L159) leaves the selected appointment in state after a failed read. [`set_write_controls`](../../../src/clinic_management/desktop/panels/_clinical_layout.py#L159) allows the start editor whenever there is a patient, an appointment and no loaded consultation beyond its denial-code list. Require a confirmed startable appointment context and disable controls after a failed existing-consultation lookup. Keep the server's non-disclosing 404.

```powershell
python -m pytest -q 'tests/independent/m4/test_s3_by_m5.py::test_denied_selection_keeps_desktop_private_fields_empty[other-clinic]'
```

## Isolated clinical restore checklist

**Blocked pending M1's approved synthetic recovery target and paired baseline snapshot.** M1 operates recovery credentials and the restore. M5 compares only the authorized synthetic fixture and records counts and match verdicts.

1. Before the backup, have M1 confirm an approved isolated synthetic source and distinct isolated target, release and schema revisions, fixture scope, backup cutoff and read-only verifier access. Confirm no real patient data is in scope.
2. Record a restricted baseline from a consistent cutoff. Include appointment, patient, clinic, doctor and consultation association, consultation status and version, and original-entry count and content. Record an ordered amendment chain for each entry with its clinic, patient, original-entry link, author, reason, replacement content and timestamp. Use the API's chronological order with ID as the tie-breaker.
3. Capture prescription count, clinic/patient/consultation/prescriber link, status and ordered items. Capture service reference count and target catalogue identity, including invoice-line source consultation/service links and stored currency/price when the fixture is billed. Capture relevant scoped grants and counts of orphaned or mismatched references.
4. After M1 restores and confirms readiness against the isolated target, repeat the same scoped reads at the restored cutoff. Compare the original and finalized consultation field by field, the complete ordered amendment chain, prescription and item order, service relationships and totals. Confirm no extra or missing records, duplicate links or orphan references.
5. Use authorized synthetic doctor and restricted synthetic staff accounts to verify private clinical data can be reread by the assigned doctor and remains absent from secretary, unassigned-doctor and other-clinic responses. Confirm approved billing references can be read without clinical narrative.
6. Record operator and verifier, start/end time, recovered cutoff, elapsed recovery time, before/after counts and match/denial verdicts. Keep raw fields, identifiers, backup details and credentials in the approved restricted channel. Share only counts and verdicts in sprint evidence. M1 handles isolation and teardown.

## Files and submission

| File | Independent change |
| --- | --- |
| [`tests/independent/m4/test_s3_by_m5.py`](../../../tests/independent/m4/test_s3_by_m5.py) | Acceptance assertions for A–G, including the four failing cases. |
| [`tests/independent/m4/s3_harness.py`](../../../tests/independent/m4/s3_harness.py) | Synthetic identities, seeded memory data, real loopback application and test-local desktop timing. |
| `docs/verification/s3/m5-independent-m4.md` | Independent evidence, quality results, findings and restore checklist. |

After reviewing the red assertions, use the independent verification checkout. The suggested PR base is `feature/s3-clinical-desktop` and its head is `test/s3-m5-verify-m4`. The commit message is `test(clinical): add M5 Sprint 3 independent verification`.

```powershell
Set-Location 'C:\Ayyoub\clinic-management-system-s3-m4-verify'
git add -- tests/independent/m4/test_s3_by_m5.py tests/independent/m4/s3_harness.py docs/verification/s3/m5-independent-m4.md
git diff --cached --check
git diff --cached
git commit -m "test(clinical): add M5 Sprint 3 independent verification"
git push -u origin test/s3-m5-verify-m4
```

### Suggested draft PR title

Sprint 3 · M5 independent verification of M4 clinical records (#68)

### Suggested PR description

> Independently verifies #68 against PR #70 at `147111a5ee326843fef8eae05514fad3ac4a49bc`. Synthetic loopback HTTP and real Tk cases cover assigned access, stale conflicts, finalized note protection, direct API denial, context lifecycle and clinical history links.
>
> Local acceptance failed on old form values after patient switch, loss of the latest unsaved edit on reconnect, missing host expiration on HTTP 401 and an enabled editor after a cross-clinic 404. The failing assertions are included for retesting. See the independent report for commands, quality checks and the M1-operated restore checklist.
>
> Shared-shell wiring, the authenticated hosted workflow, isolated PostgreSQL integration and restore comparison remain pending. The PR targets the M4 feature branch for independent review.

---

## Second independent verification · 24 December 2026

**Local acceptance verdict — FAIL.** The four original failing assertions now pass. Follow-up cases found draft loss, clinical content restored after expiration, and editable clinical form controls after an access denial. M4 is not ready for the next integration stage within the verified local scope.

### Verified revision and environment

| Item | Evidence |
| --- | --- |
| Previous M4 revision under test | `147111a5ee326843fef8eae05514fad3ac4a49bc` |
| Previous independent verification baseline | `fbc82c74193666b2c2cc4aaeb46de673a877b575` |
| Current M4 revision under test | `a7992f119546f804225111223df33a5b78108b7a` |
| Checkout | `C:\Ayyoub\clinic-management-system-s3-m4-verify`, branch `test/s3-m5-verify-m4`, clean at intake. HEAD exactly matched the locally fetched `origin/feature/s3-clinical-desktop`. Its latest reflog entry recorded a fast-forward fetch on 24 December at 22:42:51 +0100. The local verification branch was seven commits ahead of its own upstream. |
| Runtime | Conda `cms` Python 3.14.10, pytest 9.2.0 and real Win32 Tk 8.6.13. `clinic_management` and `clinic_management.desktop.panels.clinical` imported from this worktree's `src`. Tests used a structural host, real loopback HTTP and synthetic in-memory data. |
| Independent assertion integrity | The diff from `fbc82c7` through the tested HEAD was empty for the independent M4 directory and this report. M4 did not remove, skip, or change any independent assertion or fixture. The required mypy settings in `pyproject.toml` were also unchanged. |

M4's `5b6144d38f00310336b9e0c6cfbf3b5c3a1979db` added widget resets on encounter changes, per-edit draft capture, typed authentication normalization and unavailable-context handling. It replaced the platform-constant branch in Windows high-contrast detection with an optional `ctypes.windll` lookup. The final head refactored panel actions and dispatch, added encounter validation, refined stale-job and widget cleanup, and expanded author-side regression coverage. The intervening main merge brought the lock and CodeQL updates.

### Acceptance findings

| Original defect | Verdict | Expected behavior | Observed behavior |
| --- | --- | --- | --- |
| 1. Patient-switch privacy | **PASS** | Clear old context and all private forms. Discard old reads and callbacks. | The selected history entry, correction reason and replacement, all eight prescription inputs, filter and old note cleared. The corrections pane returned to its empty state. Old queued responses were suppressed on patient and appointment changes. The held HTTP read was cancelled on switching patients. |
| 2. Reconnect and unsaved edits | **FAIL — callback timing** | Keep the newest draft through repeated read-only refreshes. Reload and save require explicit actions. | Three successive refreshes returned only successful GETs and preserved the current draft and store snapshot. Explicit Reload restored the stored original, and explicit Save emitted one successful PATCH and advanced the version to 1. An edit made after the refresh response completed was overwritten in the Tk editor by the queued callback. |
| 3. Session expiration | **FAIL — delayed successful read** | Notify the host once, clear private content and prevent any earlier response from restoring it. | Two actual HTTP 401 responses cleared the view and notified the test host exactly once. A previously authorized HTTP 200 response then restored the original note while the panel remained mounted at the same session epoch. Repeated close succeeded and cleared state. |
| 4. Cross-clinic access denial | **FAIL — incomplete form lockout** | Show a safe denied state, clear private fields and disable clinical editing and unauthorized actions. | The response was HTTP 404 with safe metadata. The note, history and form values were empty. The note editor and Start, Save, Finalize, Issue Prescription and Append Amendment buttons were disabled. Invoking the disabled submit buttons generated no request, and the store was unchanged. The Add Item button, all eight prescription entry widgets and the correction replacement input remained enabled. |

#### Remaining defects and reproduction

Run these cases from the verification checkout with `cms` and the local Tcl/Tk paths described above. Each test uses synthetic records and real Tk widgets.

1. **A queued refresh can overwrite the newest draft.** Open a saved draft, type a local change and request refresh. Let the HTTP job complete while its Tk render is queued. Type a newer change and then deliver that callback. The editor shows the earlier text even though the presenter cached the newer text. The render path applies the captured snapshot after validating the visit. [Regression test](../../../tests/independent/m4/test_s3_reverification.py#L64) · [Panel dispatch](../../../src/clinic_management/desktop/panels/_clinical_dispatch.py#L466)
2. **An approved read can restore private content after expiration.** Open a draft and hold a Reload's successful response after the server computes it. Expire the synthetic session and let two subsequent Reloads return 401. Confirm both private-state clearing and a single host notification, then release the held response. It restores the clinical note. The test host records expiration while retaining the panel and epoch, so this demonstrates panel behavior during that interval. Actual shell sign-out timing remains unverified. [Regression test](../../../tests/independent/m4/test_s3_reverification.py#L79) · [Panel dispatch](../../../src/clinic_management/desktop/panels/_clinical_dispatch.py#L466)
3. **Cross-clinic denial leaves local clinical controls active.** Select a synthetic consultation using a doctor from another clinic. After the 404, observe the denied banner and disabled note and submit controls. The prescription fields, Add Item and correction replacement field remain active. The request trace shows only the denied GET, so the finding concerns the desktop lockout. [Regression test](../../../tests/independent/m4/test_s3_reverification.py#L123) · [Clinical layout](../../../src/clinic_management/desktop/panels/_clinical_layout.py#L146)

### Verification coverage and scope

The original independent suite exercised assigned-doctor access, deliberate creation, read-only selection and refresh, the two-session stale-write conflict, Compare, Reload, explicit Save, finalized record immutability, append-only history, secretary and unassigned-doctor denials, cross-clinic isolation, context switching, cancellation, stale epoch handling, sign-out, repeated closure, and service and prescription relationships. The new cases add repeated refresh, the queued-render race, two actual 401s with a held successful response, and full form lockout checks.

### Test and coverage results

| Run | Result |
| --- | --- |
| Original `python -m pytest tests/independent/m4 -v -rs` before test additions | **42 passed**, no skips or warnings, 6.97 s. This includes all 18 historical Sprint 3 cases and all four previous red assertions. |
| Focused rerun with follow-up cases and CI pins | **43 passed, 3 failed**, no skips, two pytest cache warnings, 9.36 s. The repeated-refresh case passed. The three failures are listed above. |
| Full `python -m pytest --cov --cov-report=json -rs` in the original Conda environment | **1,058 passed, 3 failed, 7 skipped**, one Tk cleanup warning, 50.18 s. |
| Full rerun with CI pins | **1,058 passed, 3 failed, 7 skipped**, one Tk cleanup warning and two pytest cache warnings, 59.63 s. All failures match the focused suite. |
| Coverage from the pinned full run | **96.69% combined**, with **97.53% statements** (9,417/9,655) and **92.86% branches** (1,989/2,142). The global 80% gate and the per-module gate passed. |

The pinned run used a worktree-local overlay with psycopg and psycopg-binary 3.3.10, Pylint 4.2.0, Astroid 4.4.1 and types-PyYAML 6.0.12.20261206 from the current hash-locked requirements. It left the shared Conda environment and dependency files intact. The initial `pip check` detected that Conda still had psycopg 3.3.9. The overlay resolved the mismatch. The sandbox could not read some downloaded package files, so the successful pinned checks ran with approved local execution. The cache warnings concerned writes under the existing `.pytest_cache`.

| M4 desktop module | Branches covered |
| --- | ---: |
| `panels/clinical.py` | 73/80 (91.25%) |
| `panels/_clinical_actions.py` | 43/52 (82.69%) |
| `panels/_clinical_dispatch.py` | 79/86 (91.86%) |
| `panels/_clinical_helpers.py` | 35/38 (92.11%) |
| `panels/_clinical_layout.py` | 24/30 (80.00%) |
| `presenters/clinical.py` | 35/40 (87.50%) |

### Quality gates

| Command | Result |
| --- | --- |
| `python -m ruff check src tests scripts` | Pass, 0.51 s. |
| `python -m ruff format --check src tests scripts` | Pass, 336 files, 0.34 s. |
| `python -m mypy` | Pass, 332 files, 29.34 s with the pinned environment and a fresh cache. |
| `python -m mypy --platform linux` | Pass, 332 files, 40.04 s with the pinned environment and a fresh cache. This checks Linux platform inference from Windows. |
| `python -m scripts.check_source` | Pass, zero source violations, 3.95 s. |
| `python -m scripts.check_secrets` | Pass, zero candidates, 44.71 s. |
| `python -m pylint --persistent=no src tests scripts` | Pass, 10.00/10 with Pylint 4.2.0, 30.59 s. |
| `python -m deptry .` | Pass, 191 files scanned, 1.37 s. |
| `python -m pip check` | Initial Conda check failed on the psycopg pin. Pass with the overlay, 2.57 s. |
| `python -m pytest --cov --cov-report=json -rs` | Fail on the three acceptance cases above, 59.63 s with pins. |
| `python -m scripts.check_coverage` | Pass, 0.38 s after the pinned full run. |
| `git diff --check` and whitespace check of the new test file | Pass. |
| `python -m scripts.check_repository` | Pass, zero forbidden tracked artifacts, 0.34 s. |
| `python -m scripts.check_workflows` | Pass, zero workflow contract violations, 0.27 s. |
| `python -m scripts.requirements_input` | Pass, developer dependency declarations matched, 0.30 s. |
| `python -m build --no-isolation` | Pass, source distribution and wheel built, 21.26 s. |
| `python -m scripts.demo_model` | Pass, visit, rollback, billing and denial demonstration, 0.55 s. |
| `python -m pip_audit --requirement requirements.txt` | First sandboxed attempt could not upgrade its audit environment. Pass with network authorization, no known vulnerabilities reported, 56.30 s. |
| `python -m pip_audit --requirement requirements-dev.txt --disable-pip` | First sandboxed attempt could not reach PyPI. Pass with network authorization, no known vulnerabilities reported, 7.24 s. |

Both mypy runs confirmed the former `[unreachable]` error is absent with `warn_unreachable = true`. M4 moved high-contrast detection to a runtime probe for `ctypes.windll`, so mypy no longer evaluates a redundant fallback in a platform-pruned branch. The tested change keeps the quality rule enabled. The CI workflow review covered the Ubuntu quality job, Ubuntu and Windows unit matrix, package build, demonstration, dependency audits and CodeQL. GitHub-hosted job results and CodeQL were outside this local run.

### Tkinter cleanup warning

The full runs reproduced `RuntimeError: main thread is not in main loop` in `tkinter.Variable.__del__`, reported during the scheduling presenter test. Two diagnostic runs through the rest of the repository, using `--ignore=tests/independent/m4` solely to isolate the warning, also reproduced it. They each had 1,015 passes, seven skips and one warning in 36.65 s and 27.39 s respectively.

The allocation trace identified `status_var`, `conflict_var`, `meta_var` and `reason_var` from two production `ClinicalViewFrame` instances mounted directly by the existing standalone clinical-view unit test. An `asyncio_0` worker later collected these variables during a deep copy. This localizes the observed warning to the lifetime of those unit-test widgets, outside the independent M4 harness. The trace provides no evidence of a Tk call made directly by the scheduling presenter or of the warning occurring in the integrated desktop. [Standalone view test](../../../tests/unit/desktop/test_clinical_view.py#L261) · [Tk variable allocation](../../../src/clinic_management/desktop/views/clinical.py#L72)

### Remaining verification

Hosted authenticated workflows, integrated shared-shell and WSS behavior, and installed or two-workstation operation remain unverified. The tested revision has no integrated M1 shell. Seven PostgreSQL tests remained at their existing skips because the approved isolated database and fixture flags were unavailable. Backup restoration still requires M1's authorized isolated target and paired synthetic before-and-after evidence. No PostgreSQL test, hosted authentication flow or restore was performed for this verification.

### Files updated by M5

- [`test_s3_by_m5.py`](../../../tests/independent/m4/test_s3_by_m5.py) extends the patient-switch case to check every prescription field, the filter and the cleared corrections view.
- [`test_s3_reverification.py`](../../../tests/independent/m4/test_s3_reverification.py) adds four follow-up cases using the existing harness.
- [`m5-independent-m4.md`](m5-independent-m4.md) appends the second verification and preserves the initial findings.
