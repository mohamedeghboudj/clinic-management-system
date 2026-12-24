-- Run against the isolated development database using a migration/test identity.
-- All fixtures and role changes are transaction-local.
BEGIN;
SET LOCAL search_path = clinic_app, pg_catalog;
DO $test$
BEGIN
    ASSERT (SELECT count(*) = 33 FROM information_schema.tables
            WHERE table_schema = 'clinic_app' AND table_type = 'BASE TABLE');
    ASSERT (SELECT count(*) = 2 FROM pg_class
            WHERE relnamespace = 'clinic_app'::regnamespace AND relrowsecurity
            AND relname IN ('revoked_session','account_invalidation'));
    ASSERT NOT has_table_privilege('anon','revoked_session','SELECT');
    ASSERT NOT has_table_privilege('authenticated','account_invalidation','SELECT');
    ASSERT NOT has_schema_privilege('anon','clinic_app','USAGE');
    ASSERT NOT has_schema_privilege('authenticated','clinic_app','USAGE');
    ASSERT NOT has_table_privilege('clinic_runtime','audit_entry','UPDATE');
    ASSERT NOT has_table_privilege('clinic_runtime','payment','DELETE');
    ASSERT NOT has_table_privilege('clinic_runtime','outbox_event','UPDATE');
END
$test$;
SELECT set_config('clinic.tenant', gen_random_uuid()::text, true);
INSERT INTO clinic (id,name,timezone,currency,active)
VALUES (selected_clinic(),'Synthetic A','UTC','DZD',true),
       (gen_random_uuid(),'Synthetic B','UTC','DZD',true);
GRANT clinic_runtime TO CURRENT_USER;
SET LOCAL ROLE clinic_runtime;
DO $test$
BEGIN
    IF (SELECT count(*) <> 1 FROM clinic) THEN RAISE EXCEPTION 'Tenant read failed'; END IF;
    BEGIN
        INSERT INTO invoice_counter VALUES (gen_random_uuid(), 2026, 1);
        RAISE EXCEPTION 'Foreign clinic write succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        INSERT INTO invoice_counter VALUES (selected_clinic(), 2026, 1);
        INSERT INTO audit_entry (clinic_id,id,action,resource_type,outcome,occurred_at,correlation_id)
            VALUES (selected_clinic(),gen_random_uuid(),'SMOKE','TEST','OK',now(),gen_random_uuid());
        RAISE EXCEPTION 'simulate rollback' USING ERRCODE='ZX001';
    EXCEPTION WHEN SQLSTATE 'ZX001' THEN NULL;
    END;
    IF EXISTS (SELECT FROM invoice_counter) OR EXISTS (SELECT FROM audit_entry)
    THEN RAISE EXCEPTION 'Rollback failed'; END IF;
END
$test$;
ROLLBACK;
