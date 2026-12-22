"""The issues left open after the December 2026 review: the in-process worker, the limit table,
judge identity, and annotations under privacy deletion."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient

from parley import limits
from parley.api import create_app
from parley.lab import Lab

from .conftest import agent_json

JUDGE_TOKEN = "j" * 30
OTHER_JUDGE_TOKEN = "k" * 30


@pytest.fixture
def client(lab, monkeypatch):
    monkeypatch.setenv("PARLEY_API_TOKEN", "t0ken")
    monkeypatch.setenv("PARLEY_ADMIN_TOKEN", "adm1n")
    monkeypatch.delenv("PARLEY_DEV_NO_AUTH", raising=False)
    monkeypatch.delenv("PARLEY_JUDGE_TOKENS", raising=False)
    c = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry)))
    c.headers.update({"Authorization": "Bearer t0ken", "X-Operator": "ada"})
    return c


def _one_scored_run(lab, arm="solo"):
    orch = lab.orchestrator(lambda s, r: agent_json("some prose answer"))
    orch.plan(lab.config(arms=[arm]), lab.bank, task_ids=["ctx-01"])
    asyncio.run(orch.work(lab.bank))
    return lab.db.list_runs()[0]


# ---------------------------------------------------------------- the in-process worker


def test_the_console_worker_runs_off_the_request_loop(lab, client):
    threads = set()

    def answer(spec, req):
        threads.add(threading.current_thread().name)
        time.sleep(0.2)  # a blocking stretch, as a synchronous database call or a subprocess would be
        return agent_json("4")

    orch = lab.orchestrator(answer)
    orch.plan(lab.config(arms=["solo"], replicates=2), lab.bank, task_ids=["tech-01"])
    client.app.state.lab.adapter_factory = orch.adapter_factory
    r = client.post("/api/experiments/test-exp/worker")
    assert r.status_code == 200 and r.json()["running"]
    # The console answers while the worker is busy.
    t0 = time.monotonic()
    assert client.get("/api/health").status_code == 200
    assert time.monotonic() - t0 < 0.15
    for _ in range(100):
        if not client.app.state.lab.worker.running:
            break
        time.sleep(0.05)
    assert threads == {"parley-background"}
    assert {r["status"] for r in lab.db.list_runs()} == {"completed"}


def test_the_limit_table_forgets_finished_loops():
    async def take():
        async with limits.endpoint_slot("e", 1, "m", 1):
            pass

    for _ in range(5):
        asyncio.run(take())
    live = [k for k, (ref, _) in limits._SEMAPHORES.items() if ref() is not None and not ref().is_closed()]
    assert len(limits._SEMAPHORES) <= 2 and not live


# ---------------------------------------------------------------- judge identity


def test_judge_tokens_name_the_judge_and_reach_only_judging(lab, client, monkeypatch):
    monkeypatch.setenv("PARLEY_JUDGE_TOKENS", f"alice:{JUDGE_TOKEN},bob:{OTHER_JUDGE_TOKEN},bad:short")
    run = _one_scored_run(lab)
    judge = {"Authorization": f"Bearer {JUDGE_TOKEN}", "X-Operator": "bob"}  # the header is ignored
    assert client.get("/api/whoami", headers=judge).json() == {
        "name": "alice", "admin": False, "judge": True, "role": "judge", "judge_tokens_in_use": True}
    assert client.get("/api/experiments", headers=judge).status_code == 200
    assert client.get("/api/experiments/test-exp/tasks", headers=judge).status_code == 200
    queue = client.get("/api/judging/queue?scope=all", headers=judge).json()
    assert queue
    for path in ("/api/runs", f"/api/runs/{run['run_id']}", "/api/chat", "/api/overview", "/api/judging/reconcile"):
        assert client.get(path, headers=judge).status_code == 403, path
    assert client.get("/api/experiments/test-exp/tasks?include_private=true", headers=judge).status_code == 403
    sid = queue[0]["submission_id"]
    # With judge tokens in use, an operator token cannot record a judgment under a typed name.
    assert client.post(f"/api/judging/{sid}", json={"value": 1.0}).status_code == 403
    assert client.post(f"/api/judging/{sid}", json={"value": 1.0}, headers=judge).status_code == 200
    rows = [s for s in lab.db.list_scores(run_id=run["run_id"]) if s["evaluator_id"].startswith("human:")]
    assert [r["evaluator_id"] for r in rows] == ["human:alice"]
    assert rows[0]["evidence"]["identity"] == "token"


def test_without_judge_tokens_judging_works_as_before(lab, client):
    _one_scored_run(lab)
    sid = client.get("/api/judging/queue?scope=all").json()[0]["submission_id"]
    assert client.post(f"/api/judging/{sid}", json={"value": 0.5}).status_code == 200
    assert client.get("/api/whoami").json()["role"] == "operator"


# ---------------------------------------------------------------- privacy deletion


def test_privacy_delete_removes_annotations_and_objects(lab, client):
    run = _one_scored_run(lab)
    other = lab.orchestrator(lambda s, r: agent_json("x"))
    other.plan(lab.config(experiment_id="other-exp", arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(other.work(lab.bank))
    other_run = next(r for r in lab.db.list_runs() if r["run_id"] != run["run_id"])
    event = lab.db.list_events(run_id=run["run_id"])[0]
    for kind, ref in (("run", run["run_id"]), ("event", event["event_id"]), ("run", other_run["run_id"])):
        client.post("/api/annotations", json={"target_kind": kind, "target_ref": ref, "kind": "note",
                                              "body": "quotes the answer"})
    keys = [s["payload_object_key"] for s in lab.db.query(
        "SELECT payload_object_key FROM submissions WHERE CAST(run_id AS text) = ?", (run["run_id"],))]
    r = client.post("/api/admin/privacy-delete", json={"run_id": run["run_id"], "reason": "data subject request"},
                    headers={"Authorization": "Bearer adm1n"})
    assert r.status_code == 200, r.text
    left = lab.db.list_annotations()
    assert [a["target_ref"] for a in left] == [other_run["run_id"]], "only the other run's note may remain"
    assert not lab.db.query("SELECT 1 FROM submissions WHERE CAST(run_id AS text) = ?", (run["run_id"],))
    assert len(keys) == 2 and not any(lab.objects.exists(k) for k in keys)  # this run's blind submissions
