SET LOCAL search_path = clinic_app, pg_catalog;

CREATE TABLE revoked_session (
    session_id uuid PRIMARY KEY,
    revoked_at timestamptz NOT NULL
);

REVOKE ALL ON TABLE revoked_session FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON TABLE revoked_session TO clinic_runtime;

ALTER TABLE revoked_session ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_revoked_session ON revoked_session
    TO clinic_runtime
    USING (true)
    WITH CHECK (true);
