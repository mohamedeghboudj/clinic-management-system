# Sprint 2 Implementation Notes — M2: Identity and Patients

**Branch:** `feature/s2-identity-patients`  
**Issues:** #41, #42  
**Base Commit:** `0f3362c` (PR #54 — PostgreSQL platform, connected API, and desktop synchronization)  
**Database Revision:** `20261130211329`

## 1. Scope and Boundaries

M2 implements identity verification, clinic-scoped principal and membership resolution, people/patient/staff persistence, `PatientWorkflow`, HTTP handlers (`/api/v1/me`, `/api/v1/patients`), and desktop authentication + patient registration/selection flows on top of M1's transaction and transport platform.

M2 does not recreate or alter M1's `Database`, `PostgresTransactions`, `PlatformHTTP`, `ConnectedGateway`, or `VisitClient`.

## 2. Hosted Identity Architecture

- **Desktop authentication:** Staff sign-in, token refresh, and sign-out use Supabase Auth (`/auth/v1/token`, `/auth/v1/logout`) with the public `SUPABASE_URL` and `SUPABASE_PUBLISHABLE_KEY`.
- **Backend token verification:** `SupabaseIdentityProvider` implements `IdentityProvider` (`authenticate`, `resolve_principal`, `revoke`) and `Resolver` (`resolve_principal`).
  - `resolve_principal(access_token, *, clinic_id, at)` verifies the JWT signature (ES256 via JWKS or HS256 using `signing_key`), `iss` (`TOKEN_ISSUER`), `aud` (`TOKEN_AUDIENCE`), `exp` (not expired at `at`), `nbf` (if present), `iat` (when present), and `sub` (UUID account ID).
  - After cryptographic verification, the backend queries `clinic_app.revoked_session`, `clinic_app.account`, `clinic_app.account_invalidation`, `clinic_app.membership`, and `clinic_app.membership_role` inside a clinic-scoped database session (`db.session(clinic_id)`).
  - It rejects disabled accounts (`enabled = false`), missing or inactive memberships (`active = false`), revoked sessions (tracked by `session_id` in `clinic_app.revoked_session`), account-wide invalidations (`clinic_app.account_invalidation.invalidated_before` compared against the verified JWT `iat` claim for standard hosted tokens that omit `auth_version`, plus `auth_version` mismatch when `auth_version` is present), and cross-clinic requests.
  - Client-supplied roles, permissions, or principals are never trusted.

## 3. Memberships, Roles, and Permission Grants

- **Tables owned/mapped by M2:** `person`, `patient`, `staff`, `doctor`, `account`, `membership`, `membership_role`, `staff_role`, `permission`, `role_grant`, `grant_field`.
- **Schema status:** All 31 tables and RLS policies exist at migration revision `20261130211329`. No duplicate schema migrations are needed.
- **Grant resolution:** `PostgresAccessRepository` loads `RoleGrant` rules from `clinic_app.role_grant` joined with `clinic_app.grant_field` for the selected `clinic_id` and constructs `AccessPolicy(grants=...)`.
- **Pending team decisions:** Default production role-permission matrices remain subject to team sign-off (see `docs/permissions.md`). Synthetic test fixtures provide explicit deterministic grants for two clinics, an assigned doctor, a secretary, and billing-capable staff.

## 4. People and Patient Repositories

- `PostgresPersonRepository`, `PostgresPatientRepository`, and `PostgresStaffRepository` operate strictly on M1's supplied `Session` connection and never open independent transactions.
- **Clinic scoping:** Every query filters by `clinic_id`, reinforced by PostgreSQL RLS (`clinic.tenant`). `PersonRepository.get(clinic_id, person_id)` only returns a `Person` linked to a `patient` or `staff` in `clinic_id`.
- **Person update boundary:** Shared `clinic_app.person` editing is deferred in Sprint 2 (`clinic_runtime` has `SELECT` and `INSERT` only). `PostgresPersonRepository.save()` raises `PermissionDeniedError(code="OPERATION_UNSUPPORTED", message_key="person.update.deferred")` without issuing an `UPDATE`.
- **Optimistic concurrency:** `save(..., expected_version=...)` checks `version = expected_version` and increments `version = version + 1`, raising `ConcurrencyError` on stale version and `NotFoundError` when the row is absent.
- **Patient search:** Keyset/cursor-bounded pagination (`ORDER BY patient_number ASC, id ASC`, default limit 25, max 100) using base64url-encoded opaque cursors bound to `(clinic_id, query)`.

## 5. Patient Workflow and API Endpoints

- `PatientService` implements `PatientWorkflow` (`me`, `register`, `search`).
- `GET /api/v1/me`: Returns the server-verified `Principal` JSON projection.
- `POST /api/v1/patients`: Validates input, authorizes `Permission.PATIENT_WRITE`, acquires `tx.receipts.lock_and_find(...)` with `command_digest`, atomically creates `Person` + `Patient` with a clinic-unique `patient_number`, stages `AuditEntry` + `DomainEvent`, saves the `CommandReceipt`, and commits once.
- `GET /api/v1/patients`: Authorizes `Permission.PATIENT_READ`, applies `AccessPolicy.allowed_fields(...)` field masking (e.g., masking `phone` when unauthorized), and returns `Page[PatientSummary]`.

## 6. Desktop Flows

- `SupabaseAuthClient`: Handles staff sign-in, token refresh, and sign-out against Supabase Auth over HTTPS.
- `AuthPresenter`: Coordinates sign-in state, in-memory token storage, expired-session recovery, and sign-out.
- `PatientPresenter`: Coordinates patient registration (including duplicate candidate detection/manual selection), bounded paginated search, and patient UUID selection for scheduling.
