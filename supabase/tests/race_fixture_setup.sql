-- Set the session variable clinic.fixture to a fresh UUID before this transaction.
BEGIN;
SET LOCAL search_path = clinic_app, pg_catalog;
DO $fixture$
DECLARE tenant uuid:=current_setting('clinic.fixture')::uuid; actor uuid:=gen_random_uuid();
    human uuid:=gen_random_uuid(); patient_id uuid:=gen_random_uuid(); bill uuid:=gen_random_uuid();
BEGIN
    INSERT INTO clinic(id,name,timezone,currency,active)
        VALUES(tenant,'platform-test-'||tenant,'UTC','DZD',true);
    INSERT INTO auth.users(id) VALUES(actor);
    INSERT INTO person(id,given_name,family_name) VALUES(human,'Synthetic','Platform');
    INSERT INTO account(id,person_id,username,enabled,auth_version)
        VALUES(actor,human,'platform-test-'||tenant,true,1);
    INSERT INTO membership(clinic_id,id,account_id,active) VALUES(tenant,gen_random_uuid(),actor,true);
    INSERT INTO patient(clinic_id,id,person_id,patient_number) VALUES(tenant,patient_id,human,'fixture');
    INSERT INTO invoice(clinic_id,id,patient_id,currency,status,number,issued_at,due_on)
        VALUES(tenant,bill,patient_id,'DZD','ISSUED','fixture-'||bill,now(),CURRENT_DATE+1);
    INSERT INTO invoice_line(clinic_id,id,invoice_id,position,description,quantity,unit_price,discount_amount,tax_rate)
        VALUES(tenant,gen_random_uuid(),bill,0,'Synthetic visit',1,1000,0,0);
END
$fixture$;
COMMIT;
