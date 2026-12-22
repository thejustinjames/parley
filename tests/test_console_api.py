import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from parley.api import create_app
from parley.lab import Lab

from .conftest import agent_json


@pytest.fixture
def client(lab, monkeypatch):
    monkeypatch.setenv("PARLEY_API_TOKEN", "t0ken")
    monkeypatch.setenv("PARLEY_ADMIN_TOKEN", "adm1n")
    monkeypatch.delenv("PARLEY_DEV_NO_AUTH", raising=False)
    c = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry)))
    c.headers.update({"Authorization": "Bearer t0ken", "X-Operator": "ada"})
    return c


def stubborn(spec, req):
    return agent_json({"mock-f1": "one", "mock-f2": "two", "mock-f3": "three"}[spec.agent_id])


def test_auth_is_required(lab, client):
    bare = TestClient(client.app)
    assert bare.get("/api/overview").status_code == 401
    assert bare.get("/api/overview", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/overview").status_code == 200
    assert client.get("/").status_code == 200  # console shell is static; its data calls need the token


def shifting(spec, req):
    # Answers change every round, so the debate never converges early.
    return agent_json(f"{spec.agent_id}-round-{req.metadata.get('round')}")


def test_step_through_facilitation(lab, client):
    orch = lab.orchestrator(shifting)
    orch.plan(lab.config(arms=["debate_memory"], rounds_max=3,
                         facilitation={"pause_after_each_round": True},
                         memory={"require_human_approval": True}), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "paused"

    r = client.post(f"/api/runs/{run['run_id']}/facilitate", json={"text": "Consider the aliasing of lists."})
    assert r.status_code == 200
    assert client.post(f"/api/runs/{run['run_id']}/continue").json()["status"] == "queued"
    asyncio.run(orch.work(lab.bank))
    assert lab.db.get_run(run["run_id"])["status"] == "paused"  # waits again after round 2

    # The note is in every later context, labelled as human-written.
    detail = client.get(f"/api/runs/{run['run_id']}").json()
    later = [e for e in detail["events"] if e["event_type"] == "context_snapshot" and e["round"] == 2]
    assert later and all("aliasing of lists" in e["payload"]["messages"][0]["content"] for e in later)
    assert all("Facilitator notes" in e["payload"]["messages"][0]["content"] for e in later)

    client.post(f"/api/runs/{run['run_id']}/continue")
    asyncio.run(orch.work(lab.bank))
    assert lab.db.get_run(run["run_id"])["status"] == "completed"
    assert client.post(f"/api/runs/{run['run_id']}/approve-memory", json={}).status_code == 200

    # Facilitated runs are excluded from the primary report by default.
    exp = lab.db.get_experiment(run["experiment_id"])
    rep = client.get(f"/api/experiments/{exp['slug']}/report").json()
    assert run["run_id"] in rep["excluded_facilitated_runs"]
    actions = {a["action"] for a in client.get("/api/actions").json()}
    assert {"facilitator_message", "facilitator_continue", "approve_memory"} <= actions


def test_pause_resume_cancel(lab, client):
    orch = lab.orchestrator(stubborn)
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01", "tech-02"])
    runs = lab.db.list_runs()
    rid = runs[0]["run_id"]
    assert client.post(f"/api/runs/{rid}/pause").json()["status"] == "paused"
    asyncio.run(orch.work(lab.bank))
    assert lab.db.get_run(rid)["status"] == "paused"  # workers skip paused runs
    assert client.post(f"/api/runs/{rid}/resume").json()["status"] == "queued"
    assert client.post(f"/api/runs/{rid}/cancel").json()["status"] == "cancelled"
    assert client.post(f"/api/runs/{rid}/resume").status_code == 409


def test_annotations_never_edit_source(lab, client):
    sha = lab.source["source_sha256"]
    before = client.get(f"/api/sources/{sha}").json()
    r = client.post("/api/annotations", json={"target_kind": "source_turn", "target_ref": f"{sha}#turn-2",
                                              "kind": "correction", "body": "Probably 'capsule', not 'capsules'."})
    assert r.status_code == 200
    after = client.get(f"/api/sources/{sha}").json()
    assert [t["text"] for t in after["turns"]] == [t["text"] for t in before["turns"]]
    assert after["annotations"][0]["author"] == "ada"


def test_agent_visible_annotation_enters_context_only_when_enabled(lab, client):
    exp_cfg = lab.config(arms=["solo"], facilitation={"agent_visible_annotations": True})
    orch = lab.orchestrator(stubborn)
    orch.plan(exp_cfg, lab.bank, task_ids=["tech-01"])
    client.post("/api/annotations", json={"target_kind": "task", "target_ref": "tech-01", "kind": "context",
                                          "body": "HUMAN-CONTEXT-MARKER", "agent_visible": True,
                                          "experiment": exp_cfg.experiment_id})
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    ctx = [e for e in client.get(f"/api/runs/{run['run_id']}").json()["events"] if e["event_type"] == "context_snapshot"]
    assert "HUMAN-CONTEXT-MARKER" in ctx[0]["payload"]["messages"][0]["content"]
    assert "Human annotations" in ctx[0]["payload"]["messages"][0]["content"]


def test_private_export_needs_admin(lab, client):
    orch = lab.orchestrator(stubborn)
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    assert client.get("/api/exports/test-exp").status_code == 200
    assert client.get("/api/exports/test-exp?include_private=true").status_code == 403
    r = client.get("/api/exports/test-exp?include_private=true", headers={"Authorization": "Bearer adm1n"})
    assert r.status_code == 200
    assert client.post("/api/admin/privacy-delete", json={"run_id": "x", "reason": "a long enough reason"}).status_code == 403


def test_status_reports_what_is_ready(client):
    r = client.get("/api/status").json()
    assert r["summary"]["state"] in ("none", "ok", "partial", "down")
    assert r["summary"]["total"] == len([a for a in r["agents"] if a["provider"] != "mock"])
    assert TestClient(client.app).get("/api/status").status_code == 401


def test_chat_log_streams_agent_messages_after_a_cursor(lab, client):
    orch = lab.orchestrator(stubborn)
    orch.plan(lab.config(arms=["debate"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    r = client.get("/api/chat").json()
    types = [e["event_type"] for e in r["events"]]
    assert "agent_message" in types and "final_answer" in types and "run_started" in types
    assert "evaluation_mapping" not in types and "context_snapshot" not in types
    msg = next(e for e in r["events"] if e["event_type"] == "agent_message")
    assert msg["agent_id"] in ("mock-f1", "mock-f2", "mock-f3") and msg["model_id"] in r["models"]
    assert msg["content"]["answer"] in ("one", "two", "three") and msg["arm"] == "debate", msg
    assert r["pending"] == []  # nothing is mid-call once the run has finished
    assert client.get("/api/chat", params={"after": r["cursor"]}).json()["events"] == []
    later = client.get("/api/chat", params={"after": r["events"][-3]["created_at"] + "|" + r["events"][-3]["event_id"]}).json()
    assert [e["event_id"] for e in later["events"]] == [e["event_id"] for e in r["events"][-2:]]
    assert client.get("/api/chat", params={"experiment": "nope"}).status_code == 404
