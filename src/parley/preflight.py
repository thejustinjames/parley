"""Preflight: is every model the experiment needs actually being served, right now?

Model servers change under you: a shared server swaps models for other work, and a router
loads and evicts them. A run must never quietly get a different model, so before a worker
starts we ask each endpoint what it serves, check the pinned model is in the list, and record
what we saw (including any topology the server reports: host, OS, driver, models).
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone
from dataclasses import asdict, dataclass, field

import httpx

from .config import AgentSpec, EndpointSpec, ModelRegistry
from .adapters.local import _verify

KEY_ENVS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY"}


@dataclass
class EndpointReport:
    name: str
    base_url: str
    host: str | None
    kind: str
    reachable: bool = False
    status: int | None = None
    models: list[str] = field(default_factory=list)
    topology: dict | None = None
    latency_ms: int | None = None
    error: str | None = None
    loaded: list[str] | None = None  # what the host says is actually loaded (a server monitor), if known
    checked_at: float = field(default_factory=time.time)


@dataclass
class AgentReport:
    agent_id: str
    population: str
    provider: str
    model_id: str
    family: str
    endpoint: str | None
    ok: bool
    problem: str | None = None


async def probe_endpoint(name: str, ep: EndpointSpec, timeout_s: float = 5.0,
                         transport: httpx.AsyncBaseTransport | None = None) -> EndpointReport:
    rep = EndpointReport(name=name, base_url=ep.base_url, host=ep.host, kind=ep.kind)
    headers = {}
    key = os.environ.get(ep.api_key_env) if ep.api_key_env else None
    if ep.api_key_env and not key:
        rep.error = f"{ep.api_key_env} is not set"
        return rep
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        verify = _verify(ep)
    except Exception as exc:  # noqa: BLE001
        rep.error = str(exc)
        return rep
    async with httpx.AsyncClient(verify=verify, timeout=timeout_s, headers=headers, transport=transport) as client:
        t0 = time.monotonic()
        try:
            r = await client.get(ep.base_url.rstrip("/") + "/models")
            rep.latency_ms = int((time.monotonic() - t0) * 1000)
            rep.status = r.status_code
            rep.reachable = True
            if r.status_code == 200:
                data = r.json()
                rep.models = sorted({m.get("id") for m in data.get("data", []) if m.get("id")})
            elif r.status_code == 403:
                rep.error = "403: this host is not on the gateway's IP allowlist (or the key lacks access)"
            elif r.status_code == 401:
                rep.error = "401: key missing or wrong"
            else:
                rep.error = f"HTTP {r.status_code}: {r.text[:200]}"
        except httpx.HTTPError as exc:
            rep.error = f"unreachable: {exc}"
        if ep.topology_url:
            try:
                t = await client.get(ep.topology_url)
                if t.status_code == 200:
                    rep.topology = t.json()
                    rep.loaded = sorted(m["name"] for m in rep.topology.get("models", []) if m.get("ready"))
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                pass
    return rep


async def probe_call(ep: EndpointSpec, model_id: str, transport: httpx.AsyncBaseTransport | None = None) -> str | None:
    """A one-token request. `/v1/models` lists what a key may use, not what is loaded (a LiteLLM
    key can list a model the gateway no longer routes), so only a real call proves it answers.
    Returns None when the model answered, else the problem."""
    headers = {"Authorization": f"Bearer {os.environ[ep.api_key_env]}"} if ep.api_key_env else {}
    body = {"model": model_id, "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 1}
    try:
        async with httpx.AsyncClient(verify=_verify(ep), timeout=120.0, headers=headers, transport=transport) as c:
            r = await c.post(ep.base_url.rstrip("/") + "/chat/completions", json=body)
    except Exception as exc:  # noqa: BLE001
        return f"probe call failed: {exc}"
    if r.status_code != 200:
        return f"probe call refused, HTTP {r.status_code}: {r.text[:240]}"
    reported = (r.json() or {}).get("model")
    if reported and not _same_model(model_id, reported):
        return f"probe call answered by {reported!r}, not {model_id!r}"
    return None


async def probe_vendor(a: AgentSpec, env: str) -> str | None:
    """Ask the vendor whether this key can see this model (a metadata call, no generation)."""
    key = os.environ[env]
    try:
        if a.provider == "anthropic":
            import anthropic

            async with anthropic.AsyncAnthropic(api_key=key, max_retries=0, timeout=15) as c:
                await c.models.retrieve(a.model_id)
        elif a.provider == "openai":
            import openai

            async with openai.AsyncOpenAI(api_key=key, base_url=a.base_url, max_retries=0, timeout=15) as c:
                await c.models.retrieve(a.model_id)
        elif a.provider == "gemini":
            from google import genai

            await genai.Client(api_key=key).aio.models.get(model=a.model_id)
    except ImportError as exc:
        return f"the {a.provider} SDK is not installed (pip install '.[providers]'): {exc}"
    except Exception as exc:  # noqa: BLE001 - SDK-specific errors: report them as they are
        msg = str(exc)
        if "401" in msg or "403" in msg or "invalid" in msg.lower() and "key" in msg.lower():
            return f"{env} was refused: {msg[:200]}"
        if "404" in msg or "not found" in msg.lower():
            return f"{a.provider} does not offer {a.model_id!r} to this key"
        return f"{a.provider} check failed: {msg[:200]}"
    return None


async def probe_cli(kind: str, ep: EndpointSpec | None) -> str | None:
    """Is the CLI installed and logged in? (No generation: a call costs a full harness prompt.)"""
    import shutil

    exe = (ep.command if ep and ep.command else None) or shutil.which("claude" if kind == "claude-cli" else "codex")
    if not exe:
        return f"{kind}: executable not found on this machine"
    args = [exe, "--version"] if kind == "claude-cli" else [exe, "login", "status"]
    try:
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=20)
    except (OSError, asyncio.TimeoutError) as exc:
        return f"{kind}: {exc}"
    text = (out + err).decode(errors="replace").lower()
    if proc.returncode != 0 or ("not logged in" in text):
        return f"{kind}: {text.strip()[:200] or 'not ready'}"
    return None


# A queue gateway may report each worker's login in agent_health (auth.<worker>.state).
LOGIN_BLOCKING = ("failing", "logged_out", "expired")
LOGIN_WORDS = {"ok": "ok", "expiring": "ending soon", "expired": "expired", "failing": "failing",
               "logged_out": "logged out", "unknown": "unknown"}
LOGIN_FIELDS = ("state", "days_left", "method", "ends_at", "plan", "installed_at", "fingerprint", "last_refresh",
                "verified_at", "error", "error_at", "reported_at", "renew", "logged_in")


async def gateway_logins(registry: ModelRegistry) -> dict:
    """Each MCP queue gateway's health, read for its workers' logins: what each is logged in
    with, when that ends, the last job it answered and the last authentication error. Nothing
    secret comes back: the gateway reports dates, a method and a fingerprint only."""
    from .adapters.harness import mcp_session, mcp_url, tool_payload

    async def one(name: str, ep: EndpointSpec) -> dict:
        cfg = ep.mcp
        users: dict[str, list[str]] = {}
        for pop, agents in registry.populations.items():
            for a in agents:
                if a.endpoint == name:
                    worker = {**cfg.arguments, **a.mcp_arguments}.get("agent") or "claude"
                    users.setdefault(worker, []).append(f"{pop}/{a.agent_id}")
        out = {"endpoint": name, "gateway": cfg.gateway or name, "url": mcp_url(cfg), "reachable": False,
               "error": None, "version": None, "protocol": None, "draining": None, "warn_days": None,
               "reports_logins": False, "workers": []}
        if cfg.transport == "http" and not mcp_url(cfg):
            out["error"] = f"no URL (set {cfg.url_env})" if cfg.url_env else "no URL"
            return out
        try:
            async with await mcp_session(cfg, 20) as session:
                health = tool_payload(await session.call_tool(cfg.health_tool, {}))
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"could not connect: {_cause(exc)}"[:240]
            return out
        if not isinstance(health, dict):
            out["error"] = "the health tool returned something unreadable"
            return out
        auth = health.get("auth") if isinstance(health.get("auth"), dict) else None
        out.update(reachable=True, version=health.get("version"), protocol=health.get("protocol"),
                   draining=bool(health.get("draining")), warn_days=health.get("login_warn_days"),
                   reports_logins=auth is not None)
        for worker in sorted(set(users) | set(auth or {})):
            entry = (auth or {}).get(worker) if isinstance((auth or {}).get(worker), dict) else {}
            row = {k: entry.get(k) for k in LOGIN_FIELDS}
            row.update(worker=worker, enabled=health.get(worker), used_by=users.get(worker, []))
            if auth is None:
                row["state"] = "unknown"
            elif not entry:
                row["state"] = "unknown"
                row["error"] = None
            out["workers"].append(row)
        return out

    eps = [(n, e) for n, e in registry.endpoints.items()
           if e.kind == "mcp" and e.mcp and e.mcp.mode == "queue" and e.mcp.health_tool]
    return {"gateways": list(await asyncio.gather(*[one(n, e) for n, e in eps])),
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


async def probe_mcp(cfg, agent: AgentSpec | None = None) -> str | None:
    """Connect, list tools, and check the configured tools exist. For a queue gateway, also
    read its health: up, not draining, the agent's worker enabled, and the pinned model one
    the worker's account offers (aliases that mean "the newest" are refused)."""
    from .adapters.harness import mcp_session, tool_payload

    if agent and cfg.reject_models and agent.model_id in cfg.reject_models:
        return f"mcp: {agent.model_id!r} is an alias for whichever model is newest; pin a full model id"
    if cfg.transport == "http" and not (os.environ.get(cfg.url_env) if cfg.url_env else None) and not cfg.url:
        return f"mcp: no URL (set {cfg.url_env})" if cfg.url_env else "mcp: no URL"
    try:
        async with await mcp_session(cfg, 20) as session:
            names = [t.name for t in (await session.list_tools()).tools]
            health = None
            if cfg.health_tool and cfg.health_tool in names:
                health = tool_payload(await session.call_tool(cfg.health_tool, {}))
    except Exception as exc:  # noqa: BLE001
        return f"mcp: could not connect: {_cause(exc)}"[:240]
    wanted = [t for t in (cfg.tool, cfg.status_tool, cfg.result_tool, cfg.cancel_tool, cfg.health_tool) if t]
    missing = [t for t in wanted if t not in names]
    if missing:
        return f"mcp: tools {', '.join(missing)} not offered (offers: {', '.join(names)})"
    if not isinstance(health, dict) or agent is None:
        return None
    if health.get("status") not in (None, "healthy"):
        return f"mcp: gateway reports {health.get('status')} (queue manager {health.get('queue_manager')})"
    if health.get("draining"):
        return "mcp: gateway is draining; submissions are paused"
    args = {**cfg.arguments, **agent.mcp_arguments}
    project = args.get("project")
    limits = health.get("answer_prompt_limits")
    if isinstance(limits, dict) and project and args.get("mode", "answer") == "answer":
        if project not in limits:
            return f"mcp: the gateway has no enabled answer project {project!r} (it has: {', '.join(sorted(limits))})"
        if cfg.max_prompt_chars and limits[project] < cfg.max_prompt_chars:
            return (f"mcp: the gateway allows {limits[project]:,} characters for {project!r}; the registry expects "
                    f"{cfg.max_prompt_chars:,}")
    elif cfg.max_prompt_chars and cfg.max_prompt_chars > 10000 and project:
        return (f"mcp: the gateway does not report per-project prompt limits (before 0.9), so {project!r} takes "
                f"10,000 characters, not {cfg.max_prompt_chars:,}")
    worker = args.get("agent")
    if worker and health.get(worker) not in (None, "enabled"):
        return f"mcp: worker {worker!r} is {health.get(worker)} on the gateway"
    login = ((health.get("auth") or {}).get(worker)) if worker else None
    if isinstance(login, dict) and login.get("state") in LOGIN_BLOCKING:
        why = f": {login['error']}" if login.get("error") else ""
        return (f"mcp: the {worker} worker's login is {LOGIN_WORDS[login['state']]}{why}. "
                f"{login.get('renew') or 'Renew it on the gateway host.'}")[:400]
    listed = (((health.get("models") or {}).get(worker) or {}).get("models")) if worker else None
    if listed:
        ids = [m.get("id") for m in listed if isinstance(m, dict)]
        if agent.model_id not in ids and not (worker == "claude" and agent.model_id.startswith("claude-")):
            # Claude Code lists aliases and a few extras but accepts any full claude-* id.
            return f"mcp: the {worker} worker's account does not offer {agent.model_id!r} (it lists: {', '.join(ids)})"
    return None


def _cause(exc: BaseException) -> str:
    """The MCP client wraps a refused connection in an exception group ("unhandled errors in a
    TaskGroup"); report the innermost error instead, e.g. "All connection attempts failed"."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _same_model(pinned: str, actual: str) -> bool:
    from .adapters.base import model_matches

    return model_matches(pinned, actual)


def _family_problems(registry: ModelRegistry, population: str) -> list[str]:
    agents = registry.agents(population)
    out = []
    fams = [a.family for a in agents]
    if len(agents) > 1 and len(set(fams)) < len(fams):
        out.append(f"{population}: agents share a weight family ({', '.join(fams)}); the protocol wants different families")
    by_ep: dict[str, list[AgentSpec]] = {}
    for a in agents:
        if a.endpoint:
            by_ep.setdefault(a.endpoint, []).append(a)
    for name, group in by_ep.items():
        ep = registry.endpoints[name]
        if ep.single_model and len({a.model_id for a in group}) > 1:
            out.append(f"{population}: endpoint {name} serves one model at a time but agents need "
                       f"{sorted({a.model_id for a in group})}")
    return out


async def preflight(registry: ModelRegistry, populations: list[str] | None = None,
                    agent_ids: set[str] | None = None, transport: httpx.AsyncBaseTransport | None = None,
                    probe: bool = True) -> dict:
    pops = populations or list(registry.populations)
    agents = [(p, a) for p in pops for a in registry.agents(p) if not agent_ids or a.agent_id in agent_ids]
    eps: dict[str, EndpointSpec] = {}
    for _, a in agents:
        r = registry.endpoint_for(a)
        if r and a.provider == "local":
            eps[r[0]] = r[1]
    cli_eps = {r[0]: r[1] for _, a in agents if a.provider in ("claude-cli", "codex-cli") and (r := registry.endpoint_for(a))}
    reports = dict(zip(eps, await asyncio.gather(*[probe_endpoint(n, e, transport=transport) for n, e in eps.items()])))
    agent_reports = []
    for pop, a in agents:
        r = registry.endpoint_for(a)
        ep_name = r[0] if r else None
        if a.provider == "mock":
            agent_reports.append(AgentReport(a.agent_id, pop, a.provider, a.model_id, a.family, None, True))
            continue
        if a.provider in KEY_ENVS:
            env = a.api_key_env or KEY_ENVS[a.provider]
            problem = None if os.environ.get(env) else f"{env} is not set"
            if problem is None:  # a metadata call: nothing is generated, so it runs without probe too
                problem = await probe_vendor(a, env)
            agent_reports.append(AgentReport(a.agent_id, pop, a.provider, a.model_id, a.family, a.provider,
                                             problem is None, problem))
            continue
        if a.provider in ("claude-cli", "codex-cli"):
            problem = await probe_cli(a.provider, cli_eps.get(ep_name) if ep_name else None)
            agent_reports.append(AgentReport(a.agent_id, pop, a.provider, a.model_id, a.family, a.provider,
                                             problem is None, problem))
            continue
        if a.provider == "mcp":
            # Health and tool lists only; a job is never submitted, so this runs without probe too.
            problem = await probe_mcp(registry.endpoints[a.endpoint].mcp, a)
            agent_reports.append(AgentReport(a.agent_id, pop, a.provider, a.model_id, a.family, a.endpoint,
                                             problem is None, problem))
            continue
        rep = reports[ep_name]
        if rep.error and not rep.models:
            problem = f"{ep_name}: {rep.error}"
        elif a.model_id not in rep.models:
            problem = (f"{ep_name} does not offer {a.model_id!r} to this key (it lists: {', '.join(rep.models) or 'nothing'})")
        elif rep.loaded is not None and a.model_id not in rep.loaded:
            problem = f"{ep_name}'s host reports {', '.join(rep.loaded) or 'nothing'} loaded, not {a.model_id!r}"
        elif probe:
            problem = await probe_call(eps[ep_name], a.model_id, transport)
        else:
            problem = None
        agent_reports.append(AgentReport(a.agent_id, pop, a.provider, a.model_id, a.family, ep_name, problem is None,
                                         problem))
    warnings = [w for p in pops for w in _family_problems(registry, p)]
    return {
        "ok": all(a.ok for a in agent_reports),
        "endpoints": [asdict(r) for r in reports.values()],
        "agents": [asdict(a) for a in agent_reports],
        "warnings": warnings,
        "checked_at": time.time(),
    }


_CACHE: dict[str, tuple[float, dict]] = {}
_STATUS: dict[int, tuple[float, dict]] = {}
_STATUS_LOCK = asyncio.Lock()


async def status_snapshot(registry: ModelRegistry, force: bool = False, ttl_s: float = 25.0) -> dict:
    """What is connected and which agents are ready, for the console's status pill. Preflight
    without generating calls (model lists, MCP health and logins, vendor key metadata), cached
    so that every open console polling it costs the model servers one check per ttl_s."""
    async with _STATUS_LOCK:  # one check at a time; callers arriving meanwhile get its answer
        hit = _STATUS.get(id(registry))
        if hit and not force and time.time() - hit[0] < ttl_s:
            return hit[1]
        rep = await preflight(registry, probe=False)
        real = [a for a in rep["agents"] if a["provider"] != "mock"]
        ready = sum(a["ok"] for a in real)
        rep["summary"] = {"ready": ready, "total": len(real),
                          "state": "none" if not real else "ok" if ready == len(real) else "down" if not ready else "partial"}
        _STATUS.clear()  # a newly activated registry replaces the old one's answer
        _STATUS[id(registry)] = (time.time(), rep)
        return rep


async def endpoint_snapshot(name: str, ep: EndpointSpec, ttl_s: float = 60.0) -> dict:
    """Cached probe for recording in run_started events (what was served when the run began)."""
    now = time.time()
    hit = _CACHE.get(name)
    if hit and now - hit[0] < ttl_s:
        return hit[1]
    rep = asdict(await probe_endpoint(name, ep))
    _CACHE[name] = (now, rep)
    return rep
