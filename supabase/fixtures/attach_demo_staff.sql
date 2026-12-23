-- Run an edited copy in the development SQL editor only, once per confirmed synthetic user.
DO $bind$
DECLARE
    uid uuid := NULL; -- Supply the confirmed synthetic Auth UUID here.
    badge text := NULL; -- DEMO-1 reception, DEMO-2 doctor A, DEMO-3 doctor B.
    cid constant uuid := '97e81931-9f5a-42c6-86b5-a19810f7039f';
    member uuid := gen_random_uuid();
    worker clinic_app.staff%ROWTYPE;
BEGIN
    IF badge IS NULL OR badge NOT IN ('DEMO-1','DEMO-2','DEMO-3')
       OR NOT EXISTS (SELECT FROM auth.users WHERE id=uid AND email_confirmed_at IS NOT NULL)
    THEN RAISE EXCEPTION 'Confirm the synthetic user and staff reference first';
    END IF;
    SELECT * INTO STRICT worker FROM clinic_app.staff
    WHERE clinic_id=cid AND staff_number=badge AND active FOR UPDATE;
    INSERT INTO clinic_app.account(id,person_id,username,enabled,auth_version)
    VALUES(uid,worker.person_id,'synthetic-'||lower(badge),true,1);
    INSERT INTO clinic_app.membership(clinic_id,id,account_id,staff_id,active)
    VALUES(cid,member,uid,worker.id,true);
    INSERT INTO clinic_app.membership_role(clinic_id,membership_id,role)
    VALUES(cid,member,CASE WHEN badge='DEMO-1' THEN 'SECRETARY' ELSE 'DOCTOR' END);
END
$bind$;
