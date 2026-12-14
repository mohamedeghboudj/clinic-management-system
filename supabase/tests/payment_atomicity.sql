-- Synthetic cross-table integration checks. The outer transaction always rolls back.
BEGIN;
SET LOCAL search_path=clinic_app,pg_catalog;
DO $test$
DECLARE tenant uuid:=gen_random_uuid(); actor uuid:=gen_random_uuid(); human uuid:=gen_random_uuid();
    subject uuid:=gen_random_uuid(); bill uuid:=gen_random_uuid(); pay uuid:=gen_random_uuid();
    cmd uuid:=gen_random_uuid(); evt uuid:=gen_random_uuid(); corr uuid:=gen_random_uuid();
    due numeric; n integer;
BEGIN
    INSERT INTO auth.users(id) VALUES(actor);
    INSERT INTO clinic(id,name,timezone,currency,active) VALUES(tenant,'Fixture','UTC','DZD',true);
    INSERT INTO person(id,given_name,family_name) VALUES(human,'Synthetic','Fixture');
    INSERT INTO account(id,person_id,username,enabled,auth_version)
        VALUES(actor,human,actor::text,true,1);
    INSERT INTO patient(clinic_id,id,person_id,patient_number) VALUES(tenant,subject,human,'test');
    INSERT INTO membership(clinic_id,id,account_id,active) VALUES(tenant,gen_random_uuid(),actor,true);
    INSERT INTO invoice(clinic_id,id,patient_id,currency,status) VALUES(tenant,bill,subject,'DZD','ISSUED');
    INSERT INTO invoice_line(clinic_id,id,invoice_id,position,description,quantity,unit_price,discount_amount,tax_rate)
        VALUES(tenant,gen_random_uuid(),bill,0,'Synthetic visit',1,1000,0,0);
    -- A deferred FK permits the receipt to be staged after the ledger write.
    FOR n IN 1..2 LOOP
        BEGIN
            INSERT INTO payment(clinic_id,id,invoice_id,amount,method,received_at,received_by,idempotency_key)
                VALUES(tenant,pay,bill,400,'CASH',now(),actor,cmd);
            INSERT INTO command_receipt VALUES(tenant,actor,cmd,'BillingWorkflow.pay',
                decode(repeat('ab',32),'hex'),'payment',pay,1,now());
            INSERT INTO audit_entry(clinic_id,id,actor_id,action,resource_type,outcome,occurred_at,correlation_id)
                VALUES(tenant,evt,actor,'PAYMENT_RECORDED','payment','SUCCESS',now(),corr);
            INSERT INTO outbox_event(clinic_id,id,event_type,entity_id,entity_version,actor_id,occurred_at,correlation_id)
                VALUES(tenant,evt,'PAYMENT_RECORDED',pay,1,actor,now(),corr);
            SET CONSTRAINTS ALL IMMEDIATE;
            IF n=1 THEN RAISE EXCEPTION 'simulate failure' USING ERRCODE='ZX001'; END IF;
        EXCEPTION WHEN SQLSTATE 'ZX001' THEN NULL;
        END;
    END LOOP;
    SELECT (SELECT sum(unit_price*quantity) FROM invoice_line WHERE clinic_id=tenant AND invoice_id=bill)
         - (SELECT sum(amount) FROM payment WHERE clinic_id=tenant AND invoice_id=bill) INTO due;
    IF due IS DISTINCT FROM 600 OR (SELECT count(*) FROM command_receipt WHERE clinic_id=tenant)<>1
        OR (SELECT count(*) FROM audit_entry WHERE clinic_id=tenant)<>1
        OR (SELECT count(*) FROM outbox_event WHERE clinic_id=tenant AND delivered_at IS NULL)<>1
    THEN RAISE EXCEPTION 'Atomic visit fixture failed'; END IF;
END
$test$;
ROLLBACK;
