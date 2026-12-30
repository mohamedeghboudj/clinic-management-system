# Desktop verification and recovery

## Before distributing a build

1. Identify the source revision and matching API, Supabase migrations, desktop hash and last verified package. Record the target recovery point and time agreed by the product owner. Use only synthetic staff and patient data. Never include credentials, clinical notes or raw response bodies in evidence.
2. Verify the API listener loads the visit adapter. Test readiness, staff sign-in, forbidden clinic, revoked session and two distinct authorized subscriptions. Verify the configured issuer and the intended staff roles through the API.
3. Use the same Windows package for S1–S8. Keep a copy of the last accepted package and its checksum. Follow [the desktop checklist](../../packaging/README.md).
4. Test disconnection while reading. Restore the network and wait for one authorized refresh. After retry exhaustion sign in again. Treat a lost write acknowledgment as unresolved. Look up the original receipt before any replay. If the original intent cannot be identified after a restart, stop and reconcile with an authorized ledger operator.

## Isolated restore only

- Obtain an approved synthetic backup and a different disposable remote target. Record both project references privately. Check the destination on the provider dashboard and again on the connection. Stop if either identity is uncertain, if the targets match or if the source contains real records.
- Record UTC backup time, latest committed synthetic transaction time and expected counts. Isolate API traffic, event consumers, outbound notifications and scheduled jobs. Use the provider's restore-to-separate-project procedure. Never select restore on the shared source.
- Record restore start and service-ready times. Verify migration history once, including the session revocation tables. Verify tenant policies, API and dispatcher grants, staff associations and account invalidation. Do not copy real Auth credentials.
- Bind a separate test API to the restored destination. Keep external publication disabled. Compare opening periods, bookings, clinician assignments, original finalized entry, amendments in order, prescriptions and links. Recheck secretary and unassigned-doctor denials.
- For the reference invoice compare immutable lines, allocations, receipt, audit, payment and outbox counts. The 1,000 DZD snapshot must retain one 400 DZD payment and 600 DZD outstanding. Verify bounded reversals on a separate invoice. Replay one identical synthetic key and payload. Counts and amounts must not change. Compare the latest committed outbox cursor and pending events before enabling an isolated consumer.
- Record elapsed restore time and gap between backup and last recovered transaction. Reconcile every difference. Keep the candidate on hold for any unreconciled transaction, failed denial, missing backup evidence or missing reviewer sign-off. Record only aggregate verdicts. Remove isolated access and retain or dispose of the target under the agreed test policy.

## Rollback

Stop distribution. Sign out and close the desktop. Verify the previous archive hash and API compatibility before restoring its entire directory. Discard incompatible preferences if necessary. Restore the previous healthy API deployment only after confirming schema compatibility. Keep committed payments and the outbox intact. Use a reviewed forward migration for schema repairs. Repeat readiness, staff access, revocation, reconciliation and reconnect checks. Record the decision and remaining issues in #48.
