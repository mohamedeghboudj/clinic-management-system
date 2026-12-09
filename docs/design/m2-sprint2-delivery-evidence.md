# Sprint 2 Delivery & Verification Evidence — M2: Identity and Patients

**Branch:** `feature/s2-identity-patients`  
**Base Commit:** `0f3362c` (PR #54)  
**Verified Code Commit:** `e0c3db0` + review-fix tests  
**Database Revision:** `20261209104500` (`revoked_session` added on top of `20261130211329`)  
**Synthetic Environment Aliases:**
- Hosted API: `https://clinic-management-system-a5zx.onrender.com/api/v1`
- Hosted Supabase Auth: `https://omkjoxfboatmkudybpvm.supabase.co` (publishable key only; no secrets committed)

## 1. Implemented Components

- `src/clinic_management/infrastructure/identity/jwt.py`: HS256 JWT signature, issuer, audience, expiry, `nbf`, `sub`, `session_id`, and `auth_version` verification.
- `src/clinic_management/infrastructure/identity/supabase.py`: `SupabaseIdentityProvider` (`authenticate`, `resolve_principal`, `revoke`) and `UrllibSupabaseAuthClient`.
- `src/clinic_management/infrastructure/persistence/access.py`: `PostgresAccessRepository` for `membership`, `membership_role`, `role_grant`, and `grant_field`.
- `src/clinic_management/infrastructure/persistence/people.py`: `PostgresPersonRepository`, `PostgresPatientRepository` (cursor-bounded search + sequential patient number allocation), and `PostgresStaffRepository`.
- `src/clinic_management/application/people/service.py`: `PatientService` implementing `PatientWorkflow` (`me`, `register`, `search`) with idempotent replay, atomic Person+Patient creation, audit/outbox staging, and field masking.
- `src/clinic_management/api/people.py`: `PatientHTTP` and `patient_routes` exposing `GET /api/v1/me`, `POST /api/v1/patients`, and `GET /api/v1/patients`.
- `src/clinic_management/desktop/clients/auth.py` & `src/clinic_management/desktop/presenters/auth.py`: `SupabaseAuthClient` and `AuthPresenter` for staff sign-in, in-memory token handling, session recovery, and sign-out.
- `src/clinic_management/desktop/clients/patients.py` & `src/clinic_management/desktop/presenters/patients.py`: `PatientApiClient` and `PatientPresenter` for validation feedback, duplicate candidate surfacing, registration, paginated search, and patient UUID selection.

## 2. Verification Commands and Observed Results

| Check | Command | Observed Result |
|---|---|---|
| Hosted platform readiness | `python -m scripts.check_hosted_platform` | Passed (`Readiness OK. Anonymous staff HTTP and WebSocket requests both returned 401.`) |
| Test suite + branch coverage | `python -m pytest --cov --cov-report=json -q` | `836 passed, 1 skipped` (`96.55%` total coverage; 1 skipped is `tests/integration/test_platform_postgres.py:169` requiring isolated remote race fixture) |
| Per-module coverage | `python -m scripts.check_coverage` | Passed (0 modules below 80%) |
| Formatting | `python -m ruff format --check src tests scripts` | Passed (224 files formatted) |
| Linting | `python -m ruff check src tests scripts` | Passed (0 errors) |
| Type checking | `python -m mypy` | Passed (`Success: no issues found in 220 source files`) |
| Dependency audit | `python -m pip_audit --requirement requirements-dev.txt --disable-pip` | `filelock 4.2.6` (30 CVEs fixed in `4.3.0`; PR #57 not yet merged into `main`) |
| Architecture & docstrings | `python -m scripts.check_source` | Passed (`0 violation(s)`) |
| Repository hygiene | `python -m scripts.check_repository` | Passed (`Forbidden tracked artifacts: 0`) |
| Workflow contracts | `python -m scripts.check_workflows` | Passed (`0 violation(s)`) |
| Secret scanning | `python -m scripts.check_secrets` | Passed (`0 candidate(s)`) |
| Duplicate code | `python -m pylint src tests scripts` | Passed (`10.00/10`) |
| Dependency hygiene | `python -m deptry .` | Passed (`No dependency issues found`) |
| Foundation/visit demo | `python -m scripts.demo_model` | Passed |

## 3. Authorized and Denied Scenarios Verified

- **Authorized:** Active account + active clinic membership + valid HS256 JWT resolves `Principal`; `SECRETARY` registers `Person` + `Patient` atomically and replays idempotently; `SECRETARY` and `DOCTOR` search patients with `phone` visible; `AuthPresenter` recovers expired sessions via refresh token.
- **Denied:** Expired/invalid/tampered/wrong-issuer/wrong-audience JWTs return 401; disabled accounts, inactive memberships, `auth_version` mismatches, and revoked sessions are rejected; cross-clinic `X-Clinic-ID` returns 403; `DOCTOR` attempting `POST /api/v1/patients` returns 403; billing staff (`MANAGER`) searching patients sees masked `phone=None`; idempotency key reuse with changed payload returns 409; unknown JSON fields return 422.

## 4. Remaining Team Dependencies

- **M3:** Independent testing against the composed service and isolated remote database.
- **M4:** Review of clinical assignment (`CLINICAL_READ` / `ASSIGNED`) and scheduling handoff (`select_patient`).
- **M5:** Review of billing permissions (`BILLING_READ`, `PAYMENT_RECORD`) and patient field masking.
- **Hosted accounts:** Provisioning of invited synthetic staff accounts in Supabase Auth + `clinic_app.account`/`membership` for live end-to-end hosted testing.
