"""Models reached through an MCP job queue (a coding-agents gateway), and how the
live map draws the route: gateway, harness and the vendor that holds the weights."""

import asyncio
import json
import sys
import textwrap

import pytest

from parley.adapters.harness import McpAdapter
from parley.config import AgentSpec, EndpointSpec, McpSpec, ModelRegistry
from parley.live import route_of, snapshot
from parley.models import AdapterError, ModelRequest
from parley.preflight import probe_mcp

REQ = ModelRequest(model_id="claude-opus-5-5", messages=[{"role": "user", "content": "What is 2+2?"}],
                   max_output_tokens=50, temperature=None, seed=None, system="SYSTEM-PROMPT")

# A stand-in for a coding-agents gateway: the same six tools, JSON returned as text, and a log of
# every submission so a test can see exactly what was sent.
SERVER = '''
import json, sys
from mcp.server.mcpserver import MCPServer
LOG, BEHAVIOUR = sys.argv[1], sys.argv[2]
app = MCPServer("fake-coding-agents")
JOBS = {}

def log(entry):
    with open(LOG, "a") as f:
        f.write(json.dumps(entry) + "\\n")

@app.tool()
def agent_health() -> dict:
    limits = {} if BEHAVIOUR == "old" else {"answer_prompt_limits": {"internal-test": 10000, "parley": 120000}}
    # 0.10: each worker's login, as the gateway reports it (never a token or an address)
    auth = {} if BEHAVIOUR == "old" else {"version": "0.10.0", "protocol": 7, "login_warn_days": 14, "auth": {
        "claude": {"state": "failing" if BEHAVIOUR == "login_failing" else "ok", "logged_in": True,
                   "method": "long-lived token", "ends_at": "2027-11-23T00:00:00Z", "days_left": 365.0,
                   "fingerprint": "0123456789ab", "verified_at": None,
                   "error": "Invalid API key · Please run /login" if BEHAVIOUR == "login_failing" else None,
                   "renew": "Renew on the gateway host."},
        "codex": {"state": "ok", "logged_in": True, "method": "ChatGPT", "last_refresh": "2026-11-20T10:00:00Z",
                  "renew": "sudo -u codex-agent -H codex login --device-auth"}}}
    return ({"status": "healthy", "claude": "enabled", "codex": "enabled", **limits, **auth,
                       "draining": BEHAVIOUR == "draining",
                       "models": {"claude": {"models": [{"id": "opus"}, {"id": "claude-fable-5-1[1m]"}]},
                                  "codex": {"models": [{"id": "gpt-6.1-sol"}, {"id": "gpt-6-luna"}]}}})

@app.tool()
def agent_submit(project: str, prompt: str, mode: str = "answer", model: str | None = None,
                 agent: str = "claude", fallback_model: str | None = None, max_turns: int | None = None) -> dict:
    log({"project": project, "prompt": prompt, "mode": mode, "model": model, "agent": agent,
         "fallback_model": fallback_model})
    jid = f"job-{len(JOBS) + 1}"
    JOBS[jid] = {"agent": "codex" if BEHAVIOUR == "wrong_worker" else agent, "polls": 0}
    return ({"job_id": jid, "status": "queued"})

@app.tool()
def agent_status(job_id: str) -> dict:
    j = JOBS[job_id]
    j["polls"] += 1
    if BEHAVIOUR == "never":
        return ({"id": job_id, "status": "running"})
    return ({"id": job_id, "status": "running" if j["polls"] < 2 else
                       ("failed" if BEHAVIOUR in ("fail", "auth_fail") else "completed")})

@app.tool()
def agent_result(job_id: str) -> dict:
    j = JOBS[job_id]
    if BEHAVIOUR in ("fail", "auth_fail"):
        return ({"id": job_id, "agent": j["agent"], "mode": "answer", "status": "failed", "result": None,
                 "error": "auth: Invalid API key \u00b7 Please run /login" if BEHAVIOUR == "auth_fail" else "Claude failed"})
    if j["agent"] == "codex":
        result = json.dumps({"type": "result", "result": "4", "agent": "codex", "num_turns": 1, "is_error": False,
                             "total_cost_usd": None, "usage": {"input_tokens": 900, "cache_read_input_tokens": 100,
                                                               "output_tokens": 3}})
    else:
        result = "4"  # Claude answer jobs: plain text, no model, no usage
    return ({"id": job_id, "project": "internal-test", "agent": j["agent"], "mode": "answer",
                       "status": "completed", "result": result, "error": None})

@app.tool()
def agent_cancel(job_id: str) -> dict:
    log({"cancelled": job_id})
    return ({"job_id": job_id, "status": "cancelled"})

app.run("stdio")
'''


def gateway(tmp_path, behaviour="ok", **over) -> tuple[EndpointSpec, object]:
    server = tmp_path / "gateway.py"
    server.write_text(textwrap.dedent(SERVER))
    log = tmp_path / "submissions.jsonl"
    cfg = dict(transport="stdio", command=sys.executable, args=[str(server), str(log), behaviour], mode="queue",
               gateway="coding-agents gateway", tool="agent_submit", status_tool="agent_status",
               result_tool="agent_result", cancel_tool="agent_cancel", health_tool="agent_health",
               arguments={"project": "internal-test", "prompt": "{prompt}", "model": "{model}", "mode": "answer"},
               include_system_in_prompt=True, max_prompt_chars=10000, poll_interval_s=0.05,
               reject_models=["fable", "opus", "sonnet", "haiku"])
    cfg.update(over)
    return EndpointSpec(base_url="mcp://gw1", kind="mcp", host="gw1", mcp=McpSpec(**cfg)), log


def agent(worker="claude", model="claude-opus-5-5", **kw) -> AgentSpec:
    family = "anthropic" if worker == "claude" else "openai"
    return AgentSpec(agent_id=f"fg-{worker}", provider="mcp", endpoint="gw1", model_id=model, family=family,
                     mcp_arguments={"agent": worker}, **kw)


def submissions(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_claude_job_round_trip_records_the_route_and_admits_the_model_is_unreported(tmp_path):
    ep, log = gateway(tmp_path)
    r = asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(REQ))
    assert r.text == "4"
    [sent] = submissions(log)
    assert sent["agent"] == "claude" and sent["model"] == "claude-opus-5-5" and sent["project"] == "internal-test"
    assert sent["fallback_model"] is None  # never sent
    assert "SYSTEM-PROMPT" in sent["prompt"]  # the worker keeps its own system prompt, so ours is in the message
    assert r.sampling_applied["model_reported"].startswith("no")
    assert r.sampling_applied["gateway"] == "coding-agents gateway"
    hc = r.raw_response["harness_context"]
    assert hc["worker"] == "claude" and hc["job_id"] == r.provider_response_id
    assert "SYSTEM-PROMPT" not in json.dumps(hc)  # the prompt is recorded by hash, not repeated
    assert r.input_tokens is None and r.output_tokens is None  # not reported; not invented


def test_codex_job_reads_usage_from_the_translated_json(tmp_path):
    ep, log = gateway(tmp_path)
    r = asyncio.run(McpAdapter(agent("codex", "gpt-6.1-sol"), ("gw1", ep)).generate(
        ModelRequest(**{**REQ.__dict__, "model_id": "gpt-6.1-sol"})))
    assert r.text == "4" and r.input_tokens == 1000 and r.output_tokens == 3
    assert submissions(log)[0]["agent"] == "codex"


def test_a_long_prompt_fails_before_it_is_submitted_and_is_never_cut(tmp_path):
    # A project the gateway reports no limit for: the registry's figure applies.
    ep, log = gateway(tmp_path, max_prompt_chars=100,
                      arguments={"project": "unlisted", "prompt": "{prompt}", "model": "{model}"})
    with pytest.raises(AdapterError) as exc:
        asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(
            ModelRequest(**{**REQ.__dict__, "messages": [{"role": "user", "content": "x" * 500}]})))
    assert exc.value.kind == "bad_request" and not exc.value.retryable and "(registry)" in str(exc.value)
    assert submissions(log) == []


def test_the_gateway_reported_limit_wins_over_the_registry(tmp_path):
    # The fake gateway reports internal-test at 10,000 characters (0.9's answer_prompt_limits).
    ep, log = gateway(tmp_path, max_prompt_chars=100)
    reply = asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(
        ModelRequest(**{**REQ.__dict__, "messages": [{"role": "user", "content": "x" * 500}]})))
    assert reply.sampling_applied["prompt_limit"]["chars"] == 10000
    assert reply.sampling_applied["prompt_limit"]["reported_by"] == "answer_prompt_limits"
    with pytest.raises(AdapterError, match="at most 10,000"):
        asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(
            ModelRequest(**{**REQ.__dict__, "messages": [{"role": "user", "content": "x" * 20000}]})))
    assert len(submissions(log)) == 1


def test_gateway_prompt_limits_reads_0_11_and_older_gateways():
    from parley.adapters.harness import gateway_prompt_limits

    new = {"answer_projects": {"parley": {"max_prompt_chars": 900000, "max_prompt_bytes": 3600000,
                                           "prompt_delivery": "stdin"}}, "answer_prompt_limits": {"parley": 900000}}
    assert gateway_prompt_limits(new, "parley") == {"chars": 900000, "bytes": 3600000, "delivery": "stdin",
                                                      "reported_by": "answer_projects"}
    assert gateway_prompt_limits({"answer_prompt_limits": {"parley": 120000}}, "parley")["bytes"] is None
    assert gateway_prompt_limits({"answer_projects": {"parley": "junk"}}, "parley") is None
    assert gateway_prompt_limits("junk", "parley") is None


def test_a_failed_job_is_an_error_not_an_empty_answer(tmp_path):
    ep, _ = gateway(tmp_path, "fail")
    with pytest.raises(AdapterError) as exc:
        asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(REQ))
    assert "Claude failed" in str(exc.value)


def test_a_job_answered_by_another_worker_is_refused(tmp_path):
    ep, _ = gateway(tmp_path, "wrong_worker")
    with pytest.raises(AdapterError) as exc:
        asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(REQ))
    assert "not 'claude'" in str(exc.value) and not exc.value.retryable


def test_a_job_that_never_finishes_is_cancelled(tmp_path):
    ep, log = gateway(tmp_path, "never")
    with pytest.raises(AdapterError) as exc:
        asyncio.run(McpAdapter(agent(request_timeout_s=0.5), ("gw1", ep)).generate(REQ))
    assert exc.value.kind == "timeout"
    assert any("cancelled" in s for s in submissions(log))


def test_fallback_models_and_aliases_are_refused():
    with pytest.raises(ValueError):
        McpSpec(tool="agent_submit", arguments={"prompt": "{prompt}", "fallback_model": "sonnet"})
    with pytest.raises(ValueError):
        AgentSpec(agent_id="x", provider="mcp", endpoint="gw1", model_id="m", family="anthropic",
                  mcp_arguments={"agent": "claude", "fallback_model": "sonnet"})
    with pytest.raises(ValueError):
        McpSpec(tool="agent_submit", mode="queue")  # a queue needs status and result tools
    ep = EndpointSpec(base_url="mcp://gw1", kind="mcp", mcp=McpSpec(
        tool="agent_submit", mode="queue", status_tool="s", result_tool="r", reject_models=["opus"]))
    with pytest.raises(AdapterError):
        McpAdapter(agent(model="opus"), ("gw1", ep))


def test_preflight_reads_the_gateway_health(tmp_path):
    ep, log = gateway(tmp_path)
    cfg = ep.mcp
    assert asyncio.run(probe_mcp(cfg, agent())) is None  # a full claude-* id is accepted though only aliases are listed
    assert asyncio.run(probe_mcp(cfg, agent("codex", "gpt-6.1-sol"))) is None
    assert "does not offer" in asyncio.run(probe_mcp(cfg, agent("codex", "gpt-9")))
    assert "alias" in asyncio.run(probe_mcp(cfg, agent(model="opus")))
    draining, _ = gateway(tmp_path, "draining")
    assert "draining" in asyncio.run(probe_mcp(draining.mcp, agent()))
    assert submissions(log) == []  # preflight never submits a job


def test_preflight_checks_the_project_and_its_prompt_limit(tmp_path):
    ep, _ = gateway(tmp_path, arguments={"project": "parley", "prompt": "{prompt}", "model": "{model}"},
                    max_prompt_chars=120000)
    assert asyncio.run(probe_mcp(ep.mcp, agent())) is None
    missing, _ = gateway(tmp_path, arguments={"project": "nowhere", "prompt": "{prompt}"})
    assert "no enabled answer project 'nowhere'" in asyncio.run(probe_mcp(missing.mcp, agent()))
    small, _ = gateway(tmp_path, max_prompt_chars=50000)  # internal-test allows 10,000
    assert "allows 10,000 characters" in asyncio.run(probe_mcp(small.mcp, agent()))
    old, _ = gateway(tmp_path, "old", max_prompt_chars=120000)
    assert "before 0.9" in asyncio.run(probe_mcp(old.mcp, agent()))


def test_the_byte_cap_refuses_long_non_ascii_prompts_before_sending(tmp_path):
    ep, log = gateway(tmp_path, max_prompt_chars=120000, max_prompt_bytes=1000)
    with pytest.raises(AdapterError) as exc:
        asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(
            ModelRequest(**{**REQ.__dict__, "messages": [{"role": "user", "content": "漢" * 400}]})))
    assert "bytes" in str(exc.value) and not exc.value.retryable
    assert submissions(log) == []


def test_url_env_replaces_the_configured_url(monkeypatch):
    from parley.adapters.harness import mcp_url

    cfg = McpSpec(transport="http", url="http://127.0.0.1:18102/mcp", url_env="PARLEY_GATEWAY_MCP_URL", tool="t")
    assert mcp_url(cfg) == "http://127.0.0.1:18102/mcp"
    monkeypatch.setenv("PARLEY_GATEWAY_MCP_URL", "http://gateway-tunnel:8000/mcp")
    assert mcp_url(cfg) == "http://gateway-tunnel:8000/mcp"


def test_the_live_map_shows_gateway_harness_and_vendor(lab):
    ep = EndpointSpec(base_url="mcp://gw1", kind="mcp", host="gw1", mcp=McpSpec(
        transport="http", url="http://x/mcp", mode="queue", gateway="coding-agents gateway", tool="agent_submit",
        status_tool="agent_status", result_tool="agent_result"))
    reg = ModelRegistry(endpoints={"gw1": ep}, populations={"frontier": [
        agent(), agent("codex", "gpt-6.1-sol"),
        AgentSpec(agent_id="fg-google", provider="gemini", model_id="g", family="google")]})
    r = route_of(agent().model_dump(mode="json"), ep)
    assert r == {"harness": "Claude Code", "vendor": "Anthropic", "gateway": "coding-agents gateway",
                 "transport": "MCP job queue"}
    snap = snapshot(lab.db, reg)
    by = {a["agent_id"]: a for a in snap["agents"]}
    assert by["fg-codex"]["harness"] == "Codex" and by["fg-codex"]["vendor"] == "OpenAI"
    assert by["fg-google"]["harness"] == "API" and by["fg-google"]["vendor"] == "Google"
    assert [v["id"] for v in snap["vendors"]] == ["Anthropic", "Google", "OpenAI"]
    [vm] = [e for e in snap["endpoints"] if e["id"] == "gw1"]
    assert vm["label"] == "coding-agents gateway" and vm["kind"] == "MCP queue"


def test_preflight_refuses_a_failing_login_and_names_the_fix(tmp_path):
    ep, _ = gateway(tmp_path, "login_failing")
    problem = asyncio.run(probe_mcp(ep.mcp, agent()))
    assert "claude worker's login is failing: Invalid API key" in problem and "Renew on the gateway host" in problem
    assert asyncio.run(probe_mcp(ep.mcp, agent("codex", "gpt-6.1-sol"))) is None  # Codex's login is fine


def test_gateway_logins_report_each_worker_and_who_uses_it(tmp_path):
    from parley.preflight import gateway_logins

    ep, log = gateway(tmp_path, "login_failing")
    reg = ModelRegistry(endpoints={"gw1": ep}, populations={"frontier": [agent(), agent("codex", "gpt-6.1-sol")]})
    r = asyncio.run(gateway_logins(reg))
    g = r["gateways"][0]
    assert (g["gateway"], g["reachable"], g["version"], g["reports_logins"]) == ("coding-agents gateway", True, "0.10.0", True)
    rows = {w["worker"]: w for w in g["workers"]}
    assert rows["claude"]["state"] == "failing" and rows["claude"]["used_by"] == ["frontier/fg-claude"]
    assert rows["claude"]["fingerprint"] == "0123456789ab"
    assert rows["codex"]["method"] == "ChatGPT"
    assert submissions(log) == []  # reading logins never submits a job
    old, _ = gateway(tmp_path, "old")
    g = asyncio.run(gateway_logins(ModelRegistry(endpoints={"gw1": old}, populations={"frontier": [agent()]})))["gateways"][0]
    assert g["reports_logins"] is False and g["workers"][0]["state"] == "unknown"


def test_an_auth_failure_from_the_gateway_is_classed_auth(tmp_path):
    ep, _ = gateway(tmp_path, "auth_fail")
    with pytest.raises(AdapterError) as exc:
        asyncio.run(McpAdapter(agent(), ("gw1", ep)).generate(REQ))
    assert exc.value.kind == "auth" and "Please run /login" in str(exc.value)


def test_preflight_without_probe_still_reads_the_gateway(tmp_path):
    # --no-probe skips generating calls only; it once reported "ok" for a gateway it never reached.
    from parley.preflight import preflight

    ep, log = gateway(tmp_path, "login_failing")
    reg = ModelRegistry(endpoints={"gw1": ep}, populations={"frontier": [agent(), agent("codex", "gpt-6.1-sol")]})
    rep = asyncio.run(preflight(reg, probe=False))
    by = {a["agent_id"]: a for a in rep["agents"]}
    assert not by["fg-claude"]["ok"] and "login is failing" in by["fg-claude"]["problem"]
    assert by["fg-codex"]["ok"]
    assert submissions(log) == []


def test_status_snapshot_summarises_and_caches(tmp_path):
    from parley import preflight as pf

    ep, log = gateway(tmp_path, "login_failing")
    reg = ModelRegistry(endpoints={"gw1": ep}, populations={"frontier": [agent(), agent("codex", "gpt-6.1-sol")]})
    pf._STATUS.clear()
    first = asyncio.run(pf.status_snapshot(reg))
    assert first["summary"] == {"ready": 1, "total": 2, "state": "partial"}
    assert asyncio.run(pf.status_snapshot(reg)) is first  # cached
    assert asyncio.run(pf.status_snapshot(reg, force=True)) is not first
    assert submissions(log) == []


def test_a_refused_connection_names_its_cause():
    from parley.preflight import _cause

    inner = ConnectionRefusedError("All connection attempts failed")
    assert _cause(ExceptionGroup("unhandled errors in a TaskGroup", [ExceptionGroup("x", [inner])])) == \
        "ConnectionRefusedError: All connection attempts failed"
