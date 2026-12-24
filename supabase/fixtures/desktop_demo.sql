-- One-time seed for an empty development database. Requires seven confirmed demo users.
-- Run manually as the project administrator after migrations, never at API startup.
BEGIN;
SET LOCAL search_path = clinic_app, pg_catalog;
DO $demo$
DECLARE
    cid constant uuid := '97e81931-9f5a-42c6-86b5-a19810f7039f';
    aliases constant text[] := ARRAY['reception','doctor1','doctor2','owner','manager','nurse','cashier'];
    roles constant text[] := ARRAY['SECRETARY','DOCTOR','DOCTOR','OWNER','MANAGER','NURSE','SECRETARY'];
    rooms uuid[] := ARRAY[]::uuid[];
    doctors uuid[] := ARRAY[]::uuid[];
    patients uuid[] := ARRAY[]::uuid[];
    uid uuid;
    pid uuid;
    sid uuid;
    mid uuid;
    cashier uuid;
    visit_service uuid := gen_random_uuid();
    slot timestamptz;
    appt uuid;
    consult uuid;
    entry uuid;
    rx uuid;
    bill uuid;
    pay uuid;
    cmd uuid;
    corr uuid;
    clinician uuid;
    stamp timestamptz;
    issue_year integer;
    day_here date := (now() AT TIME ZONE 'Africa/Algiers')::date;
BEGIN
    IF EXISTS (SELECT FROM clinic) OR EXISTS (SELECT FROM account) THEN
        RAISE EXCEPTION 'Demo requires an empty clinic database. Do not overwrite existing data.';
    END IF;
    INSERT INTO clinic(id,name,timezone,currency,active)
    VALUES(cid,'Sprint 3 Synthetic Clinic','Africa/Algiers','DZD',true);
    INSERT INTO opening_period SELECT cid,n,'08:00'::time,'18:00'::time FROM generate_series(0,6) n;
    INSERT INTO staff_role SELECT DISTINCT unnest(roles) ON CONFLICT DO NOTHING;
    INSERT INTO permission SELECT unnest(ARRAY[
        'PATIENT_READ','PATIENT_WRITE','APPOINTMENT_READ','APPOINTMENT_WRITE',
        'BILLING_READ','BILLING_WRITE','PAYMENT_RECORD','PAYMENT_REVERSE','FINANCE_REPORT',
        'CLINICAL_READ','CLINICAL_WRITE','PRESCRIBE'
    ]) ON CONFLICT DO NOTHING;
    INSERT INTO role_grant(clinic_id,role,permission,scope)
    SELECT cid,'SECRETARY',unnest(ARRAY['PATIENT_READ','PATIENT_WRITE','APPOINTMENT_READ',
        'APPOINTMENT_WRITE','BILLING_READ','BILLING_WRITE','PAYMENT_RECORD']),'CLINIC'
    UNION ALL SELECT cid,'DOCTOR',unnest(ARRAY['APPOINTMENT_READ','PATIENT_READ',
        'CLINICAL_READ','CLINICAL_WRITE','PRESCRIBE']),'ASSIGNED'
    UNION ALL SELECT cid,'NURSE',unnest(ARRAY['APPOINTMENT_READ','PATIENT_READ']),'CLINIC'
    UNION ALL SELECT cid,'OWNER',unnest(ARRAY['BILLING_READ','FINANCE_REPORT']),'CLINIC'
    UNION ALL SELECT cid,'MANAGER',unnest(ARRAY['BILLING_READ','FINANCE_REPORT','PAYMENT_REVERSE']),'CLINIC';
    INSERT INTO grant_field SELECT cid,'DOCTOR','CLINICAL_READ','ASSIGNED',
        unnest(ARRAY['note','reason','replacement_content','content']);

    FOR i IN 1..7 LOOP
        SELECT id INTO STRICT uid FROM auth.users
        WHERE email=aliases[i]||'@clinic-demo.example.com' AND email_confirmed_at IS NOT NULL
            AND deleted_at IS NULL AND (banned_until IS NULL OR banned_until<=now())
        FOR SHARE;
        pid:=gen_random_uuid();
        sid:=gen_random_uuid();
        mid:=gen_random_uuid();
        INSERT INTO person(id,given_name,family_name) VALUES(pid,initcap(aliases[i]),'Synthetic');
        INSERT INTO staff(clinic_id,id,person_id,staff_number,hired_on,active)
        VALUES(cid,sid,pid,'DEMO-'||i,day_here-365,true);
        INSERT INTO account(id,person_id,username,enabled,auth_version)
        VALUES(uid,pid,'demo-'||aliases[i],true,1);
        INSERT INTO membership(clinic_id,id,account_id,staff_id,active) VALUES(cid,mid,uid,sid,true);
        INSERT INTO membership_role VALUES(cid,mid,roles[i]);
        IF roles[i]='DOCTOR' THEN
            clinician:=gen_random_uuid();
            doctors:=array_append(doctors,clinician);
            INSERT INTO doctor(clinic_id,id,staff_id,specialty,licence_number,active)
            VALUES(cid,clinician,sid,'General','SYNTHETIC-'||i,true);
        END IF;
        IF aliases[i]='cashier' THEN cashier:=uid; END IF;
    END LOOP;
    FOR i IN 1..4 LOOP
        rooms[i]:=gen_random_uuid();
        INSERT INTO room(clinic_id,id,number,kind,capacity,status)
        VALUES(cid,rooms[i],'DEMO-0'||i,'CONSULTATION',1,'ACTIVE');
    END LOOP;
    INSERT INTO service(clinic_id,id,code,description,price,currency,duration_minutes,active)
    VALUES(cid,visit_service,'VISIT','Synthetic consultation',1000,'DZD',30,true);
    INSERT INTO service(clinic_id,id,code,description,price,currency,duration_minutes,active)
    SELECT cid,gen_random_uuid(),'DEMO-'||n,'Training service '||n,100*n,'DZD',30,true
    FROM generate_series(1,9) n;
    FOR i IN 1..30 LOOP
        pid:=gen_random_uuid();
        patients[i]:=gen_random_uuid();
        INSERT INTO person(id,given_name,family_name,birth_date)
        VALUES(pid,'Demo','Patient '||lpad(i::text,2,'0'),date '1980-01-01'+i*365);
        INSERT INTO patient(clinic_id,id,person_id,patient_number)
        VALUES(cid,patients[i],pid,'DEMO-P'||lpad(i::text,3,'0'));
    END LOOP;

    -- Two parallel 30-minute slots per time. Yesterday is complete, tomorrow is scheduled.
    FOR i IN 1..40 LOOP
        slot:=((day_here + CASE WHEN i<=20 THEN -1 ELSE 1 END + time '09:00')
              AT TIME ZONE 'Africa/Algiers') + ((i-1)%20/2)*interval '30 min';
        clinician:=doctors[1+(i-1)%2];
        appt:=gen_random_uuid();
        INSERT INTO appointment(clinic_id,id,patient_id,doctor_id,room_id,starts_at,ends_at,
                                status,reason_summary,updated_at,version)
        VALUES(cid,appt,patients[1+(i-1)%30],clinician,rooms[1+(i-1)%4],slot,slot+interval '30 min',
               CASE WHEN i<=20 THEN 'COMPLETED' ELSE 'SCHEDULED' END,'Training only',
               CASE WHEN i<=20 THEN slot+interval '25 min' ELSE now() END,
               CASE WHEN i<=20 THEN 2 ELSE 0 END);
        CONTINUE WHEN i>20;
        consult:=gen_random_uuid();
        entry:=gen_random_uuid();
        INSERT INTO consultation(clinic_id,id,appointment_id,note,created_at,updated_at,status,finalized_at,version)
        VALUES(cid,consult,appt,'Synthetic note '||i,slot,slot+interval '20 min','FINAL',slot+interval '20 min',1);
        INSERT INTO clinical_entry(clinic_id,id,consultation_id,author_id,kind,content,recorded_at)
        VALUES(cid,entry,consult,clinician,'examination','Training entry '||i,slot+interval '5 min');
        IF i<=2 THEN
            INSERT INTO amendment(clinic_id,id,entry_id,author_id,reason,replacement_content,recorded_at)
            VALUES(cid,gen_random_uuid(),entry,clinician,'Demo correction','Updated training entry',slot+interval '23 min');
        END IF;
        IF i<=10 THEN
            rx:=gen_random_uuid();
            INSERT INTO prescription(clinic_id,id,consultation_id,status,issued_at,version)
            VALUES(cid,rx,consult,'ISSUED',slot+interval '22 min',1);
            INSERT INTO prescription_item(clinic_id,prescription_id,position,medication_name,dose,route,frequency,duration)
            VALUES(cid,rx,0,'FICTIONAL TRAINING ITEM','Demo','Demo','Demo','Demo');
        END IF;
        bill:=gen_random_uuid();
        stamp:=slot+interval '26 min';
        issue_year:=extract(year FROM stamp AT TIME ZONE 'Africa/Algiers');
        INSERT INTO invoice(clinic_id,id,patient_id,currency,status,number,issued_at,due_on,version)
        VALUES(cid,bill,patients[i],'DZD','ISSUED','INV-'||issue_year||'-'||lpad(i::text,7,'0'),
               stamp,day_here+14,CASE WHEN i<=15 THEN 2 ELSE 1 END);
        INSERT INTO invoice_line(clinic_id,id,invoice_id,position,description,quantity,unit_price,
                                 discount_amount,tax_rate,source_service_id,source_consultation_id)
        VALUES(cid,gen_random_uuid(),bill,0,'Synthetic consultation',1,1000,0,0,visit_service,consult);
        CONTINUE WHEN i>15;
        stamp:=stamp+interval '2 min';
        pay:=gen_random_uuid();
        cmd:=gen_random_uuid();
        corr:=gen_random_uuid();
        -- Historical fixture receipts use unique synthetic digests. Never replay as API calls.
        INSERT INTO command_receipt VALUES(cid,cashier,cmd,'BillingWorkflow.pay',
            sha256(convert_to('fixture-'||cmd,'UTF8')),'payment',pay,2,stamp);
        INSERT INTO payment(clinic_id,id,invoice_id,amount,method,received_at,received_by,idempotency_key)
        VALUES(cid,pay,bill,CASE WHEN i<=10 THEN 1000 ELSE 400 END,'CASH',stamp,cashier,cmd);
        INSERT INTO audit_entry(clinic_id,id,actor_id,action,resource_type,resource_id,outcome,occurred_at,correlation_id)
        VALUES(cid,gen_random_uuid(),cashier,'BillingWorkflow.pay','billing',pay,'SUCCESS',stamp,corr);
        INSERT INTO outbox_event(clinic_id,id,event_type,entity_id,entity_version,actor_id,occurred_at,
                                 correlation_id,delivered_at,attempts)
        VALUES(cid,gen_random_uuid(),'PAYMENT_RECORDED',pay,2,cashier,stamp,corr,stamp,1);
    END LOOP;
    INSERT INTO invoice_counter VALUES(cid,issue_year,20);
END
$demo$;
COMMIT;
