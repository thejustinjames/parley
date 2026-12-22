"""The harness against fake model gateways: a GPU host that swaps models, and a router that loads and evicts them."""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from parley import orchestrator as orch_mod
from parley.adapters.local import LocalAdapter
from parley.config import AgentSpec, EndpointSpec, ModelRegistry, load_registry
from parley.models import ModelRequest, classify_http_error
from parley.orchestrator import Orchestrator
from parley.preflight import preflight

from .conftest import REPO, agent_json


def fake_gateway(*, served: list[str], cap: int | None = None, script=None, reported_model=None, delay=0.02):
    """An OpenAI-compatible gateway. `script(n)` may return a JSONResponse to fail call n."""
    app = FastAPI()
    state = {"inflight": 0, "max_inflight": 0, "calls": 0, "bodies": []}

    @app.get("/v1/models")
    async def models():
        return {"data": [{"id": m} for m in served]}

    @app.post("/v1/chat/completions")
    async def chat(req: Request):
        body = await req.json()
        state["calls"] += 1
        state["bodies"].append(body)
        if script and (r := script(state["calls"])) is not None:
            return r
        if cap is not None and state["inflight"] >= cap:
            return JSONResponse({"error": {"message": "max parallel requests"}}, 429, headers={"Retry-After": "0"})
        state["inflight"] += 1
        state["max_inflight"] = max(state["max_inflight"], state["inflight"])
        try:
            await asyncio.sleep(delay)
        finally:
            state["inflight"] -= 1
        return {"id": f"c{state['calls']}", "model": reported_model or body["model"],
                "choices": [{"finish_reason": "stop", "message": {
                    "content": agent_json("4"), "reasoning_content": "SECRET-REASONING"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 60}}

    return app, state


def spec(agent_id, model, family, endpoint="gw", **kw):
    return AgentSpec(agent_id=agent_id, provider="local", endpoint=endpoint, model_id=model, family=family, **kw)


def registry(ep: EndpointSpec, agents: list[AgentSpec]) -> ModelRegistry:
    return ModelRegistry(endpoints={"gw": ep}, populations={"local": agents})


@pytest.fixture(autouse=True)
def no_network_snapshot(monkeypatch):
    async def fake(name, ep, ttl_s=60.0):
        return {"host": ep.host, "base_url": ep.base_url, "models": [], "topology": None, "error": None}
    monkeypatch.setattr(orch_mod, "endpoint_snapshot", fake)


def test_error_classification():
    assert classify_http_error(429, "", "3").kind == "rate_limited"
    assert classify_http_error(429, "", "3").retry_after == 3.0
    assert classify_http_error(503, "memguard: not enough memory to load gpt-oss", None).kind == "load_refused"
    assert classify_http_error(503, "bad gateway", None).kind == "unavailable"
    e = classify_http_error(403, "Forbidden", None)
    assert e.kind == "auth" and not e.retryable and "allowlist" in str(e)
    assert not classify_http_error(400, "", None).retryable


def test_concurrency_cap_keeps_harness_under_the_gateway_limit():
    app, state = fake_gateway(served=["m"], cap=2, delay=0.05)
    ep = EndpointSpec(base_url="http://gw/v1", max_concurrency=2)
    adapter = LocalAdapter(spec("a", "m", "x"), ("gw", ep), transport=httpx.ASGITransport(app=app))

    async def go():
        req = ModelRequest(model_id="m", messages=[{"role": "user", "content": "hi"}], max_output_tokens=10,
                           temperature=None, seed=None)
        return await asyncio.gather(*[adapter.generate(req) for _ in range(6)])

    replies = asyncio.run(go())
    assert len(replies) == 6 and state["max_inflight"] <= 2  # no 429s were provoked


def test_reasoning_is_kept_out_of_the_answer_and_effort_is_sent():
    app, state = fake_gateway(served=["model-a"])
    ep = EndpointSpec(base_url="http://gw/v1")
    adapter = LocalAdapter(spec("a", "model-a", "openai", effort="low"), ("gw", ep),
                           transport=httpx.ASGITransport(app=app))
    req = ModelRequest(model_id="model-a", messages=[{"role": "user", "content": "x"}], max_output_tokens=10,
                       temperature=0.2, seed=1)
    reply = asyncio.run(adapter.generate(req))
    assert "SECRET-REASONING" not in reply.text
    assert state["bodies"][0]["reasoning_effort"] == "low"
    assert reply.raw_usage["reasoning_chars"] > 0 and reply.raw_usage["tokens_per_s"]


def _orch(lab, app, reg, **kw):
    transport = httpx.ASGITransport(app=app)
    return Orchestrator(lab.db, lab.objects, reg,
                        adapter_factory=lambda s, ep: LocalAdapter(s, ep, transport=transport), **kw)


def test_memguard_refusal_is_retried_then_succeeds(lab):
    refused = {"n": 0}

    def script(n):
        if refused["n"] < 2:
            refused["n"] += 1
            return JSONResponse({"error": {"message": "memguard: not enough memory to load qwen"}}, 503)
        return None

    app, _ = fake_gateway(served=["m"], script=script)
    reg = registry(EndpointSpec(base_url="http://gw/v1", max_concurrency=1), [spec("a", "m", "x")])
    orch = _orch(lab, app, reg)
    orch.plan(lab.config(arms=["solo"], populations=["local"], solo_agent={"local": "a"}), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "completed", run
    kinds = [e for e in lab.db.list_events(run_id=run["run_id"]) if e["event_type"] == "transport_error"]
    assert len(kinds) == 2


def test_circuit_breaker_stops_the_worker_when_an_endpoint_is_down(lab):
    app, _ = fake_gateway(served=["m"], script=lambda n: JSONResponse({"error": "studio mode"}, 502))
    reg = registry(EndpointSpec(base_url="http://gw/v1", retry_max_wait_s=0), [spec("a", "m", "x")])
    orch = _orch(lab, app, reg)
    orch.plan(lab.config(arms=["solo"], populations=["local"], solo_agent={"local": "a"},
                         parsing={"max_transport_retries": 1, "max_consecutive_failed_runs": 3}), lab.bank)
    asyncio.run(orch.work(lab.bank))
    statuses = [r["status"] for r in lab.db.list_runs()]
    assert statuses.count("failed") == 3 and statuses.count("queued") == 18
    assert orch.halted and "consecutive" in orch.halted
    failed = [r for r in lab.db.list_runs() if r["status"] == "failed"]
    assert all(r["stop_reason"].startswith("transport:unavailable") for r in failed)


def test_gateway_serving_a_different_model_fails_the_run(lab):
    app, _ = fake_gateway(served=["model-b"], reported_model="model-a")
    reg = registry(EndpointSpec(base_url="http://gw/v1"), [spec("a", "model-b", "deepseek")])
    orch = _orch(lab, app, reg)
    orch.plan(lab.config(arms=["solo"], populations=["local"], solo_agent={"local": "a"}), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "failed" and "mismatch" in run["stop_reason"]


def test_slow_replies_are_flagged(lab):
    app, _ = fake_gateway(served=["m"], delay=0.2)
    reg = registry(EndpointSpec(base_url="http://gw/v1"), [spec("a", "m", "x", min_tokens_per_s=10_000)])
    orch = _orch(lab, app, reg)
    orch.plan(lab.config(arms=["solo"], populations=["local"], solo_agent={"local": "a"}), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "completed"
    assert any(e["event_type"] == "slow_inference" for e in lab.db.list_events(run_id=run["run_id"]))


def test_preflight_refuses_a_model_that_is_not_served():
    app, _ = fake_gateway(served=["model-b"])
    reg = registry(EndpointSpec(base_url="http://gw/v1", single_model=True),
                   [spec("a", "model-a", "openai"), spec("b", "model-b", "openai")])
    rep = asyncio.run(preflight(reg, transport=httpx.ASGITransport(app=app)))
    assert not rep["ok"]
    bad = {a["agent_id"]: a["problem"] for a in rep["agents"] if not a["ok"]}
    assert set(bad) == {"a"} and "model-b" in bad["a"]
    assert any("weight family" in w for w in rep["warnings"])
    assert any("one model at a time" in w for w in rep["warnings"])



def test_run_config_records_endpoint_settings_without_keys(lab, monkeypatch):
    monkeypatch.setenv("GW_KEY", "super-secret-key")
    app, state = fake_gateway(served=["m"])
    reg = registry(EndpointSpec(base_url="http://gw/v1", api_key_env="GW_KEY"), [spec("a", "m", "x")])
    orch = _orch(lab, app, reg)
    orch.plan(lab.config(arms=["solo"], populations=["local"], solo_agent={"local": "a"}), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["config"]["endpoints"]["gw"]["api_key_env"] == "GW_KEY"
    everything = json.dumps(run) + "".join(json.dumps(e) for e in lab.db.list_events(run_id=run["run_id"]))
    for e in lab.db.list_events(run_id=run["run_id"]):
        everything += lab.objects.get(e["payload_object_key"]).decode()
    assert "super-secret-key" not in everything


def test_preflight_catches_a_key_listing_a_model_the_host_no_longer_runs():
    # A key listing model-a while the host actually runs model-b.
    app, _ = fake_gateway(served=["model-a"])

    @app.get("/topology")
    async def topology():
        return {"host": "gpu-01", "models": [{"name": "model-b", "ready": True}]}

    ep = EndpointSpec(base_url="http://gw/v1", topology_url="http://gw/topology")
    rep = asyncio.run(preflight(registry(ep, [spec("a", "model-a", "openai")]), transport=httpx.ASGITransport(app=app)))
    assert not rep["ok"] and "model-b loaded" in rep["agents"][0]["problem"]


def test_preflight_probe_call_must_succeed():
    app, _ = fake_gateway(served=["m"], script=lambda n: JSONResponse({"error": "Invalid model name"}, 400))
    rep = asyncio.run(preflight(registry(EndpointSpec(base_url="http://gw/v1"), [spec("a", "m", "x")]),
                                transport=httpx.ASGITransport(app=app)))
    assert not rep["ok"] and "HTTP 400" in rep["agents"][0]["problem"]
    ok = asyncio.run(preflight(registry(EndpointSpec(base_url="http://gw/v1"), [spec("a", "m", "x")]),
                               transport=httpx.ASGITransport(app=app), probe=False))
    assert ok["ok"]
