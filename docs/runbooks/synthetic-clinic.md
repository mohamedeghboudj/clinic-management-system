# Development clinic and Render startup

Use only the development Supabase project. Do not run fixture SQL as a migration, on a real clinic or during startup. Never create identities by inserting into auth.users.

1. Confirm the clinic foundation, outbox and session revocation migrations. The hosted history assigned 20261223225852 to the contents of 20261209104500_session_revocation.sql. Verify the tables, policies and grants before reconciling versions. Never replay both. Fresh targets apply each tracked migration once in order.
2. In the development SQL editor, run supabase/fixtures/desktop_demo.sql once. It aborts on an existing demo clinic. Confirm three staff slots, two doctors, a consultation room, seven opening periods and one 1,000 DZD service. No login or account is created. The clinic UUID is the cid constant in the file.
3. When approved, create three separate confirmed fictional users in Supabase Authentication. Keep credentials in the team vault. Never share a session. Copy supabase/fixtures/attach_demo_staff.sql into a private SQL editor and set uid and badge locally for one user per run. Use DEMO-1 for reception and DEMO-2 and DEMO-3 for separate doctors. Do not commit edited copies. Each run inserts one account, membership and role atomically. Repeated or conflicting bindings must fail.
4. Verify the clinic ID in the desktop selection. Check staff /me, denial in an unrelated clinic, booking and check-in, doctor A's consultation, doctor B and reception denial, the synthetic partial payment and sign-out. No reversal permission is granted by this fixture. Use a separately authorized fixture to verify financial corrections. If any required operation is denied, inspect policy and assignment before considering a grant.
5. Disable test access when done. Avoid deleting ledger records. Use only a separate disposable backup target for the destructive recovery drill.

## Start the connected API

Keep existing server-only secrets and the TLS CA on Render. Use the trusted adapter with the current working command until the module fix lands.

```sh
python -c 'from clinic_management.bootstrap.serve import main; main()' --behind-tls-proxy --host 0.0.0.0 --port "$PORT" --adapters clinic_management.bootstrap.visit
```

After the fix, python -m clinic_management.bootstrap.serve with the same arguments also imports the shared adapter type once. Verify the selected deployment is live, readiness returns OK and unauthenticated /api/v1/me returns a denial. Complete the authenticated checks above before claiming end-to-end availability. Restore the last healthy deploy on failure. Do not change the automatic deployment preference.
