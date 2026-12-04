-- Scheduling & Facilities tables and exclusion constraints (Sprint 2 / M3)
-- Coordinates with clinic_app schema from foundation migration.

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE IF NOT EXISTS clinic_app.clinic (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    timezone text NOT NULL,
    currency text NOT NULL CHECK (currency = 'DZD'),
    phone text,
    email text,
    address_line1 text,
    city text,
    region text,
    postal_code text,
    country_code text,
    active boolean NOT NULL,
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0)
);

CREATE TABLE IF NOT EXISTS clinic_app.opening_period (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    weekday smallint NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    opens_at time NOT NULL,
    closes_at time NOT NULL,
    PRIMARY KEY (clinic_id, weekday, opens_at),
    CHECK (opens_at < closes_at)
);

CREATE TABLE IF NOT EXISTS clinic_app.room (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    number text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('CONSULTATION', 'OPERATING', 'WARD')),
    capacity integer NOT NULL CHECK (capacity > 0),
    status text NOT NULL CHECK (status IN ('ACTIVE', 'OUT_OF_SERVICE')),
    status_reason text,
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    PRIMARY KEY (clinic_id, id),
    UNIQUE (clinic_id, number)
);

CREATE TABLE IF NOT EXISTS clinic_app.room_exception (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    room_id uuid NOT NULL,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    reason_code text NOT NULL,
    PRIMARY KEY (clinic_id, id),
    FOREIGN KEY (clinic_id, room_id) REFERENCES clinic_app.room(clinic_id, id),
    CHECK (starts_at < ends_at)
);

CREATE TABLE IF NOT EXISTS clinic_app.doctor_exception (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    doctor_id uuid NOT NULL,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    reason_code text NOT NULL,
    PRIMARY KEY (clinic_id, id),
    FOREIGN KEY (clinic_id, doctor_id) REFERENCES clinic_app.doctor(clinic_id, id),
    CHECK (starts_at < ends_at)
);

CREATE TABLE IF NOT EXISTS clinic_app.appointment (
    clinic_id uuid NOT NULL REFERENCES clinic_app.clinic(id),
    id uuid NOT NULL,
    patient_id uuid NOT NULL,
    doctor_id uuid NOT NULL,
    room_id uuid NOT NULL,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('SCHEDULED', 'CHECKED_IN', 'COMPLETED', 'CANCELLED', 'NO_SHOW')),
    reason_summary text,
    cancellation_reason text,
    updated_at timestamptz NOT NULL,
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    PRIMARY KEY (clinic_id, id),
    FOREIGN KEY (clinic_id, patient_id) REFERENCES clinic_app.patient(clinic_id, id),
    FOREIGN KEY (clinic_id, doctor_id) REFERENCES clinic_app.doctor(clinic_id, id),
    FOREIGN KEY (clinic_id, room_id) REFERENCES clinic_app.room(clinic_id, id),
    CHECK (starts_at < ends_at),
    CONSTRAINT appointment_doctor_overlap_excl
        EXCLUDE USING gist (clinic_id WITH =, doctor_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&)
        WHERE (status IN ('SCHEDULED', 'CHECKED_IN')),
    CONSTRAINT appointment_room_overlap_excl
        EXCLUDE USING gist (clinic_id WITH =, room_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&)
        WHERE (status IN ('SCHEDULED', 'CHECKED_IN'))
);
