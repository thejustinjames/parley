"""The swarm tool: consultations over HTTP, behind a switch and a token of their own."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from parley.adapters.mock import MockAdapter
from parley.api import create_app
from parley.lab import Lab

from .conftest import agent_json


@pytest.fixture
def swarm(lab, monkeypatch, tmp_path):
    monkeypatch.setenv("PARLEY_API_TOKEN", "t0ken")
    monkeypatch.setenv("PARLEY_ADMIN_TOKEN", "adm1n")
    monkeypatch.setenv("PARLEY_SWARM_TOKEN", "sw4rm")
    monkeypatch.setenv("PARLEY_SWARM_TOOL", "1")
    monkeypatch.setenv("PARLEY_SWARM_POPULATION", "frontier")
    monkeypatch.setenv("PARLEY_CONSULT_DIR", str(tmp_path / "consult"))
    monkeypatch.delenv("PARLEY_DEV_NO_AUTH", raising=False)
    MockAdapter.responders["test"] = lambda spec, req: agent_json("42")
    for specs in lab.registry.populations.values():
        for s in specs:
            s.mock_script = "test"
    c = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry)))
    c.headers.update({"Authorization": "Bearer sw4rm", "X-Operator": "test-swarm"})
    return c


def test_off_by_default(lab, monkeypatch):
    monkeypatch.setenv("PARLEY_SWARM_TOKEN", "sw4rm")
    monkeypatch.delenv("PARLEY_SWARM_TOOL", raising=False)
    c = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry)))
    r = c.get("/api/swarm/status", headers={"Authorization": "Bearer sw4rm"})
    assert r.status_code == 404


def test_the_swarm_token_reaches_only_swarm_routes(swarm):
    assert swarm.get("/api/swarm/status").status_code == 200
    assert swarm.get("/api/experiments").status_code == 401
    assert swarm.get("/api/runs").status_code == 401


def test_a_consultation_runs_and_answers_without_scores_or_memory(lab, swarm):
    r = swarm.post("/api/swarm/consultations", json={
        "question": "What is six times seven?", "mode": "debate", "rounds_max": 1, "wait_s": 30,
        "materials": [{"label": "note", "text": "Some context."}]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "completed", d
    assert "42" in d["answer"]["answer"]
    assert d["usage"]["model_calls"] >= 3 and d["models"]
    run_id = d["run_id"]
    assert not lab.db.list_scores(run_id=run_id)
    assert not lab.db.list_submissions(None)
    # Kept out of the study list unless asked for.
    op = {"Authorization": "Bearer t0ken"}
    assert all(e["slug"] != d["consultation_id"] for e in swarm.get("/api/experiments", headers=op).json())
    assert any(e["slug"] == d["consultation_id"]
               for e in swarm.get("/api/experiments?include_consultations=true", headers=op).json())
    again = swarm.get(f"/api/swarm/consultations/{d['consultation_id']}").json()
    assert again["answer"] == d["answer"]


def test_refusals(swarm):
    assert swarm.post("/api/swarm/consultations", json={"question": "x", "mode": "debate_memory"}).status_code == 422
    assert swarm.post("/api/swarm/consultations",
                      json={"question": "x", "population": "nowhere"}).status_code == 422
    assert swarm.get("/api/swarm/consultations/consult-nope").status_code == 404


def test_the_caller_cannot_raise_the_cost_cap(lab, swarm, monkeypatch):
    monkeypatch.setenv("PARLEY_SWARM_MAX_USD", "0.5")
    r = swarm.post("/api/swarm/consultations",
                   json={"question": "q", "mode": "solo", "wait_s": 30, "budgets": {"max_usd_per_run": 99}})
    # Unknown fields are ignored by the request model; the cap comes from the operator's setting.
    d = r.json()
    exp = lab.db.get_experiment(d["consultation_id"])
    assert exp["config"]["budgets"]["max_usd_per_run"] == 0.5


def test_mcp_client_through_the_routes(swarm):
    """The MCP server's client against the real routes, and its tools registered."""
    import asyncio

    import httpx

    from parley.swarm_mcp import SwarmClient, build_server

    async def go():
        transport = httpx.ASGITransport(app=swarm.app)
        client = SwarmClient("http://parley", "sw4rm", transport=transport)
        st = await client.status()
        assert st["enabled"] and "swarm" in st["modes"]
        d = await client.deliberate("What is six times seven?", mode="ensemble", wait_s=20)
        assert d["status"] == "completed" and "42" in d["answer"]["answer"]
        server = build_server(client)
        names = {t.name for t in await server.list_tools()}
        assert names == {"deliberate", "get_deliberation", "swarm_status"}

    asyncio.run(go())
