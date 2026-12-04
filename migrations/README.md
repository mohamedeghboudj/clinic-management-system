# Migrations

Remote schema migrations begin in Week 2 after the database/adapter ADR; desktops never migrate.

## Authoritative Sprint 2 migration head

M1 owns the Supabase migration workflow and the current Sprint 2 schema head:

- `supabase/migrations/20261130211145_clinic_foundation.sql`
- `supabase/migrations/20261130211329_outbox_publication.sql`

The foundation revision already creates the clinic-scoped `invoice`,
`invoice_line`, `invoice_counter`, `payment` and `payment_reversal` tables,
including their foreign keys, constraints, indexes, roles and RLS policies.
The publication revision adds the durable outbox publication cursor.

The former local `0002_billing.sql` draft was retired because it duplicated the
M1-owned billing tables. Apply only the ordered Supabase migrations against an
approved isolated synthetic target. Never apply the old draft or the design SQL
against shared development or production databases.
