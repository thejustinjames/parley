"""Live topology: what is connected to what, and what is talking right now.

Derived from the database, not from in-process state, so a worker started from the CLI
on another machine shows up as well as the console's own worker. A call is "in flight"
when a running run has logged the context it sent to an agent but not yet the reply.
Agents never talk to each other directly: in critique and revision the orchestrator
relays anonymised peer answers, and those relays are shown as peer links.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .config import ModelRegistry
from .storage import LabDB

VENDOR = {"anthropic": "Anthropic API", "openai": "OpenAI API", "gemini": "Google Gemini API",
          "claude-cli": "Claude Code session", "codex-cli": "Codex session", "mock": "Mock (offline)"}


FAMILY_VENDOR = {"anthropic": "Anthropic", "openai": "OpenAI", "google": "Google", "gemini": "Google"}
PROVIDER_ROUTE = {  # provider -> (harness, vendor)
    "anthropic": ("API", "Anthropic"), "openai": ("API", "OpenAI"), "gemini": ("API", "Google"),
    "claude-cli": ("Claude Code", "Anthropic"), "codex-cli": ("Codex", "OpenAI"), "mock": ("mock", None),
}
WORKER_HARNESS = {"claude": "Claude Code", "codex": "Codex", "gemini": "Gemini CLI"}


def route_of(a: dict, ep) -> dict:
    """How a call reaches the model: through which machine, wrapped in which harness, served by whom.

    For local models the vendor is None: the weights run on the lab's own hardware.
    """
    provider = a["provider"]
    harness, vendor = PROVIDER_ROUTE.get(provider, (None, None))
    gateway, transport = None, None
    if provider == "local":
        harness = a.get("runtime") or (ep.kind if ep else "openai-compatible")
        gateway = ep.host if ep else None
        transport = "OpenAI-compatible HTTP"
    elif provider == "mcp" and ep and ep.mcp:
        args = {**ep.mcp.arguments, **(a.get("mcp_arguments") or {})}
        harness = WORKER_HARNESS.get(args.get("agent"), f"MCP tool {ep.mcp.tool}")
        vendor = FAMILY_VENDOR.get(a.get("family"))
        gateway = ep.mcp.gateway or ep.host
        transport = "MCP job queue" if ep.mcp.mode == "queue" else "MCP tool"
    elif provider in ("claude-cli", "codex-cli"):
        gateway = "the harness host"
        transport = "CLI session"
    elif provider in ("anthropic", "openai", "gemini"):
        transport = "vendor API"
    return {"harness": a.get("harness") or harness, "vendor": a.get("vendor") or vendor,
            "gateway": gateway, "transport": transport}


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _endpoint_key(agent: dict) -> str:
    if agent.get("endpoint"):
        return agent["endpoint"]
    if agent.get("base_url"):
        return f"{agent['agent_id']}-direct"
    return agent["provider"]


def snapshot(db: LabDB, registry: ModelRegistry | None, *, worker: dict | None = None,
             window_s: int = 60, experiment_id: str | None = None) -> dict:
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=window_s)
    agents: dict[str, dict] = {}
    endpoints: dict[str, dict] = {}

    def add_agent(a: dict, source: str) -> None:
        ep = _endpoint_key(a)
        spec = registry.endpoints.get(ep) if registry else None
        if a["agent_id"] not in agents:
            agents[a["agent_id"]] = {"agent_id": a["agent_id"], "model_id": a["model_id"], "family": a.get("family"),
                                     "provider": a["provider"], "endpoint": ep, "source": source,
                                     **route_of(a, spec),
                                     "in_flight": 0, "recent_calls": 0, "recent_tokens": 0, "recent_errors": 0,
                                     "phase": None}
        if ep not in endpoints:
            gateway = spec.mcp.gateway if spec and spec.mcp else None
            endpoints[ep] = {"id": ep, "label": gateway or VENDOR.get(ep, ep),
                             "host": (spec.host if spec else None) or ("vendor" if ep in VENDOR else None),
                             "kind": ("MCP queue" if spec.mcp.mode == "queue" else "MCP") if spec and spec.mcp
                             else spec.kind if spec else a["provider"],
                             "base_url": spec.base_url if spec else None, "in_flight": 0, "recent_calls": 0,
                             "recent_errors": 0}

    if registry:
        for pop, specs in registry.populations.items():
            for s in specs:
                add_agent(s.model_dump(mode="json"), f"registry:{pop}")
        for j in registry.judges:
            add_agent(j.model_dump(mode="json"), "registry:judge")

    running = db.list_runs(experiment_id, "running") + db.list_runs(experiment_id, "paused")
    runs_out = []
    peer_links = set()
    for r in running:
        for a in r["config"]["agents"]:
            add_agent(a, "run")
        events = db.list_events(run_id=r["run_id"])
        has_ctx, has_msg = {}, set()
        for e in events:
            sk = e.get("step_key") or ""
            if sk.endswith(":context"):
                has_ctx[sk[: -len(":context")]] = e
            elif sk.endswith(":message"):
                has_msg.add(sk[: -len(":message")])
        flying = []
        if r["status"] == "running":
            for base, ev in has_ctx.items():
                if base not in has_msg:
                    aid = (ev.get("metadata") or {}).get("agent_id")
                    if aid in agents:
                        agents[aid]["in_flight"] += 1
                        agents[aid]["phase"] = ev.get("phase")
                        flying.append({"agent_id": aid, "phase": ev.get("phase"), "round": ev.get("round"),
                                       "since": ev["created_at"]})
        last = events[-1] if events else None
        phase = last.get("phase") if last else None
        ids = [a["agent_id"] for a in r["config"]["agents"]]
        if phase in ("critique", "revision") and len(ids) > 1:
            for i, x in enumerate(ids):
                for y in ids[i + 1:]:
                    peer_links.add((x, y))
        runs_out.append({"run_id": r["run_id"], "arm": r["arm"], "population": r["population"], "task_id": r["task_id"],
                         "status": r["status"], "phase": phase, "round": last.get("round") if last else None,
                         "worker": r.get("claimed_by"), "agents": ids, "in_flight": flying,
                         "last_event": last["event_type"] if last else None})

    recent = [e for e in db.query("SELECT * FROM events WHERE created_at >= ? ORDER BY created_at",
                                  (cutoff.isoformat(),))]
    recent_events = 0
    for e in recent:
        recent_events += 1
        md = e.get("metadata") or {}
        aid = md.get("agent_id")
        if aid not in agents:
            continue
        if e["event_type"] == "model_reply":
            agents[aid]["recent_calls"] += 1
            agents[aid]["recent_tokens"] += md.get("tokens", 0)
        elif e["event_type"] in ("transport_error", "model_version_mismatch"):
            agents[aid]["recent_errors"] += 1

    vendors: dict[str, dict] = {}
    for a in agents.values():
        if a.get("vendor"):
            v = vendors.setdefault(a["vendor"], {"id": a["vendor"], "in_flight": 0, "recent_calls": 0, "recent_errors": 0})
            v["in_flight"] += a["in_flight"]
            v["recent_calls"] += a["recent_calls"]
            v["recent_errors"] += a["recent_errors"]
    for a in agents.values():
        ep = endpoints[a["endpoint"]]
        ep["in_flight"] += a["in_flight"]
        ep["recent_calls"] += a["recent_calls"]
        ep["recent_errors"] += a["recent_errors"]

    actions = [a for a in db.list_actions() if _parse(a["created_at"]) >= cutoff]
    workers = sorted({r["worker"] for r in runs_out if r.get("worker")})
    if worker and worker.get("running") and "console-worker" not in workers:
        workers.append("console-worker")
    return {
        "at": now.isoformat(),
        "window_s": window_s,
        "endpoints": sorted(endpoints.values(), key=lambda e: (e["host"] or "~", e["id"])),
        "agents": sorted(agents.values(), key=lambda a: (a["endpoint"], a["agent_id"])),
        "vendors": sorted(vendors.values(), key=lambda v: v["id"]),
        "runs": runs_out,
        "peer_links": [list(p) for p in sorted(peer_links)],
        "workers": workers,
        "recent_events": recent_events,
        "operator_actions": [{"actor": a["actor"], "action": a["action"], "at": a["created_at"]} for a in actions[-10:]],
    }
