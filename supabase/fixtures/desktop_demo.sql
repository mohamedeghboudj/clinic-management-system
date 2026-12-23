-- Only for clinic-management-dev. No login credentials or appointments.
DO $fixture$
DECLARE
    cid uuid := '97e81931-9f5a-42c6-86b5-a19810f7039f';
    pid uuid;
    sid uuid;
    idx integer;
BEGIN
    IF EXISTS (SELECT FROM clinic_app.clinic WHERE id=cid) THEN
        RAISE EXCEPTION 'Synthetic clinic already exists. Verify the current rows instead.';
    END IF;
    INSERT INTO clinic_app.clinic(id,name,timezone,currency,active)
    VALUES(cid,'Sprint 3 Synthetic Clinic','Africa/Algiers','DZD',true);
    INSERT INTO clinic_app.opening_period SELECT cid,n,'08:00'::time,'18:00'::time
    FROM generate_series(0,6) AS n;
    INSERT INTO clinic_app.room(clinic_id,id,number,kind,capacity,status)
    VALUES(cid,gen_random_uuid(),'DEMO-01','CONSULTATION',1,'ACTIVE');
    INSERT INTO clinic_app.service(clinic_id,id,code,description,price,currency,duration_minutes,active)
    VALUES(cid,gen_random_uuid(),'VISIT','Synthetic consultation',1000,'DZD',30,true);
    FOR idx IN 1..3 LOOP
        pid:=gen_random_uuid();
        sid:=gen_random_uuid();
        INSERT INTO clinic_app.person(id,given_name,family_name)
        VALUES(pid, (ARRAY['Reception','Doctor A','Doctor B'])[idx], 'Synthetic');
        INSERT INTO clinic_app.staff(clinic_id,id,person_id,staff_number,hired_on,active)
        VALUES(cid,sid,pid,'DEMO-'||idx,CURRENT_DATE,true);
        IF idx>1 THEN
            INSERT INTO clinic_app.doctor(clinic_id,id,staff_id,specialty,licence_number,active)
            VALUES(cid,gen_random_uuid(),sid,'General','SYNTHETIC-'||idx,true);
        END IF;
    END LOOP;
    INSERT INTO clinic_app.staff_role(code) VALUES('SECRETARY'),('DOCTOR') ON CONFLICT DO NOTHING;
    INSERT INTO clinic_app.permission(code)
    SELECT unnest(ARRAY['PATIENT_READ','PATIENT_WRITE','APPOINTMENT_READ','APPOINTMENT_WRITE',
        'BILLING_READ','BILLING_WRITE','PAYMENT_RECORD','CLINICAL_READ','CLINICAL_WRITE','PRESCRIBE'])
    ON CONFLICT DO NOTHING;
    INSERT INTO clinic_app.role_grant(clinic_id,role,permission,scope)
    SELECT cid,'SECRETARY',unnest(ARRAY['PATIENT_READ','PATIENT_WRITE','APPOINTMENT_READ',
        'APPOINTMENT_WRITE','BILLING_READ','BILLING_WRITE','PAYMENT_RECORD']),'CLINIC'
    UNION ALL SELECT cid,'DOCTOR',unnest(ARRAY['CLINICAL_READ','CLINICAL_WRITE','PRESCRIBE']),'ASSIGNED'
    UNION ALL SELECT cid,'DOCTOR','APPOINTMENT_READ','ASSIGNED';
    INSERT INTO clinic_app.grant_field
    SELECT cid,'DOCTOR','CLINICAL_READ','ASSIGNED',unnest(ARRAY['note','reason','replacement_content','content']);
END
$fixture$;
