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

CREATE TABLE account_invalidation (
    account_id uuid PRIMARY KEY REFERENCES account(id),
    invalidated_before timestamptz NOT NULL
);

REVOKE ALL ON TABLE account_invalidation FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON TABLE account_invalidation TO clinic_runtime;

ALTER TABLE account_invalidation ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_account_invalidation ON account_invalidation
    TO clinic_runtime
    USING (true)
    WITH CHECK (true);
