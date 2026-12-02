-- M5 billing persistence revision.
-- Depends on the shared foundation revision that creates:
-- clinic_app.clinic, patient, service, consultation, membership and command_receipt.
-- Apply only through the approved isolated remote migration workflow.
BEGIN;

CREATE TABLE clinic_app.invoice (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    patient_id uuid NOT NULL,
    currency text NOT NULL CHECK (currency = 'DZD'),
    status text NOT NULL CHECK (status IN ('DRAFT', 'ISSUED', 'VOID')),
    number text,
    issued_at timestamptz,
    due_on date,
    void_reason text,
    voided_at timestamptz,
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    PRIMARY KEY (clinic_id, id),
    FOREIGN KEY (clinic_id, patient_id)
        REFERENCES clinic_app.patient(clinic_id, id),
    UNIQUE (clinic_id, number)
);

CREATE TABLE clinic_app.invoice_line (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    position integer NOT NULL CHECK (position >= 0),
    description text NOT NULL,
    quantity numeric NOT NULL CHECK (quantity > 0 AND quantity < 'Infinity'),
    unit_price numeric(18, 2) NOT NULL
        CHECK (unit_price >= 0 AND unit_price < 'Infinity'),
    discount_amount numeric(18, 2) NOT NULL
        CHECK (
            discount_amount BETWEEN 0
            AND round(quantity * unit_price, 2)
        ),
    tax_rate numeric NOT NULL CHECK (tax_rate BETWEEN 0 AND 1),
    source_service_id uuid,
    source_consultation_id uuid,
    PRIMARY KEY (clinic_id, id),
    FOREIGN KEY (clinic_id, invoice_id)
        REFERENCES clinic_app.invoice(clinic_id, id),
    FOREIGN KEY (clinic_id, source_service_id)
        REFERENCES clinic_app.service(clinic_id, id),
    FOREIGN KEY (clinic_id, source_consultation_id)
        REFERENCES clinic_app.consultation(clinic_id, id),
    UNIQUE (clinic_id, invoice_id, position),
    UNIQUE (clinic_id, invoice_id, source_service_id, source_consultation_id)
);

CREATE TABLE clinic_app.invoice_counter (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    year integer NOT NULL CHECK (year BETWEEN 1000 AND 9999),
    last_value bigint NOT NULL CHECK (last_value >= 0),
    PRIMARY KEY (clinic_id, year)
);

CREATE TABLE clinic_app.payment (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    amount numeric(18, 2) NOT NULL CHECK (amount > 0 AND amount < 'Infinity'),
    method text NOT NULL CHECK (method IN ('CASH', 'CARD', 'CHEQUE', 'BANK_TRANSFER')),
    received_at timestamptz NOT NULL,
    received_by uuid NOT NULL,
    idempotency_key uuid NOT NULL,
    external_reference text,
    PRIMARY KEY (clinic_id, id),
    FOREIGN KEY (clinic_id, invoice_id)
        REFERENCES clinic_app.invoice(clinic_id, id),
    FOREIGN KEY (clinic_id, received_by, idempotency_key)
        REFERENCES clinic_app.command_receipt(clinic_id, actor_id, command_key)
        DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (clinic_id, received_by, idempotency_key)
);

CREATE TABLE clinic_app.payment_reversal (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    payment_id uuid NOT NULL,
    amount numeric(18, 2) NOT NULL CHECK (amount > 0 AND amount < 'Infinity'),
    reason text NOT NULL,
    reversed_at timestamptz NOT NULL,
    reversed_by uuid NOT NULL,
    idempotency_key uuid NOT NULL,
    PRIMARY KEY (clinic_id, id),
    FOREIGN KEY (clinic_id, payment_id)
        REFERENCES clinic_app.payment(clinic_id, id),
    FOREIGN KEY (clinic_id, reversed_by, idempotency_key)
        REFERENCES clinic_app.command_receipt(clinic_id, actor_id, command_key)
        DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (clinic_id, reversed_by, idempotency_key)
);

CREATE INDEX patient_invoices
    ON clinic_app.invoice (clinic_id, patient_id, id);
CREATE INDEX invoice_payments
    ON clinic_app.payment (clinic_id, invoice_id, received_at, id);
CREATE INDEX payment_reversals
    ON clinic_app.payment_reversal (clinic_id, payment_id, id);

COMMIT;
