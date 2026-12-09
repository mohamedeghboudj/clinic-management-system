-- Remove only the isolated synthetic run identified by clinic.fixture.
BEGIN;
SET LOCAL search_path = clinic_app, pg_catalog;
DO $fixture$
DECLARE tenant uuid:=current_setting('clinic.fixture')::uuid; actor uuid; human uuid;
BEGIN
    SELECT a.id,a.person_id INTO STRICT actor,human FROM account a
        JOIN membership m ON m.account_id=a.id
        JOIN clinic c ON c.id=m.clinic_id WHERE c.id=tenant AND c.name='platform-test-'||tenant
        AND a.username='platform-test-'||tenant;
    DELETE FROM outbox_event WHERE clinic_id=tenant;
    DELETE FROM audit_entry WHERE clinic_id=tenant;
    DELETE FROM payment_reversal WHERE clinic_id=tenant;
    DELETE FROM payment WHERE clinic_id=tenant;
    DELETE FROM command_receipt WHERE clinic_id=tenant;
    DELETE FROM invoice_line WHERE clinic_id=tenant;
    DELETE FROM invoice WHERE clinic_id=tenant;
    DELETE FROM patient WHERE clinic_id=tenant;
    DELETE FROM membership WHERE clinic_id=tenant;
    DELETE FROM account WHERE id=actor;
    DELETE FROM auth.users WHERE id=actor;
    DELETE FROM person WHERE id=human;
    DELETE FROM clinic WHERE id=tenant;
END
$fixture$;
COMMIT;
