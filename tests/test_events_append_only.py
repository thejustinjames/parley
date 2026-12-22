import asyncio

import pytest

from parley.events import EventLog
from parley.models import ORCHESTRATOR
from parley.storage import AppendOnlyViolation, ObjectExistsError, ObjectIntegrityError


def _one_run(lab):
    orch = lab.orchestrator()
    res = orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    run = lab.db.list_runs(res["experiment"]["experiment_id"])[0]
    return orch, res["experiment"], run


def test_events_cannot_be_updated_or_deleted(lab):
    orch, exp, run = _one_run(lab)
    log = EventLog(lab.db, lab.objects, exp["slug"])
    ev = log.append(run["run_id"], "note", ORCHESTRATOR, {"x": 1})
    with pytest.raises(AppendOnlyViolation):
        lab.db.execute("UPDATE events SET event_type = 'tampered' WHERE event_id = ?", (ev.event_id,))
    with pytest.raises(AppendOnlyViolation):
        lab.db.execute("DELETE FROM events WHERE event_id = ?", (ev.event_id,))
    assert lab.db.get_event(ev.event_id)["event_type"] == "note"


def test_scores_memory_and_sources_are_append_only(lab):
    with pytest.raises(AppendOnlyViolation):
        lab.db.execute("UPDATE source_objects SET kind = 'handover'")
    with pytest.raises(AppendOnlyViolation):
        lab.db.execute("DELETE FROM source_objects")
    orch, exp, run = _one_run(lab)
    asyncio.run(orch.work(lab.bank))
    assert lab.db.list_scores(run_id=run["run_id"])
    with pytest.raises(AppendOnlyViolation):
        lab.db.execute("UPDATE scores SET value = 1.0")


def test_objects_are_write_once_and_tampering_is_detected(lab):
    orch, exp, run = _one_run(lab)
    log = EventLog(lab.db, lab.objects, exp["slug"])
    ev = log.append(run["run_id"], "note", ORCHESTRATOR, {"x": 1})
    key = ev.row["payload_object_key"]
    with pytest.raises(ObjectExistsError):
        lab.objects.put(key, b'{"x":2}')
    # Simulate tampering below the API (e.g. someone with filesystem access).
    path = lab.objects.root / key
    path.chmod(0o644)
    path.write_bytes(b'{"x":2}')
    with pytest.raises(ObjectIntegrityError):
        log.get(ev.event_id)
    assert log.verify_run(run["run_id"])


def test_step_key_makes_appends_idempotent(lab):
    orch, exp, run = _one_run(lab)
    log = EventLog(lab.db, lab.objects, exp["slug"])
    a = log.append(run["run_id"], "note", ORCHESTRATOR, {"x": 1}, step_key="s1")
    b = log.append(run["run_id"], "note", ORCHESTRATOR, {"x": 999}, step_key="s1")
    assert a.event_id == b.event_id and b.payload == {"x": 1}
    seqs = [e["seq"] for e in lab.db.list_events(run_id=run["run_id"])]
    assert seqs == list(range(1, len(seqs) + 1))


def test_admin_privacy_delete_is_logged(lab):
    orch, exp, run = _one_run(lab)
    asyncio.run(orch.work(lab.bank))
    n = lab.db.admin_delete_events(run["run_id"], "tester", "data subject request")
    assert n > 0
    assert not lab.db.list_events(run_id=run["run_id"])
    assert any(a["action"] == "privacy_delete" for a in lab.db.list_actions())
    # The unlock is gone again: ordinary deletes are refused.
    log = EventLog(lab.db, lab.objects, exp["slug"])
    ev = log.append(run["run_id"], "note", ORCHESTRATOR, {})
    with pytest.raises(AppendOnlyViolation):
        lab.db.execute("DELETE FROM events WHERE event_id = ?", (ev.event_id,))


def test_postgres_app_role_cannot_update_or_delete(lab):
    if lab.db.dialect != "postgres":
        pytest.skip("authorisation-layer check needs PostgreSQL (set PARLEY_TEST_PG_DSN)")
    import psycopg

    orch, exp, run = _one_run(lab)
    log = EventLog(lab.db, lab.objects, exp["slug"])
    ev = log.append(run["run_id"], "note", ORCHESTRATOR, {"x": 1})
    with lab.db.transaction():
        lab.db.execute("SET LOCAL ROLE parley_app")
        assert lab.db.query_one("SELECT count(*) AS n FROM events")["n"] >= 1  # SELECT allowed
    for sql in ("UPDATE events SET event_type = 'x'", "DELETE FROM events", "TRUNCATE events"):
        with pytest.raises((psycopg.errors.InsufficientPrivilege, AppendOnlyViolation)):
            with lab.db.transaction():
                lab.db.execute("SET LOCAL ROLE parley_app")
                lab.db.execute(sql)
    # Even the owner is stopped by the trigger without the admin flag.
    with pytest.raises(AppendOnlyViolation):
        lab.db.execute("DELETE FROM events WHERE event_id = ?", (ev.event_id,))
