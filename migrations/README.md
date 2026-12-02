# Migrations

Remote schema migrations begin in Week 2 after the database/adapter ADR; desktops never migrate.

## Revision ownership

`0002_billing.sql` is the M5 billing revision. It depends on the shared foundation
revision owned by issue #40, which must create the `clinic_app` schema and the
clinic, patient, service, consultation, membership and command-receipt tables
with the composite keys referenced by this revision.

Apply this revision only through the approved isolated remote migration workflow.
Do not run it against a shared development or production database. The revision
creates invoice, invoice-line, invoice-counter, payment and payment-reversal
persistence plus the clinic-scoped indexes used by the billing repositories.
