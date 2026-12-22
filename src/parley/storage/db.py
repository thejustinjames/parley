"""Relational state: experiments, runs, events, scores and memory.

One repository class speaks to SQLite (development, tests) or PostgreSQL
(deployment). SQL is written with `?` placeholders and translated for psycopg.
Evidence tables are append-only at the database layer; this class has no
method that updates or deletes them except `admin_delete_events`, which is the
explicit privacy path.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

from ..util import iso_now, new_id

MIGRATIONS_DIR = Path(os.environ.get("PARLEY_MIGRATIONS_DIR", Path(__file__).resolve().parents[3] / "migrations"))

JSON_COLUMNS = {
    "config",
    "manifest",
    "actor",
    "parent_ids",
    "source_refs",
    "metadata",
    "evidence",
    "lineage_event_ids",
    "details",
}


class AppendOnlyViolation(RuntimeError):
    pass


class LabDB:
    def __init__(self, url: str):
        self.url = url
        self._lock = threading.RLock()
        if url.startswith("sqlite:"):
            self.dialect = "sqlite"
            path = url.removeprefix("sqlite:///").removeprefix("sqlite:")
            if path not in (":memory:", "") and not path.startswith("file:"):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(path or ":memory:", check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA busy_timeout = 5000")
        elif url.startswith(("postgres://", "postgresql://")):
            import psycopg
            from psycopg.rows import dict_row

            self.dialect = "postgres"
            self._conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        else:
            raise ValueError(f"unsupported database url {url!r}")
        self._in_tx = False

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        self._conn.close()

    def _sql(self, sql: str) -> str:
        return sql.replace("%", "%%").replace("?", "%s") if self.dialect == "postgres" else sql

    def _param(self, value: Any, column: str | None = None) -> Any:
        if column in JSON_COLUMNS or isinstance(value, (dict, list)):
            if self.dialect == "postgres":
                from psycopg.types.json import Jsonb

                return Jsonb(value)
            return json.dumps(value, sort_keys=True, default=str)
        return value

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        out = dict(row)
        for key, value in out.items():
            if isinstance(value, uuid.UUID):
                out[key] = str(value)
            elif isinstance(value, (datetime, date)):
                out[key] = value.isoformat()
            elif key in JSON_COLUMNS and isinstance(value, str):
                out[key] = json.loads(value)
        return out

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            if self._in_tx:
                yield
                return
            self._in_tx = True
            try:
                if self.dialect == "sqlite":
                    self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        yield
                    except BaseException:
                        self._conn.execute("ROLLBACK")
                        raise
                    else:
                        self._conn.execute("COMMIT")
                else:
                    with self._conn.transaction():
                        yield
            finally:
                self._in_tx = False

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        with self._lock:
            try:
                cur = self._conn.execute(self._sql(sql), tuple(params))
            except Exception as exc:  # translate trigger refusals
                if "append-only" in str(exc) or "not permitted" in str(exc):
                    raise AppendOnlyViolation(str(exc)) from exc
                raise
            return cur.rowcount

    def query(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(self._sql(sql), tuple(params))
            return [self._row(r) for r in cur.fetchall()]

    def query_one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def insert(self, table: str, values: dict[str, Any]) -> None:
        cols = list(values)
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        self.execute(sql, [self._param(values[c], c) for c in cols])

    def migrate(self) -> None:
        if self.dialect == "sqlite":
            # Every SQLite script is written to be re-run (IF NOT EXISTS, OR IGNORE).
            with self._lock:
                for path in sorted((MIGRATIONS_DIR / "sqlite").glob("[0-9][0-9][0-9]_*.sql")):
                    self._conn.executescript(path.read_text(encoding="utf-8"))
            return
        with self._lock:
            present = self._conn.execute(
                "SELECT to_regclass('public.schema_migrations') IS NOT NULL AS present").fetchone()["present"]
            applied = {r["version"] for r in self._conn.execute("SELECT version FROM schema_migrations")} \
                if present else set()
            for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
                if path.stem in applied:
                    continue
                if applied:
                    # The schema exists, so this is the service role, which cannot (and should not) run
                    # DDL: the schema owner applies new migrations. Say which, rather than fail to start.
                    import logging

                    logging.getLogger("parley").warning(
                        "database migration %s is not applied; apply it as the schema owner "
                        "(psql -f migrations/%s)", path.stem, path.name)
                    continue
                self._conn.execute(path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------ experiments

    def create_experiment(self, *, experiment_id: str, slug: str, title: str, protocol_version: str,
                          source_sha256: str, task_bank_sha256: str | None, config: dict) -> dict:
        with self.transaction():
            existing = self.get_experiment(slug)
            if existing:
                if existing["source_sha256"] != source_sha256 or existing["task_bank_sha256"] != task_bank_sha256:
                    raise ValueError(
                        f"experiment {slug!r} already exists with a different source or task bank; "
                        "create a new experiment id rather than changing frozen inputs"
                    )
                return existing
            self.insert("experiments", {
                "experiment_id": experiment_id,
                "slug": slug,
                "title": title,
                "protocol_version": protocol_version,
                "source_sha256": source_sha256,
                "task_bank_sha256": task_bank_sha256,
                "config": config,
            })
        return self.get_experiment(slug)  # type: ignore[return-value]

    def get_experiment(self, ref: str) -> dict | None:
        return self.query_one(
            "SELECT * FROM experiments WHERE slug = ? OR CAST(experiment_id AS text) = ?", (ref, ref)
        )

    def list_experiments(self) -> list[dict]:
        return self.query("SELECT * FROM experiments ORDER BY created_at")

    # ------------------------------------------------------------------ sources

    def record_source(self, row: dict) -> dict:
        existing = self.get_source(row["source_sha256"])
        if existing:
            return existing
        self.insert("source_objects", row)
        return self.get_source(row["source_sha256"])  # type: ignore[return-value]

    def get_source(self, sha: str) -> dict | None:
        return self.query_one("SELECT * FROM source_objects WHERE source_sha256 = ?", (sha,))

    def list_sources(self) -> list[dict]:
        return self.query("SELECT * FROM source_objects ORDER BY ingested_at")

    # ------------------------------------------------------------------ runs

    def create_run(self, row: dict) -> tuple[dict, bool]:
        """Insert a queued run. Returns (run, created). Existing runs are returned untouched."""
        with self.transaction():
            existing = self.get_run(row["run_id"])
            if existing:
                return existing, False
            self.insert("runs", {**row, "status": "queued", "queued_at": iso_now()})
        return self.get_run(row["run_id"]), True  # type: ignore[return-value]

    def get_run(self, run_id: str) -> dict | None:
        return self.query_one("SELECT * FROM runs WHERE CAST(run_id AS text) = ?", (run_id,))

    def list_runs(self, experiment_id: str | None = None, status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM runs WHERE 1=1"
        params: list[Any] = []
        if experiment_id:
            sql += " AND CAST(experiment_id AS text) = ?"
            params.append(experiment_id)
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY timepoint, queued_at, task_id, arm, replicate_no"
        return self.query(sql, params)

    def transition_run(self, run_id: str, to_status: str, *, from_statuses: tuple[str, ...],
                       stop_reason: str | None = None, error: str | None = None) -> bool:
        sets = ["status = ?"]
        params: list[Any] = [to_status]
        if to_status == "running":
            sets.append("started_at = COALESCE(started_at, ?)")
            params.append(iso_now())
        if to_status in ("completed", "failed", "cancelled"):
            sets.append("finished_at = ?")
            params.append(iso_now())
        if stop_reason is not None:
            sets.append("stop_reason = ?")
            params.append(stop_reason)
        if error is not None:
            sets.append("error = ?")
            params.append(error[:4000])
        placeholders = ", ".join("?" for _ in from_statuses)
        sql = f"UPDATE runs SET {', '.join(sets)} WHERE CAST(run_id AS text) = ? AND status IN ({placeholders})"
        return self.execute(sql, [*params, run_id, *from_statuses]) == 1

    def claim_next_run(self, worker_id: str, experiment_id: str | None = None) -> dict | None:
        """Atomically move the oldest claimable queued run to running for this worker.

        A run in a memory scope waits until every earlier-timepoint run in that scope has finished
        (completed or cancelled) and any memory candidate it wrote has been approved: otherwise a
        timepoint-2 run would start without the memory the arm exists to test.
        """
        with self.transaction():
            sql = ("SELECT r.run_id FROM runs r WHERE r.status = 'queued' AND (r.memory_scope IS NULL OR NOT EXISTS ("
                   " SELECT 1 FROM runs p WHERE p.experiment_id = r.experiment_id AND p.memory_scope = r.memory_scope"
                   " AND p.timepoint < r.timepoint AND ("
                   "  p.status IN ('queued', 'running', 'paused', 'failed')"
                   "  OR (EXISTS (SELECT 1 FROM events c WHERE c.run_id = p.run_id AND c.event_type = 'memory_candidate')"
                   "      AND NOT EXISTS (SELECT 1 FROM events a WHERE a.run_id = p.run_id"
                   "                      AND a.event_type = 'memory_approved')))))")
            params: list[Any] = []
            if experiment_id:
                sql += " AND CAST(r.experiment_id AS text) = ?"
                params.append(experiment_id)
            # Earlier timepoints first: memory written at t1 must exist before t2 runs.
            sql += " ORDER BY r.timepoint, r.queued_at, r.task_id, r.arm, r.replicate_no LIMIT 1"
            if self.dialect == "postgres":
                sql += " FOR UPDATE OF r SKIP LOCKED"
            row = self.query_one(sql, params)
            if not row:
                return None
            self.execute(
                "UPDATE runs SET status = 'running', claimed_by = ?, heartbeat_at = ?, "
                "started_at = COALESCE(started_at, ?) WHERE CAST(run_id AS text) = ?",
                (worker_id, iso_now(), iso_now(), row["run_id"]),
            )
        return self.get_run(row["run_id"])

    def heartbeat(self, run_id: str, worker_id: str) -> None:
        self.execute(
            "UPDATE runs SET heartbeat_at = ? WHERE CAST(run_id AS text) = ? AND claimed_by = ?",
            (iso_now(), run_id, worker_id),
        )

    def requeue_stale(self, older_than_iso: str) -> int:
        """Return interrupted runs (stale heartbeat) to the queue. They resume idempotently."""
        return self.execute(
            "UPDATE runs SET status = 'queued', claimed_by = NULL "
            "WHERE status = 'running' AND (heartbeat_at IS NULL OR heartbeat_at < ?)",
            (older_than_iso,),
        )

    def requeue_run(self, run_id: str) -> bool:
        return self.execute(
            "UPDATE runs SET status = 'queued', claimed_by = NULL, finished_at = NULL, error = NULL, "
            "stop_reason = NULL WHERE CAST(run_id AS text) = ? AND status = 'failed'",
            (run_id,),
        ) == 1

    # ------------------------------------------------------------------ events

    def get_event_by_step(self, run_id: str, step_key: str) -> dict | None:
        return self.query_one(
            "SELECT * FROM events WHERE CAST(run_id AS text) = ? AND step_key = ?", (run_id, step_key)
        )

    def get_event(self, event_id: str) -> dict | None:
        return self.query_one("SELECT * FROM events WHERE CAST(event_id AS text) = ?", (event_id,))

    def insert_event(self, row: dict) -> dict:
        """Insert with the next per-run sequence number. Idempotent on (run_id, step_key)."""
        with self.transaction():
            if row.get("step_key"):
                existing = self.get_event_by_step(row["run_id"], row["step_key"])
                if existing:
                    return existing
            nxt = self.query_one(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM events WHERE CAST(run_id AS text) = ?",
                (row["run_id"],),
            )
            self.insert("events", {**row, "seq": int(nxt["n"]), "created_at": iso_now()})
        return self.get_event(row["event_id"])  # type: ignore[return-value]

    def list_events(self, run_id: str | None = None, experiment_id: str | None = None,
                    visibility: tuple[str, ...] | None = None) -> list[dict]:
        sql = "SELECT e.* FROM events e JOIN runs r ON r.run_id = e.run_id WHERE 1=1"
        params: list[Any] = []
        if run_id:
            sql += " AND CAST(e.run_id AS text) = ?"
            params.append(run_id)
        if experiment_id:
            sql += " AND CAST(r.experiment_id AS text) = ?"
            params.append(experiment_id)
        if visibility:
            sql += f" AND e.visibility IN ({', '.join('?' for _ in visibility)})"
            params.extend(visibility)
        sql += " ORDER BY r.queued_at, e.run_id, e.seq"
        return self.query(sql, params)

    # ------------------------------------------------------------------ scores

    def insert_score(self, row: dict) -> None:
        self.insert("scores", {"score_id": new_id(), "created_at": iso_now(), **row})

    def list_scores(self, run_id: str | None = None, experiment_id: str | None = None) -> list[dict]:
        sql = ("SELECT s.*, r.arm, r.population, r.task_id, r.replicate_no, r.timepoint, r.status AS run_status "
               "FROM scores s JOIN runs r ON r.run_id = s.run_id WHERE 1=1")
        params: list[Any] = []
        if run_id:
            sql += " AND CAST(s.run_id AS text) = ?"
            params.append(run_id)
        if experiment_id:
            sql += " AND CAST(r.experiment_id AS text) = ?"
            params.append(experiment_id)
        sql += " ORDER BY s.created_at"
        return self.query(sql, params)

    # ------------------------------------------------------------------ memory

    def next_memory_version(self, experiment_id: str, scope: str) -> int:
        row = self.query_one(
            "SELECT COALESCE(MAX(memory_version), 0) + 1 AS n FROM memory_items "
            "WHERE CAST(experiment_id AS text) = ? AND scope = ?",
            (experiment_id, scope),
        )
        return int(row["n"])

    def insert_memory_item(self, row: dict) -> dict:
        with self.transaction():
            if row.get("run_id"):
                existing = self.query_one(
                    "SELECT * FROM memory_items WHERE CAST(run_id AS text) = ? AND scope = ?",
                    (row["run_id"], row["scope"]),
                )
                if existing:
                    return existing
            version = self.next_memory_version(row["experiment_id"], row["scope"])
            self.insert("memory_items", {**row, "memory_version": version, "created_at": iso_now()})
        return self.query_one("SELECT * FROM memory_items WHERE CAST(memory_id AS text) = ?", (row["memory_id"],))  # type: ignore[return-value]

    def list_memory(self, experiment_id: str, scope: str, *, before_version: int | None = None) -> list[dict]:
        """Memory items visible in a scope: after the latest reset, optionally capped."""
        reset = self.query_one(
            "SELECT MAX(after_version) AS v FROM memory_resets WHERE CAST(experiment_id AS text) = ? AND scope = ?",
            (experiment_id, scope),
        )
        floor = int(reset["v"]) if reset and reset["v"] is not None else 0
        sql = ("SELECT * FROM memory_items WHERE CAST(experiment_id AS text) = ? AND scope = ? "
               "AND namespace = 'agent_memory' AND memory_version > ?")
        params: list[Any] = [experiment_id, scope, floor]
        if before_version is not None:
            sql += " AND memory_version < ?"
            params.append(before_version)
        return self.query(sql + " ORDER BY memory_version", params)

    def reset_memory(self, experiment_id: str, scope: str, reason: str, actor: str) -> dict:
        with self.transaction():
            current = self.next_memory_version(experiment_id, scope) - 1
            row = {"reset_id": new_id(), "experiment_id": experiment_id, "scope": scope,
                   "after_version": current, "reason": reason, "actor": actor, "created_at": iso_now()}
            self.insert("memory_resets", row)
        return row

    # ------------------------------------------------------------------ operator actions

    def log_action(self, action: str, target: str, actor: str, details: dict | None = None) -> None:
        self.insert("operator_actions", {
            "action_id": new_id(), "action": action, "target": target, "actor": actor,
            "details": details or {}, "created_at": iso_now(),
        })

    def list_actions(self) -> list[dict]:
        return self.query("SELECT * FROM operator_actions ORDER BY created_at")

    def admin_delete_events(self, run_id: str, actor: str, reason: str) -> int:
        """Privacy/legal deletion of a run's events, scores, submissions, memory rows and annotations.

        Requires the admin database role in PostgreSQL. Logged before it happens.
        """
        self.log_action("privacy_delete", run_id, actor, {"reason": reason})
        with self.transaction():
            if self.dialect == "sqlite":
                self.execute("INSERT INTO admin_unlock (token) VALUES (?)", (new_id(),))
            else:
                self.execute("SET LOCAL parley.admin_delete = 'on'")
            n = self.execute("DELETE FROM scores WHERE CAST(run_id AS text) = ?", (run_id,))
            # Submissions hold the run's answers: they go too (their objects are removed by the caller).
            n += self.execute("DELETE FROM submissions WHERE CAST(run_id AS text) = ?", (run_id,))
            # Annotations on the run, its events and its memory items: an operator's note can quote
            # what is being deleted. Before the rows they point at, so the targets can still be found.
            n += self.execute(
                "DELETE FROM annotations WHERE (target_kind = 'run' AND target_ref = ?)"
                " OR (target_kind = 'event' AND target_ref IN"
                " (SELECT CAST(event_id AS text) FROM events WHERE CAST(run_id AS text) = ?))"
                " OR (target_kind = 'memory_item' AND target_ref IN"
                " (SELECT CAST(memory_id AS text) FROM memory_items WHERE CAST(run_id AS text) = ?))",
                (run_id, run_id, run_id))
            n += self.execute("DELETE FROM memory_items WHERE CAST(run_id AS text) = ?", (run_id,))
            n += self.execute("DELETE FROM events WHERE CAST(run_id AS text) = ?", (run_id,))
            if self.dialect == "sqlite":
                self.execute("DELETE FROM admin_unlock")
        return n


    # ------------------------------------------------------------------ submissions (blinded)

    def insert_submission(self, row: dict) -> dict:
        with self.transaction():
            existing = self.query_one(
                "SELECT * FROM submissions WHERE CAST(run_id AS text) = ? AND kind = ?", (row["run_id"], row["kind"])
            )
            if existing:
                return existing
            self.insert("submissions", {**row, "created_at": iso_now()})
        return self.get_submission(row["submission_id"])  # type: ignore[return-value]

    def get_submission(self, submission_id: str) -> dict | None:
        return self.query_one("SELECT * FROM submissions WHERE CAST(submission_id AS text) = ?", (submission_id,))

    def list_submissions(self, experiment_id: str | None = None, needs_human: bool | None = None) -> list[dict]:
        sql = "SELECT s.* FROM submissions s JOIN runs r ON r.run_id = s.run_id WHERE 1=1"
        params: list[Any] = []
        if experiment_id:
            sql += " AND CAST(r.experiment_id AS text) = ?"
            params.append(experiment_id)
        if needs_human is not None:
            sql += " AND s.needs_human = ?"
            params.append(needs_human)
        # Order by submission id: arbitrary with respect to arm and model, so the queue leaks nothing.
        return self.query(sql + " ORDER BY s.submission_id", params)

    # ------------------------------------------------------------------ annotations (human enrichment)

    def insert_annotation(self, row: dict) -> dict:
        annotation_id = new_id()
        self.insert("annotations", {"annotation_id": annotation_id, "created_at": iso_now(), **row})
        return self.query_one("SELECT * FROM annotations WHERE CAST(annotation_id AS text) = ?",  # type: ignore[return-value]
                              (row.get("annotation_id", annotation_id),))

    def list_annotations(self, target_kind: str | None = None, target_ref: str | None = None,
                         experiment_id: str | None = None, agent_visible: bool | None = None) -> list[dict]:
        sql = "SELECT * FROM annotations WHERE 1=1"
        params: list[Any] = []
        if target_kind:
            sql += " AND target_kind = ?"
            params.append(target_kind)
        if target_ref:
            sql += " AND target_ref = ?"
            params.append(target_ref)
        if experiment_id:
            sql += " AND (CAST(experiment_id AS text) = ? OR experiment_id IS NULL)"
            params.append(experiment_id)
        if agent_visible is not None:
            sql += " AND agent_visible = ?"
            params.append(agent_visible)
        return self.query(sql + " ORDER BY created_at", params)


def db_from_env() -> LabDB:
    return LabDB(os.environ.get("PARLEY_DATABASE_URL", "sqlite:///./var/parley.db"))
