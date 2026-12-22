-- 002: the privacy path removes a run's blind submissions too (they hold its answers).
-- Applied by the schema owner, like 001.
BEGIN;
GRANT DELETE ON submissions TO parley_admin;
INSERT INTO schema_migrations (version) VALUES ('002_privacy_submissions') ON CONFLICT DO NOTHING;
COMMIT;
