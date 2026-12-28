# Synthetic clinic and Render startup

## Choose the target

| Project | Use | Keep out |
|---|---|---|
| clinic-management-dev | Render, Supabase Auth and persistent fictional visits | Race tests, fixture cleanup and restore rehearsals |
| clinic-management-test | Isolated PostgreSQL integration runs in Paris | Render configuration, real identities, personal data and development secrets |

The test project is disposable. It has no replication or failover connection to development.
Backups, recovery rehearsals and provider migration are separate work. Neither project is approved for patient data.

## Provision an empty development project once

1. Apply the [migrations](../../supabase/migrations/) in order. Check the migration history before applying anything. These two environments already have the four migrations below. Supabase assigned different timestamps when applying the same SQL through its management API. Verify the contents before reconciling versions with the CLI. Never replay an applied migration.
2. In Supabase Auth, create seven confirmed fictional users under `@clinic-demo.example.com` using the aliases below. Store passwords privately. The seed creates no login, changes no password and requires every user to be active.
3. Review the grants below and check that both the clinic and account tables are empty. Run [desktop_demo.sql](../../supabase/fixtures/desktop_demo.sql) as an administrator only on the development target. The transaction stops on a missing user or prior setup. For a rehearsal, replace the final `COMMIT;` with `ROLLBACK;`. Never run it during startup.
4. Immediately run [assert_demo.sql](../../supabase/tests/assert_demo.sql). It raises an exception on a mismatched starting state. Later demo activity will change these totals. Do not reseed to fix a changed total.
5. Select clinic `97e81931-9f5a-42c6-86b5-a19810f7039f` in the client. The clinic uses Africa/Algiers time and DZD. Use only the public Auth URL, publishable key and HTTPS API URL on desktops.

| Migration | Repository | Development | Test |
|---|---|---|---|
| clinic_foundation | 20261130211145 | 20261130211145 | 20261224150810 |
| outbox_publication | 20261130211329 | 20261130211329 | 20261224150817 |
| session_revocation | 20261209104500 | 20261223225852 | 20261224150822 |
| clinic_foreign_key_indexes | 20261224153615 | 20261224153615 | 20261224153509 |

## Expected access

| Alias | Role | Demo boundary |
|---|---|---|
| reception, cashier | SECRETARY | Both can register, book, bill and record payments. Neither can reverse or read clinical notes. |
| doctor1, doctor2 | DOCTOR | Assigned patients and visits only. Clinical read, write and prescriptions require assignment. |
| nurse | NURSE | Patient and schedule reads only |
| manager | MANAGER | Billing read, finance reporting and payment reversal |
| owner | OWNER | Billing read and finance reporting |

These grants describe authorization, independently of which screens are available. The existing model has five roles. Cashier and reception are separate accounts with identical permissions. Separate these permissions before any deployment requiring distinct duties. Do not use a manager account as a workaround.

The baseline includes 4 rooms, 10 services, 30 patients, 20 completed visits with final consultations, 20 appointments on the day after seeding, 10 fictional prescription items and 2 corrections. The 20 invoices total 20,000 DZD. Ten are paid, five have 600 DZD outstanding each and five are unpaid. The ledger holds 15 payments totaling 12,000 DZD. The 8,000 DZD remaining is intentional. Payment receipts are synthetic history with distinct digests. Their outbox entries are marked delivered to avoid publishing training events.

## Verify a staff session

1. Check readiness, then authenticate each alias via Supabase Auth. Verify `GET /api/v1/me` with its bearer token and `X-Clinic-ID`. Expect the role above and HTTP 403 with an unrelated clinic ID.
2. Use patients DEMO-P011 and DEMO-P012 for access checks. Their consultations belong to doctor1 and doctor2 respectively. Only the assigned doctor should see the corresponding note. Check the partial invoice balance with reception or cashier. Sign out after testing.
3. For a new visit, book a free slot, check in, record and finalize the assigned consultation, issue a 1,000 DZD invoice and record 400 DZD. A retry with the same key must leave 600 DZD outstanding and exactly one payment.
4. Disable test access when no longer needed. Preserve the audit and payment records.

## Isolated database tests

Follow the [connected platform runbook](connected-platform.md) on the test target only. Run [platform.sql](../../supabase/tests/platform.sql) and [payment_atomicity.sql](../../supabase/tests/payment_atomicity.sql) with a migration identity. Both roll back their changes. Use separate runtime, dispatch and test fixture connections over verified TLS. Never put a migration credential on Render or the desktop.

The connected visit uses a loopback test server, locally signed test tokens and the remote test database. For managed Auth, set `CLINIC_TEST_SUBJECTS` to two distinct unused disposable Auth UUIDs separated by a comma, doctor first. The fixture login then needs no Auth write privilege. The test removes its application accounts and leaves those subjects untouched for the provisioning administrator to clean up. With the variable unset it creates and deletes disposable users on a test database that permits this.

Set `ENVIRONMENT=test`, `CLINIC_TEST_CONNECTED_VISIT=1`, `CLINIC_TEST_BILLING_WORKFLOW=1` and the fresh `CLINIC_TEST_CLINIC` from the race fixture. Run `python -m pytest tests/integration -q -rs`. Confirm no database test skipped. Clean up the unique race fixture and remove temporary grants, logins and synthetic test identities. A passing loopback test does not validate a real password exchange on Render.

## Start the connected API

Keep existing server-only secrets and the TLS CA on Render. Use the trusted adapter with the current working command until the module fix lands.

```sh
python -c 'from clinic_management.bootstrap.serve import main; main()' --behind-tls-proxy --host 0.0.0.0 --port "$PORT" --adapters clinic_management.bootstrap.visit
```

After the fix, python -m clinic_management.bootstrap.serve with the same arguments also imports the shared adapter type once. Verify the selected deployment is live, readiness returns OK and unauthenticated /api/v1/me returns a denial. Complete the authenticated checks above before claiming end-to-end availability. Restore the last healthy deploy on failure. Do not change the automatic deployment preference.
