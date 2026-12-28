# Desktop visit and payment references

Use `ReferenceClient(host.session.client)` from `clinic_management.desktop.clients.references`. Run its coroutines through the host job queue. The existing HTTPS session supplies the bearer token and active clinic. The server resolves the account and membership for each request. All reads are under `/api/v1` with `Cache-Control: no-store` on successful responses.

## Treating clinician

Call `await client.require_visit(patient_id=p, appointment_id=a, consultation_id=c)` before rendering an existing visit or performing a clinical write. The helper calls `GET /appointments/{appointment_id}/context`. The API checks the active staff and doctor assignment and clinical read grant in that clinic. The result contains the appointment ID, patient ID, status and current consultation ID or null.

For a new draft, pass `consultation_id=None` immediately before the start command. This requires a checked-in appointment with no consultation. For an existing record, pass its exact ID. The helper returns None on success. A mismatch raises ValidationError. A missing or inaccessible appointment returns HTTP 404. Discard late callbacks after a session or selection change. Clear stale clinical fields and block actions if validation fails. Never infer the patient from the currently selected row alone. The existing server command checks remain authoritative.

## Separate billing workstation

Given an authorized finalized consultation reference, call `await client.billable(consultation_id)`. The API checks billing write access and final status through `GET /consultations/{consultation_id}/billing-context`. The returned VisitReference carries patient, appointment and consultation UUIDs. No note, prescription, service choice or price travels in this response. Obtain distinct service IDs from the approved billing workflow and submit them to the existing draft command. The server verifies the visit and determines the prices. No automatic selection is shared between users.

## Reopening an invoice

Call `await client.payments(invoice_id)` on open, refresh and after recovery. The GET route shares the existing payment POST path, `/invoices/{invoice_id}/payments`. It requires billing read access. An invoice without payments returns an empty page. Missing and inaccessible references both return HTTP 404.

- PaymentPage contains invoice_id, version, can_issue, can_record, can_reverse, items and next_after. The wire currency is DZD. Action flags reflect the current grants. The panel must also check invoice state and pending commands.
- Each PaymentReference contains payment_id, amount, remaining, method and received_at. Amounts are fixed two-decimal strings on the wire and Decimal in Python. Remaining is the amount still reversible on that payment. It differs from the amount owed on the invoice.
- Rows are ordered by payment UUID, up to 50 per page. Request the next page with `await client.payments(invoice_id, after=page.next_after)` only while the cursor is present. Recheck the invoice version on each page. If versions differ, discard the mixed result and reload from the beginning. Never use a partial page as evidence that an earlier payment failed.
- Allow reversal only for an authorized actor, a selected payment on this invoice and a positive amount within its remaining limit. Send the current invoice version and a fresh key for a new reversal. Refresh on conflict. Never replay an uncertain command with a new key.
- The ledger is a read model for authorized reconciliation. It does not include command keys, user credentials, card data or free-text reasons. Original-key recovery remains actor-scoped. If evidence is ambiguous, keep new payments blocked until the activity is reconciled.

## Verification

Run `python -m pytest -q tests/unit/bootstrap/test_references.py tests/unit/bootstrap/test_visit.py` in the project environment. The loopback checks use synthetic actors and exercise the real HTTP and desktop client contracts. See [isolated database setup](synthetic-clinic.md) for the opt-in connected visit. Keep the existing Render command with the visit adapters. No schema change or additional database privilege is needed.
