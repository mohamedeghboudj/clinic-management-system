-- Run once immediately after the seed, before any interactive demo writes.
DO $verify$
DECLARE
    cid constant uuid := '97e81931-9f5a-42c6-86b5-a19810f7039f';
    billed numeric;
    paid numeric;
    partial_count integer;
    unpaid_count integer;
    settled_count integer;
BEGIN
    IF (SELECT count(*) FROM clinic_app.membership m
        JOIN clinic_app.account a ON a.id=m.account_id
        JOIN clinic_app.staff s ON s.clinic_id=m.clinic_id AND s.id=m.staff_id AND s.person_id=a.person_id
        JOIN clinic_app.membership_role r ON r.clinic_id=m.clinic_id AND r.membership_id=m.id
        JOIN auth.users u ON u.id=a.id
        JOIN (VALUES ('doctor1','DOCTOR'),('doctor2','DOCTOR'),('reception','SECRETARY'),
                     ('cashier','SECRETARY'),('owner','OWNER'),('manager','MANAGER'),('nurse','NURSE'))
             expected(alias,role) ON expected.role=r.role AND u.email=alias||'@clinic-demo.example.com'
        WHERE m.clinic_id=cid AND m.active AND a.enabled AND s.active AND u.email_confirmed_at IS NOT NULL)<>7
        OR (SELECT count(*) FROM clinic_app.membership_role WHERE clinic_id=cid)<>7
        OR (SELECT count(*) FROM clinic_app.doctor WHERE clinic_id=cid AND active)<>2
        OR (SELECT count(*) FROM clinic_app.room WHERE clinic_id=cid AND status='ACTIVE')<>4
        OR (SELECT count(*) FROM clinic_app.service WHERE clinic_id=cid AND active)<>10
        OR (SELECT count(*) FROM clinic_app.patient WHERE clinic_id=cid)<>30
    THEN RAISE EXCEPTION 'Demo identity or inventory mismatch'; END IF;

    IF EXISTS (SELECT FROM clinic_app.role_grant WHERE clinic_id=cid AND (
            (permission IN ('CLINICAL_READ','CLINICAL_WRITE','PRESCRIBE')
                AND (role<>'DOCTOR' OR scope<>'ASSIGNED'))
            OR (permission='PAYMENT_REVERSE' AND role<>'MANAGER')))
        OR (SELECT count(*) FROM clinic_app.grant_field WHERE clinic_id=cid AND role='DOCTOR'
            AND permission='CLINICAL_READ' AND scope='ASSIGNED'
            AND field_name IN ('note','content','reason','replacement_content'))<>4
    THEN RAISE EXCEPTION 'Unexpected clinical or financial access'; END IF;

    IF (SELECT count(*) FROM clinic_app.appointment WHERE clinic_id=cid AND status='SCHEDULED')<>20
        OR (SELECT count(*) FROM clinic_app.consultation c
            JOIN clinic_app.appointment a ON a.clinic_id=c.clinic_id AND a.id=c.appointment_id
            JOIN clinic_app.clinical_entry e ON e.clinic_id=c.clinic_id AND e.consultation_id=c.id
                AND e.author_id=a.doctor_id
            WHERE c.clinic_id=cid AND c.status='FINAL' AND a.status='COMPLETED')<>20
        OR (SELECT count(*) FROM clinic_app.prescription_item WHERE clinic_id=cid)<>10
        OR (SELECT count(*) FROM clinic_app.amendment WHERE clinic_id=cid)<>2
    THEN RAISE EXCEPTION 'Visit history mismatch'; END IF;

    WITH totals AS (
        SELECT i.id, sum(l.quantity*l.unit_price) AS amount,
               coalesce((SELECT sum(p.amount) FROM clinic_app.payment p
                         WHERE p.clinic_id=cid AND p.invoice_id=i.id),0) AS received
        FROM clinic_app.invoice i
        JOIN clinic_app.invoice_line l ON l.clinic_id=i.clinic_id AND l.invoice_id=i.id
        WHERE i.clinic_id=cid AND i.status='ISSUED' AND i.currency='DZD' GROUP BY i.id
    )
    SELECT sum(amount),sum(received),count(*) FILTER(WHERE received>0 AND received<amount),
           count(*) FILTER(WHERE received=0),count(*) FILTER(WHERE received=amount)
    INTO billed,paid,partial_count,unpaid_count,settled_count FROM totals;
    IF billed IS DISTINCT FROM 20000 OR paid IS DISTINCT FROM 12000
        OR partial_count<>5 OR unpaid_count<>5 OR settled_count<>10
        OR (SELECT count(*) FROM clinic_app.payment p
            JOIN clinic_app.command_receipt r ON r.clinic_id=p.clinic_id AND r.result_id=p.id
                AND r.actor_id=p.received_by AND r.command_key=p.idempotency_key
            JOIN clinic_app.audit_entry a ON a.clinic_id=p.clinic_id AND a.resource_id=p.id
            JOIN clinic_app.outbox_event e ON e.clinic_id=p.clinic_id AND e.entity_id=p.id
                AND e.correlation_id=a.correlation_id AND e.delivered_at IS NOT NULL
            WHERE p.clinic_id=cid)<>15
        OR EXISTS(SELECT FROM clinic_app.outbox_event WHERE clinic_id=cid AND delivered_at IS NULL)
    THEN RAISE EXCEPTION 'Demo ledger or delivery mismatch'; END IF;
END
$verify$;
