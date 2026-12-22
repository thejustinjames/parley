-- SQLite equivalent of migrations/001_initial.sql, for development and tests.
-- SQLite has no roles, so append-only rests on triggers alone. Deletion is possible
-- only while a row exists in admin_unlock, which the admin path inserts and removes
-- inside one transaction.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS admin_unlock (token text PRIMARY KEY);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id text PRIMARY KEY,
    slug text NOT NULL UNIQUE,
    title text NOT NULL,
    protocol_version text NOT NULL,
    source_sha256 text NOT NULL,
    task_bank_sha256 text,
    config text NOT NULL DEFAULT '{}',
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS source_objects (
    source_sha256 text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('transcript', 'handover', 'attachment', 'shareable_redacted')),
    source_uri text NOT NULL,
    object_key text NOT NULL,
    byte_length integer NOT NULL,
    normalisation text NOT NULL DEFAULT 'none',
    stored_sha256 text NOT NULL,
    derived_from_sha256 text,
    manifest text NOT NULL,
    ingested_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS runs (
    run_id text PRIMARY KEY,
    experiment_id text NOT NULL REFERENCES experiments,
    arm text NOT NULL,
    population text NOT NULL,
    task_id text NOT NULL,
    replicate_no integer NOT NULL,
    timepoint integer NOT NULL DEFAULT 1,
    memory_scope text,
    config text NOT NULL,
    config_sha256 text NOT NULL,
    status text NOT NULL CHECK (status IN ('queued','running','paused','completed','failed','cancelled')),
    stop_reason text,
    error text,
    claimed_by text,
    heartbeat_at text,
    queued_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    started_at text,
    finished_at text,
    UNIQUE (experiment_id, arm, population, task_id, replicate_no)
);

CREATE TABLE IF NOT EXISTS events (
    event_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES runs,
    seq integer NOT NULL,
    event_type text NOT NULL,
    step_key text,
    phase text,
    round integer,
    actor text NOT NULL,
    parent_ids text NOT NULL DEFAULT '[]',
    source_refs text NOT NULL DEFAULT '[]',
    visibility text NOT NULL DEFAULT 'experiment'
        CHECK (visibility IN ('experiment', 'evaluation_private', 'operator')),
    payload_object_key text NOT NULL,
    payload_sha256 text NOT NULL,
    prompt_version text NOT NULL,
    metadata text NOT NULL DEFAULT '{}',
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (run_id, seq),
    UNIQUE (run_id, step_key)
);

CREATE TABLE IF NOT EXISTS scores (
    score_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES runs,
    submission text NOT NULL CHECK (submission IN ('initial', 'final')),
    metric text NOT NULL,
    value real,
    rubric_version text NOT NULL,
    evaluator_id text NOT NULL,
    evidence text NOT NULL DEFAULT '{}',
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS memory_items (
    memory_id text PRIMARY KEY,
    experiment_id text NOT NULL REFERENCES experiments,
    scope text NOT NULL,
    namespace text NOT NULL CHECK (namespace IN ('agent_memory', 'operator_notes')),
    run_id text REFERENCES runs,
    lineage_event_ids text NOT NULL,
    content_object_key text NOT NULL,
    content_sha256 text NOT NULL,
    memory_version integer NOT NULL,
    verification_state text NOT NULL,
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (experiment_id, scope, memory_version)
);

CREATE TABLE IF NOT EXISTS memory_resets (
    reset_id text PRIMARY KEY,
    experiment_id text NOT NULL REFERENCES experiments,
    scope text NOT NULL,
    after_version integer NOT NULL,
    reason text NOT NULL,
    actor text NOT NULL,
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS operator_actions (
    action_id text PRIMARY KEY,
    action text NOT NULL,
    target text NOT NULL,
    actor text NOT NULL,
    details text NOT NULL DEFAULT '{}',
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- Blinded submissions: what a judge sees. The run link is never returned by judge endpoints.
CREATE TABLE IF NOT EXISTS submissions (
    submission_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES runs,
    kind text NOT NULL CHECK (kind IN ('initial', 'final')),
    task_id text NOT NULL,
    payload_object_key text NOT NULL,
    payload_sha256 text NOT NULL,
    needs_human boolean NOT NULL DEFAULT false,
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (run_id, kind)
);

-- Human enrichment: annotations never edit their target; they are linked to it.
CREATE TABLE IF NOT EXISTS annotations (
    annotation_id text PRIMARY KEY,
    experiment_id text REFERENCES experiments,
    target_kind text NOT NULL CHECK (target_kind IN ('source_turn', 'event', 'memory_item', 'run', 'task')),
    target_ref text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('correction', 'note', 'context', 'flag', 'question')),
    body text NOT NULL,
    author text NOT NULL,
    agent_visible boolean NOT NULL DEFAULT false,
    supersedes text,
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on events is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
WHEN NOT EXISTS (SELECT 1 FROM admin_unlock)
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on events is not permitted (append-only)'); END;

CREATE TRIGGER IF NOT EXISTS scores_no_update BEFORE UPDATE ON scores
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on scores is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS scores_no_delete BEFORE DELETE ON scores
WHEN NOT EXISTS (SELECT 1 FROM admin_unlock)
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on scores is not permitted (append-only)'); END;

CREATE TRIGGER IF NOT EXISTS memory_no_update BEFORE UPDATE ON memory_items
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on memory_items is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS memory_no_delete BEFORE DELETE ON memory_items
WHEN NOT EXISTS (SELECT 1 FROM admin_unlock)
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on memory_items is not permitted (append-only)'); END;

CREATE TRIGGER IF NOT EXISTS sources_no_update BEFORE UPDATE ON source_objects
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on source_objects is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS sources_no_delete BEFORE DELETE ON source_objects
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on source_objects is not permitted (append-only)'); END;

CREATE TRIGGER IF NOT EXISTS actions_no_update BEFORE UPDATE ON operator_actions
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on operator_actions is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS actions_no_delete BEFORE DELETE ON operator_actions
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on operator_actions is not permitted (append-only)'); END;

CREATE TRIGGER IF NOT EXISTS experiments_no_update BEFORE UPDATE ON experiments
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on experiments is not permitted (append-only)'); END;

CREATE TRIGGER IF NOT EXISTS submissions_no_update BEFORE UPDATE ON submissions
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on submissions is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS submissions_no_delete BEFORE DELETE ON submissions
WHEN NOT EXISTS (SELECT 1 FROM admin_unlock)
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on submissions is not permitted (append-only)'); END;

CREATE TRIGGER IF NOT EXISTS annotations_no_update BEFORE UPDATE ON annotations
BEGIN SELECT RAISE(ABORT, 'parley: UPDATE on annotations is not permitted (append-only)'); END;
CREATE TRIGGER IF NOT EXISTS annotations_no_delete BEFORE DELETE ON annotations
WHEN NOT EXISTS (SELECT 1 FROM admin_unlock)
BEGIN SELECT RAISE(ABORT, 'parley: DELETE on annotations is not permitted (append-only)'); END;

INSERT OR IGNORE INTO schema_migrations (version) VALUES ('001_initial');
