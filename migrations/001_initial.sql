-- Parley lab: initial PostgreSQL schema (protocol v0.1).
--
-- Append-only is enforced twice:
--   1. Authorisation: the application role parley_app has SELECT and INSERT on the
--      evidence tables, never UPDATE or DELETE.
--   2. Triggers: UPDATE is always refused on evidence tables, and DELETE only passes
--      for a member of parley_admin who has set parley.admin_delete = 'on' for the
--      transaction (privacy / legal deletion, logged in operator_actions).
-- A superuser can still disable triggers. Run the service as parley_app, not as the owner.

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'parley_app') THEN
        CREATE ROLE parley_app NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'parley_admin') THEN
        CREATE ROLE parley_admin NOLOGIN;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id uuid PRIMARY KEY,
    slug text NOT NULL UNIQUE,
    title text NOT NULL,
    protocol_version text NOT NULL,
    source_sha256 text NOT NULL,
    task_bank_sha256 text,
    config jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS source_objects (
    source_sha256 text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('transcript', 'handover', 'attachment', 'shareable_redacted')),
    source_uri text NOT NULL,
    object_key text NOT NULL,
    byte_length bigint NOT NULL,
    normalisation text NOT NULL DEFAULT 'none',
    stored_sha256 text NOT NULL,
    derived_from_sha256 text,
    manifest jsonb NOT NULL,
    ingested_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS runs (
    run_id uuid PRIMARY KEY,
    experiment_id uuid NOT NULL REFERENCES experiments,
    arm text NOT NULL,
    population text NOT NULL,
    task_id text NOT NULL,
    replicate_no int NOT NULL,
    timepoint int NOT NULL DEFAULT 1,
    memory_scope text,
    config jsonb NOT NULL,
    config_sha256 text NOT NULL,
    status text NOT NULL CHECK (status IN ('queued','running','paused','completed','failed','cancelled')),
    stop_reason text,
    error text,
    claimed_by text,
    heartbeat_at timestamptz,
    queued_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    UNIQUE (experiment_id, arm, population, task_id, replicate_no)
);
CREATE INDEX IF NOT EXISTS runs_status_idx ON runs (status, queued_at);

CREATE TABLE IF NOT EXISTS events (
    event_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs,
    seq bigint NOT NULL,
    event_type text NOT NULL,
    step_key text,
    phase text,
    round int,
    actor jsonb NOT NULL,
    parent_ids jsonb NOT NULL DEFAULT '[]',
    source_refs jsonb NOT NULL DEFAULT '[]',
    visibility text NOT NULL DEFAULT 'experiment'
        CHECK (visibility IN ('experiment', 'evaluation_private', 'operator')),
    payload_object_key text NOT NULL,
    payload_sha256 text NOT NULL,
    prompt_version text NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, seq),
    UNIQUE (run_id, step_key)
);
CREATE INDEX IF NOT EXISTS events_run_idx ON events (run_id, seq);

CREATE TABLE IF NOT EXISTS scores (
    score_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs,
    submission text NOT NULL CHECK (submission IN ('initial', 'final')),
    metric text NOT NULL,
    value double precision,
    rubric_version text NOT NULL,
    evaluator_id text NOT NULL,
    evidence jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS scores_run_idx ON scores (run_id);

CREATE TABLE IF NOT EXISTS memory_items (
    memory_id uuid PRIMARY KEY,
    experiment_id uuid NOT NULL REFERENCES experiments,
    scope text NOT NULL,
    namespace text NOT NULL CHECK (namespace IN ('agent_memory', 'operator_notes')),
    run_id uuid REFERENCES runs,
    lineage_event_ids jsonb NOT NULL,
    content_object_key text NOT NULL,
    content_sha256 text NOT NULL,
    memory_version int NOT NULL,
    verification_state text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (experiment_id, scope, memory_version)
);

CREATE TABLE IF NOT EXISTS memory_resets (
    reset_id uuid PRIMARY KEY,
    experiment_id uuid NOT NULL REFERENCES experiments,
    scope text NOT NULL,
    after_version int NOT NULL,
    reason text NOT NULL,
    actor text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS operator_actions (
    action_id uuid PRIMARY KEY,
    action text NOT NULL,
    target text NOT NULL,
    actor text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Blinded submissions: what a judge sees. The run link is never returned by judge endpoints.
CREATE TABLE IF NOT EXISTS submissions (
    submission_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs,
    kind text NOT NULL CHECK (kind IN ('initial', 'final')),
    task_id text NOT NULL,
    payload_object_key text NOT NULL,
    payload_sha256 text NOT NULL,
    needs_human boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, kind)
);

-- Human enrichment: annotations never edit their target; they are linked to it.
CREATE TABLE IF NOT EXISTS annotations (
    annotation_id uuid PRIMARY KEY,
    experiment_id uuid REFERENCES experiments,
    target_kind text NOT NULL CHECK (target_kind IN ('source_turn', 'event', 'memory_item', 'run', 'task')),
    target_ref text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('correction', 'note', 'context', 'flag', 'question')),
    body text NOT NULL,
    author text NOT NULL,
    agent_visible boolean NOT NULL DEFAULT false,
    supersedes uuid,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Append-only guard ---------------------------------------------------------------

CREATE OR REPLACE FUNCTION parley_forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE'
       AND current_setting('parley.admin_delete', true) = 'on'
       AND pg_has_role(current_user, 'parley_admin', 'MEMBER') THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'parley: % on % is not permitted (append-only evidence table)', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'insufficient_privilege';
END
$$;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['events', 'scores', 'submissions', 'annotations', 'memory_items', 'memory_resets',
                             'operator_actions', 'source_objects', 'experiments']
    LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I_append_only ON %I', t, t);
        EXECUTE format('CREATE TRIGGER %I_append_only BEFORE UPDATE OR DELETE ON %I
                        FOR EACH ROW EXECUTE FUNCTION parley_forbid_mutation()', t, t);
        EXECUTE format('DROP TRIGGER IF EXISTS %I_no_truncate ON %I', t, t);
        EXECUTE format('CREATE TRIGGER %I_no_truncate BEFORE TRUNCATE ON %I
                        FOR EACH STATEMENT EXECUTE FUNCTION parley_forbid_mutation()', t, t);
    END LOOP;
END
$$;

-- Privileges ----------------------------------------------------------------------

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM parley_app;
GRANT USAGE ON SCHEMA public TO parley_app;
GRANT SELECT, INSERT ON experiments, source_objects, events, scores, memory_items,
                        memory_resets, operator_actions, submissions, annotations TO parley_app;
GRANT SELECT ON schema_migrations TO parley_app;
-- runs carry mutable lifecycle state (status, heartbeat); their history lives in events.
GRANT SELECT, INSERT, UPDATE ON runs TO parley_app;
GRANT parley_app TO parley_admin;
GRANT DELETE ON events, scores, memory_items TO parley_admin;

INSERT INTO schema_migrations (version) VALUES ('001_initial') ON CONFLICT DO NOTHING;

COMMIT;
