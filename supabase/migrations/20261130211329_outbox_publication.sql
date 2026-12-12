SET LOCAL search_path = clinic_app, pg_catalog;
CREATE SEQUENCE publication_seq;
ALTER TABLE outbox_event ADD COLUMN publication bigint UNIQUE;
CREATE INDEX clinic_publications ON outbox_event (clinic_id, publication) WHERE publication IS NOT NULL;
GRANT USAGE ON SEQUENCE publication_seq TO clinic_dispatch;
GRANT UPDATE (publication) ON outbox_event TO clinic_dispatch;

