-- 003: the privacy path removes annotations on a deleted run (on the run itself, its events and its
-- memory items): an operator's note can quote the material being deleted. Applied by the schema
-- owner, like 001 and 002. The append-only trigger already lets the admin role delete.
BEGIN;
GRANT DELETE ON annotations TO parley_admin;
INSERT INTO schema_migrations (version) VALUES ('003_privacy_annotations') ON CONFLICT DO NOTHING;
COMMIT;
