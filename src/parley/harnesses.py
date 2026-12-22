"""Harness inspection: how each route to a model is configured, and what it adds.

For the console's Harnesses view and `parley harnesses`. Everything here is read-only
except `capture`, which makes one small call so the current harness context (for Codex,
its built-in system prompt and injected messages) is recorded before an experiment.
Account details (emails, organisation ids) are never collected.
"""

from __future__ import annotations

import asyncio
import importlib.metadata as md
import json
import os
import shutil
from pathlib import Path

from .config import AgentSpec, ModelRegistry
from .storage import LabDB, ObjectStore, get_verified

CLAUDE_FLAGS = ["-p", "--output-format stream-json --verbose", "--tools \"\" (no tools)", "--strict-mcp-config (no MCP)",
                "--setting-sources \"\" (no user, project or local settings)", "--no-session-persistence",
                "--disable-slash-commands", "--system-prompt <the experiment's> (replaces Claude Code's)",
                "empty working directory per agent"]
CODEX_FLAGS = ["exec --json", "--sandbox read-only", "--skip-git-repo-check", "-C <empty working directory>",
               "-m <pinned model>", "CODEX_HOME=<isolated: a link to auth.json and our config.toml only>", "HOME=<isolated: no ~/.agents/skills>",
               "session record read after each call, then deleted"]
SAFE_AUTH_KEYS = ("loggedIn", "authMethod", "apiProvider", "subscriptionType")


async def _cmd(*args: str, timeout: float = 20) -> tuple[int, str]:
    try:
        p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(p.communicate(), timeout=timeout)
        return p.returncode, (out + err).decode(errors="replace").strip()
    except (OSError, asyncio.TimeoutError) as exc:
        return -1, str(exc)


def _version(pkg: str) -> str | None:
    try:
        return md.version(pkg)
    except md.PackageNotFoundError:
        return None


def last_context(db: LabDB, objects: ObjectStore, harness: str) -> dict | None:
    """The most recent harness context recorded by a real run (or a capture)."""
    best = None
    rows = db.query("SELECT metadata, created_at, run_id FROM events WHERE event_type = 'model_reply' "
                    "ORDER BY created_at DESC LIMIT 2000")
    for r in rows:
        m = r["metadata"] or {}
        if m.get("harness") == harness and m.get("harness_sha256"):
            best = {"sha256": m["harness_sha256"], "seen_at": r["created_at"], "run_id": r["run_id"]}
            break
    for a in reversed(db.list_actions()):
        d = a.get("details") or {}
        if a["action"] == "capture_harness" and d.get("harness") == harness:
            if best is None or a["created_at"] > best["seen_at"]:
                best = {"sha256": d["sha256"], "seen_at": a["created_at"], "run_id": None, "captured_by": a["actor"]}
            break
    if best:
        best["summary"] = summarise(read_context(objects, best["sha256"]))
    return best


def read_context(objects: ObjectStore, sha: str) -> dict:
    return json.loads(get_verified(objects, f"harness/{sha}.json", sha))


def summarise(ctx: dict) -> dict:
    out = {k: ctx.get(k) for k in ("harness", "version", "invocation", "system_prompt", "auth") if ctx.get(k) is not None}
    if ctx.get("base_instructions"):
        out["base_instructions_chars"] = len(ctx["base_instructions"])
    if ctx.get("injected_messages"):
        out["injected_messages"] = [{"role": m["role"], "chars": len(m["text"]), "starts": m["text"][:90]}
                                    for m in ctx["injected_messages"]]
    if ctx.get("skills_injected") is not None:
        out["skills_injected"] = ctx["skills_injected"]
    if ctx.get("turn_context"):
        out["turn_context"] = ctx["turn_context"]
    if ctx.get("init"):
        out["init"] = ctx["init"]
    return out


async def inspect(registry: ModelRegistry | None, db: LabDB, objects: ObjectStore) -> dict:
    out: dict = {}
    claude = shutil.which("claude")
    rc, ver = await _cmd(claude, "--version") if claude else (-1, "")
    auth = {}
    if claude:
        _, txt = await _cmd(claude, "auth", "status")
        try:
            auth = {k: v for k, v in json.loads(txt).items() if k in SAFE_AUTH_KEYS}
        except ValueError:
            auth = {"status": txt[:80]}
    out["claude-cli"] = {
        "installed": bool(claude), "path": claude, "version": ver if rc == 0 else None, "auth": auth,
        "api_key_in_env": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "flags": CLAUDE_FLAGS,
        "isolation_check": "22 Nov 2026: asked for inherited instructions on style or attribution, replied NONE",
        "last_context": last_context(db, objects, "claude-code"),
    }
    codex = shutil.which("codex")
    rc2, ver2 = await _cmd(codex, "--version") if codex else (-1, "")
    _, login = await _cmd(codex, "login", "status") if codex else (-1, "")
    real = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    out["codex-cli"] = {
        "installed": bool(codex), "path": codex, "version": ver2 if rc2 == 0 else None,
        "login": login.splitlines()[0][:80] if login else None,
        "operator_home": str(real),
        "would_leak_without_isolation": [n for n in ("AGENTS.md", "config.toml", "skills", "memories_1.sqlite")
                                         if (real / n).exists()]
        + ([f"~/.agents/skills ({len(list((Path.home() / '.agents' / 'skills').iterdir()))} skills)"]
           if (Path.home() / ".agents" / "skills").is_dir() else []),
        "flags": CODEX_FLAGS,
        "last_context": last_context(db, objects, "codex"),
    }
    eps = {}
    if registry:
        for name, ep in registry.endpoints.items():
            agents = [a.agent_id for specs in registry.populations.values() for a in specs if a.endpoint == name]
            eps[name] = {**ep.model_dump(mode="json", exclude_none=True), "agents": agents}
    out["endpoints"] = eps
    out["vendor_sdks"] = {"anthropic": _version("anthropic"), "openai": _version("openai"),
                          "google-genai": _version("google-genai"), "mcp": _version("mcp"), "httpx": _version("httpx")}
    out["vendor_keys"] = {k: bool(os.environ.get(k)) for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")}
    return out


async def capture(provider: str, model_id: str, objects: ObjectStore) -> dict:
    """One small call through a harness, to record its current context. Costs one call."""
    from .adapters.harness import ClaudeCliAdapter, CodexCliAdapter
    from .context_builder import build_context
    from .models import ModelRequest
    from .util import canonical_json, sha256_bytes

    spec = AgentSpec(agent_id=f"capture-{provider}", provider=provider, model_id=model_id, family="capture",
                     effort="low" if provider == "codex-cli" else None, request_timeout_s=300)
    adapter = ClaudeCliAdapter(spec) if provider == "claude-cli" else CodexCliAdapter(spec)
    ctx = build_context({"task_id": "capture", "category": "technical",
                         "prompt": "Reply with an answer of OK. This call only records the harness configuration."},
                        "initial", [])
    reply = await adapter.generate(ModelRequest(model_id=model_id, messages=ctx.messages, max_output_tokens=200,
                                                temperature=None, seed=None, system=ctx.system))
    hc = reply.raw_response["harness_context"]
    data = canonical_json(hc)
    sha = sha256_bytes(data)
    objects.put(f"harness/{sha}.json", data)
    return {"sha256": sha, "actual_model_id": reply.actual_model_id, "summary": summarise(hc)}
