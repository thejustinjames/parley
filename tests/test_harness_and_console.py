"""Harness adapters (Claude Code, Codex, MCP), the key store, settings, metrics and the live map."""

import asyncio
import json
import os
import stat
import sys
import textwrap

import pytest
from fastapi.testclient import TestClient

from parley import secrets, settings
from parley.adapters.harness import ClaudeCliAdapter, CodexCliAdapter, McpAdapter
from parley.api import create_app
from parley.config import AgentSpec, EndpointSpec, McpSpec
from parley.lab import Lab
from parley.live import snapshot
from parley.metrics import collect
from parley.models import ModelRequest, parse_agent_output

from .conftest import agent_json

REQ = ModelRequest(model_id="m1", messages=[{"role": "user", "content": "task"}], max_output_tokens=50,
                   temperature=None, seed=None, system="SYSTEM-PROMPT")


def script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_claude_cli_runs_without_tools_or_settings(tmp_path):
    exe = script(tmp_path, "claude", f"""
        import json, sys
        args = sys.argv[1:]
        prompt = sys.stdin.read()
        print(json.dumps({{"type": "system", "subtype": "init", "claude_code_version": "9.9", "model": "m1",
                          "tools": [], "mcp_servers": [], "skills": [], "argv": args}}))
        out = {{"type": "result", "is_error": False, "result": {agent_json("4")!r}, "session_id": "s1",
               "usage": {{"input_tokens": 10, "output_tokens": 5}}, "modelUsage": {{"m1": {{}}}}, "stop_reason": "end_turn",
               "argv": args, "prompt": prompt}}
        print(json.dumps(out))
    """)
    a = ClaudeCliAdapter(AgentSpec(agent_id="c", provider="claude-cli", model_id="m1", family="anthropic"),
                         ("claude-cli", EndpointSpec(base_url="cli://claude", kind="claude-cli", command=exe)))
    r = asyncio.run(a.generate(REQ))
    argv = r.raw_response["argv"]
    for flag in ("--tools", "--strict-mcp-config", "--setting-sources", "--no-session-persistence", "--system-prompt"):
        assert flag in argv
    assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--system-prompt") + 1] == "SYSTEM-PROMPT"
    assert r.actual_model_id == "m1" and parse_agent_output(r.text).answer == "4"
    hc = r.raw_response["harness_context"]
    assert hc["init"]["tools"] == [] and hc["version"] == "9.9"
    assert "SYSTEM-PROMPT" not in json.dumps(hc["invocation"])  # recorded by hash, not repeated


def test_codex_cli_uses_an_isolated_home_and_records_what_it_sent(tmp_path, monkeypatch):
    real = tmp_path / "real-codex"
    real.mkdir()
    (real / "auth.json").write_text("{}")
    (real / "AGENTS.md").write_text("OPERATOR STYLE RULES")
    monkeypatch.setenv("CODEX_HOME", str(real))
    exe = script(tmp_path, "codex", f"""
        import json, os, sys
        home = os.environ["CODEX_HOME"]
        prompt = sys.stdin.read()
        leaked = "AGENTS.md" in os.listdir(home) or os.environ["HOME"] == {str(tmp_path)!r}
        os.makedirs(os.path.join(home, "sessions", "2026"), exist_ok=True)
        with open(os.path.join(home, "sessions", "2026", "rollout-x-t1.jsonl"), "w") as f:
            f.write(json.dumps({{"type": "session_meta", "payload": {{"base_instructions": {{"text": "You are Codex."}}, "cli_version": "0.9"}}}}) + "\\n")
            f.write(json.dumps({{"type": "response_item", "payload": {{"type": "message", "role": "developer",
                    "content": [{{"type": "input_text", "text": "<skills_instructions>\\n- imagegen: x (file: a)"}}]}}}}) + "\\n")
            f.write(json.dumps({{"type": "turn_context", "payload": {{"model": "m1-actual", "effort": "low"}}}}) + "\\n")
        print(json.dumps({{"type": "thread.started", "thread_id": "t1"}}))
        text = "LEAKED" if leaked else {agent_json("4")!r}
        print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
        print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 9, "output_tokens": 3, "home": home,
              "auth_is_link": os.path.islink(os.path.join(home, "auth.json")), "has_system": "SYSTEM-PROMPT" in prompt}}}}))
    """)
    monkeypatch.setenv("HOME", str(tmp_path))
    a = CodexCliAdapter(AgentSpec(agent_id="x", provider="codex-cli", model_id="m1", family="openai"),
                        ("codex-cli", EndpointSpec(base_url="cli://codex", kind="codex-cli", command=exe)))
    r = asyncio.run(a.generate(REQ))
    assert parse_agent_output(r.text).answer == "4"
    assert r.raw_usage["home"] != str(real) and r.raw_usage["auth_is_link"] and r.raw_usage["has_system"]
    hc = r.raw_response["harness_context"]
    assert hc["base_instructions"] == "You are Codex." and hc["skills_injected"] == ["imagegen"]
    assert r.actual_model_id == "m1-actual"  # the model Codex says it used, not the one we asked for
    assert not list((a.home / "sessions").rglob("*.jsonl"))  # the session record is deleted after reading


def test_cli_failure_is_classified(tmp_path):
    exe = script(tmp_path, "claude", """
        import json; print(json.dumps({"type": "result", "is_error": True, "api_error_status": 429, "result": "rate limited"}))
    """)
    a = ClaudeCliAdapter(AgentSpec(agent_id="c", provider="claude-cli", model_id="m1", family="anthropic"),
                         ("claude-cli", EndpointSpec(base_url="cli://claude", kind="claude-cli", command=exe)))
    with pytest.raises(Exception) as exc:
        asyncio.run(a.generate(REQ))
    assert getattr(exc.value, "kind", None) == "rate_limited"


def test_mcp_adapter_over_stdio(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(textwrap.dedent(f"""
        from mcp.server.mcpserver import MCPServer
        app = MCPServer("fake-models")

        @app.tool()
        def chat(model: str, prompt: str, system: str, max_tokens: int) -> dict:
            return {{"text": {agent_json("4")!r}, "model": model, "output_tokens": 7, "saw_system": system}}

        app.run("stdio")
    """))
    ep = EndpointSpec(base_url="mcp://fake", kind="mcp", mcp=McpSpec(
        transport="stdio", command=sys.executable, args=[str(server)], tool="chat",
        result_text_field="text", result_model_field="model"))
    a = McpAdapter(AgentSpec(agent_id="p", provider="mcp", endpoint="fake", model_id="m1", family="x"), ("fake", ep))
    r = asyncio.run(a.generate(REQ))
    assert parse_agent_output(r.text).answer == "4" and r.actual_model_id == "m1"
    assert r.raw_response["structured"]["saw_system"] == "SYSTEM-PROMPT"


# ---------------------------------------------------------------------- key store


@pytest.fixture
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets, "SECRETS_FILE", tmp_path / "secrets.env")
    monkeypatch.setattr(secrets, "META_FILE", tmp_path / "secrets.meta.json")
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(settings, "STATE_FILE", tmp_path / "state.json")
    (tmp_path / "config").mkdir()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    os.environ.pop("GEMINI_API_KEY", None)


def test_keys_are_write_only_and_private(lab, isolated_settings, monkeypatch):
    monkeypatch.setenv("PARLEY_DEV_NO_AUTH", "1")
    monkeypatch.delenv("PARLEY_API_TOKEN", raising=False)
    client = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry)))
    r = client.post("/api/settings/keys", json={"name": "GEMINI_API_KEY", "value": "AIza-secret-value-123"})
    assert r.status_code == 200 and "secret-value" not in r.text
    assert os.environ["GEMINI_API_KEY"] == "AIza-secret-value-123"
    mode = (isolated_settings / "secrets.env").stat().st_mode & 0o777
    assert mode == 0o600
    overview = client.get("/api/settings").text
    assert "secret-value" not in overview and '"GEMINI_API_KEY"' in overview
    assert "secret-value" not in json.dumps(lab.db.list_actions())
    assert client.post("/api/settings/keys", json={"name": "PARLEY_API_TOKEN", "value": "x"}).status_code == 422
    assert client.post("/api/settings/keys", json={"name": "PATH", "value": "x"}).status_code == 422
    assert client.delete("/api/settings/keys/GEMINI_API_KEY").status_code == 200
    assert "GEMINI_API_KEY" not in os.environ


def test_key_writes_need_admin(lab, isolated_settings, monkeypatch):
    monkeypatch.setenv("PARLEY_API_TOKEN", "t")
    monkeypatch.setenv("PARLEY_ADMIN_TOKEN", "a")
    monkeypatch.delenv("PARLEY_DEV_NO_AUTH", raising=False)
    client = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry)))
    h = {"Authorization": "Bearer t"}
    assert client.post("/api/settings/keys", json={"name": "GEMINI_API_KEY", "value": "v"}, headers=h).status_code == 403
    assert client.get("/api/settings", headers=h).json()["can_write"] is False


# ---------------------------------------------------------------------- settings files


def test_configs_are_never_overwritten(lab, isolated_settings):
    text = (lab.tmp / "exp.yaml")
    cfg = {"experiment_id": "new-exp", "source_sha256": lab.source["source_sha256"], "task_bank": str(lab.bank_dir),
           "arms": ["solo"], "populations": ["frontier"]}
    import yaml

    body = yaml.safe_dump(cfg)
    first = settings.save_experiment(body, lab.registry, lab.db)
    assert first["path"].endswith("experiments/new-exp.yaml")
    with pytest.raises(settings.SettingsError, match="never overwritten"):
        settings.save_experiment(body, lab.registry, lab.db)
    bad = settings.validate("experiment", "experiment_id: x\narms: [nonsense]\n")
    assert not bad["ok"] and bad["errors"]
    with pytest.raises(settings.SettingsError, match="outside"):
        settings.read_config("../../etc/passwd")
    reg = settings.save_registry(open(lab.tmp.parent / "x" if False else
                                      os.path.join(os.path.dirname(__file__), "..", "config", "models.demo.yaml")).read())
    assert settings.active_registry_path() == reg["path"]


# ---------------------------------------------------------------------- metrics and live map


def test_metrics_and_live_map(lab):
    orch = lab.orchestrator()
    orch.plan(lab.config(arms=["debate", "solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    m = collect(lab.db, lab.objects)
    assert m["totals"]["calls"] > 0 and {a["agent_id"] for a in m["agents"]} == {"mock-f1", "mock-f2", "mock-f3"}
    assert all(a["latency_ms_p50"] is not None for a in m["agents"])
    assert {a["arm"] for a in m["arms"]} == {"debate", "solo"}

    # A running run whose context was logged but whose reply was not is "in flight".
    from parley.events import EventLog
    from parley.models import ORCHESTRATOR

    orch.plan(lab.config(experiment_id="live-exp", arms=["debate"]), lab.bank, task_ids=["tech-02"])
    run = lab.db.claim_next_run("w1")
    exp = lab.db.get_experiment(run["experiment_id"])
    EventLog(lab.db, lab.objects, exp["slug"]).append(
        run["run_id"], "context_snapshot", ORCHESTRATOR, {"x": 1}, step_key="r1:critique:mock-f2:context",
        phase="critique", round=1, metadata={"agent_id": "mock-f2"})
    snap = snapshot(lab.db, lab.registry)
    f2 = next(a for a in snap["agents"] if a["agent_id"] == "mock-f2")
    assert f2["in_flight"] == 1 and f2["phase"] == "critique"
    assert snap["runs"][0]["worker"] == "w1" and snap["peer_links"]
