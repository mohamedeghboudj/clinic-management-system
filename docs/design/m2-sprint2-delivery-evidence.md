# Sprint 2 Delivery & Verification Evidence — M2: Identity and Patients

**Branch:** `feature/s2-identity-patients`  
**Base Commit:** `13e9cee` (merged `origin/main` into `feature/s2-identity-patients`)  
**Database Revision:** `20261209104500` (`revoked_session` and `account_invalidation` added on top of `20261130211329`)  
**Synthetic Environment Aliases:**
- Hosted API: `https://clinic-management-system-a5zx.onrender.com/api/v1`
- Hosted Supabase Auth: `https://omkjoxfboatmkudybpvm.supabase.co` (publishable key only; no secrets committed)

## 1. Implemented Components

- `src/clinic_management/infrastructure/identity/jwt.py`: ES256/JWKS verification (bounded cache, key rotation, fail-closed on JWKS outage/unknown `kid`) and HS256 JWT verification for `iss`, `aud`, `exp`, `nbf`, `iat`, `sub`, `session_id`, and optional `auth_version`.
- `src/clinic_management/infrastructure/identity/supabase.py`: `SupabaseIdentityProvider` (`authenticate`, `resolve_principal`, `revoke`, `revoke_account`) and `UrllibSupabaseAuthClient`. Account-wide invalidation enforces both `auth_version` (when present) and `clinic_app.account_invalidation.invalidated_before` against the verified `iat` claim for hosted tokens that omit `auth_version`.
- `src/clinic_management/infrastructure/persistence/access.py`: `PostgresAccessRepository` for `membership`, `membership_role`, `role_grant`, and `grant_field`.
- `src/clinic_management/infrastructure/persistence/people.py`: `PostgresPersonRepository`, `PostgresPatientRepository` (cursor-bounded search + sequential patient number allocation), and `PostgresStaffRepository`.
- `src/clinic_management/application/people/service.py`: `PatientService` implementing `PatientWorkflow` (`me`, `register`, `search`) with idempotent replay, atomic Person+Patient creation, audit/outbox staging, and field masking.
- `src/clinic_management/api/people.py`: `PatientHTTP` and `patient_routes` exposing `GET /api/v1/me`, `POST /api/v1/patients`, and `GET /api/v1/patients`.
- `src/clinic_management/desktop/clients/auth.py` & `src/clinic_management/desktop/presenters/auth.py`: `SupabaseAuthClient` and `AuthPresenter` for staff sign-in, in-memory token handling, session recovery, and sign-out.
- `src/clinic_management/desktop/clients/patients.py` & `src/clinic_management/desktop/presenters/patients.py`: `PatientApiClient` and `PatientPresenter` for validation feedback, duplicate candidate surfacing, registration, paginated search, and patient UUID selection.

## 2. Verification Commands and Observed Results

| Check | Command | Observed Result |
|---|---|---|
| Clean hashed install | `python -m pip install --require-hashes -r requirements-dev.txt` | Passed in fresh Python 3.14.11 Conda prefix (`../clinic-pr59-clean`) with `pip==26.2.2`, `setuptools==84.2.1`, `PyJWT[crypto]==2.15.1` |
| Hosted platform baseline | `python -m scripts.check_hosted_platform` | Readiness passed on December 16. Anonymous HTTP and WebSocket requests returned 401. Authenticated hosted verification is pending. |
| Test suite + branch coverage | `python -m pytest --cov --cov-report=term-missing --cov-report=json` | Simulated/unit & loopback suite passed (`837 passed, 1 skipped` — `tests/integration/test_platform_postgres.py` requires isolated remote race fixture) |
| Per-module coverage | `python -m scripts.check_coverage` | Passed (0 modules below 80%) |
| Formatting | `python -m ruff format --check src tests scripts` | Passed |
| Linting | `python -m ruff check src tests scripts` | Passed (0 errors) |
| Type checking | `python -m mypy` | Passed (`Success: no issues found in 220 source files`) |
| Dependency audit | `python -m pip_audit --requirement requirements-dev.txt --disable-pip` | Passed (`filelock 4.3.0`, `PyYAML 6.0.4`, `ruff 0.17.6`, `pylint 4.1.4`) |
| Architecture & docstrings | `python -m scripts.check_source` | Passed (`0 violation(s)`) |
| Repository hygiene | `python -m scripts.check_repository` | Passed (`Forbidden tracked artifacts: 0`) |
| Workflow contracts | `python -m scripts.check_workflows` | Passed (`0 violation(s)`) |
| Secret scanning | `python -m scripts.check_secrets` | Passed (`0 candidate(s)`) |
| Duplicate code | `python -m pylint src tests scripts` | Passed (`10.00/10`) |
| Dependency hygiene | `python -m deptry .` | Passed (`No dependency issues found`) |
| Foundation/visit demo | `python -m scripts.demo_model` | Passed |

## 3. Authorized and Denied Scenarios Verified

- **Authorized (simulated/unit & loopback):** Active account + active clinic membership + valid ES256/JWKS or HS256 JWT resolves `Principal`; `SECRETARY` registers `Person` + `Patient` atomically and replays idempotently; `SECRETARY` and `DOCTOR` search patients with `phone` visible; `AuthPresenter` recovers expired sessions via refresh token; newly issued hosted tokens (`iat > invalidated_before`) succeed after account-wide reset; unrelated active session stays valid after single-session revoke.
- **Denied (simulated/unit & loopback):** Expired/invalid/tampered/wrong-issuer/wrong-audience/unknown-`kid` JWTs and JWKS outages fail closed; disabled accounts, inactive memberships, stale `auth_version` claims, pre-reset hosted tokens (`iat <= invalidated_before`), and revoked sessions (`session_id`) are rejected across fresh provider instances; cross-clinic `X-Clinic-ID` returns 403; `DOCTOR` attempting `POST /api/v1/patients` returns 403; billing staff (`MANAGER`) searching patients sees masked `phone=None`; idempotency key reuse with changed payload returns 409; unknown JSON fields return 422.
- **Hosted deployment status:** `Pending` — authenticated `GET /api/v1/me` (200 with clinic/roles and `Cache-Control: no-store`, plus 403 on unauthorized clinic) requires the integration owner to deploy the composed PR #59 adapters to `https://clinic-management-system-a5zx.onrender.com`, apply `20261209104500_session_revocation.sql`, and supply the invited synthetic staff account credentials.

## 4. Hosted acceptance

Run `python -m scripts.check_hosted_identity` from the repository root after
the composed service and migration are deployed. Use a synthetic staff account.
Enter the clinic UUID and expected role, then supply a short-lived access token
at the hidden prompt. The tool only contacts the fixed development host. It
checks anonymous denial, authenticated identity, the no-store response policy
and a 403 for an unrelated clinic. Record the tested revision and outcomes only.
The loopback test covers these identity assertions independently of deployment.

## 5. Remaining Team Dependencies

- **M3:** Independent testing against the composed service and isolated remote database.
- **M4:** Review of clinical assignment (`CLINICAL_READ` / `ASSIGNED`) and scheduling handoff (`select_patient`).
- **M5:** Review of billing permissions (`BILLING_READ`, `PAYMENT_RECORD`) and patient field masking.
- **Hosted accounts:** Provisioning of invited synthetic staff accounts in Supabase Auth + `clinic_app.account`/`membership` for live end-to-end hosted testing.
