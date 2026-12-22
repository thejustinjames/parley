-- 002: memory resets are evidence, append-only as in PostgreSQL.
CREATE TRIGGER IF NOT EXISTS memory_resets_no_update BEFORE UPDATE ON memory_resets
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on memory_resets is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS memory_resets_no_delete BEFORE DELETE ON memory_resets
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on memory_resets is not permitted (append-only)'); END;

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('002_memory_resets_append_only');
