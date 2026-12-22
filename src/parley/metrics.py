"""Operational performance metrics: what the models and endpoints are doing.

Built from the event log alone (model_reply, transport_error, parse_failure,
slow_inference, model_version_mismatch, run rows), so the figures are always the
same ones the audit bundle carries. Separate from analysis.py, which is about the
experiment's outcomes; this is about the machinery.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime

from .storage import LabDB

ISSUE_TYPES = ("transport_error", "parse_failure", "slow_inference", "model_version_mismatch")


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    k = (len(vs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(vs) - 1)
    return round(vs[lo] + (vs[hi] - vs[lo]) * (k - lo), 2)


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def collect(db: LabDB, objects, experiment_id: str | None = None, *, bucket_s: int = 300) -> dict:
    events = db.list_events(experiment_id=experiment_id)
    runs = {r["run_id"]: r for r in db.list_runs(experiment_id)}
    agent_model = {}
    for r in runs.values():
        for a in r["config"]["agents"]:
            agent_model[a["agent_id"]] = {"model_id": a["model_id"], "provider": a["provider"],
                                          "endpoint": a.get("endpoint") or ("direct" if a.get("base_url") else a["provider"]),
                                          "family": a["family"]}

    per_agent: dict[str, dict] = defaultdict(lambda: {
        "calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "latency": [], "tps": [], "estimated": 0,
        "issues": defaultdict(int), "transport_kinds": defaultdict(int), "finish": defaultdict(int)})
    series: dict[int, dict] = defaultdict(lambda: {"calls": 0, "output_tokens": 0, "issues": 0})
    payload_cache = None

    for e in events:
        md = e.get("metadata") or {}
        agent = md.get("agent_id") or (e.get("actor") or {}).get("agent_id")
        t = int(_ts(e["created_at"]) // bucket_s * bucket_s)
        if e["event_type"] == "model_reply":
            if "output_tokens" not in md:
                # Older events carry only total tokens in metadata: read the payload once.
                from .events import EventLog  # noqa: PLC0415

                payload_cache = payload_cache or EventLog(db, objects, "")
                p = payload_cache.read_payload(e)
                md = {**md, "input_tokens": p.get("input_tokens") or 0, "output_tokens": p.get("output_tokens") or 0,
                      "finish_reason": p.get("finish_reason"), "latency_ms": p.get("latency_ms")}
            a = per_agent[agent]
            a["calls"] += 1
            a["input_tokens"] += md.get("input_tokens") or 0
            a["output_tokens"] += md.get("output_tokens") or 0
            a["cost_usd"] += md.get("cost_usd") or 0.0
            a["estimated"] += 1 if md.get("tokens_estimated") else 0
            if md.get("latency_ms") is not None:
                a["latency"].append(md["latency_ms"])
                # Tokens per second only from reported counts: an estimate would make a speed up.
                if md.get("output_tokens") and md["latency_ms"] > 0 and not md.get("tokens_estimated"):
                    a["tps"].append(md["output_tokens"] / (md["latency_ms"] / 1000))
            a["finish"][md.get("finish_reason") or "unknown"] += 1
            series[t]["calls"] += 1
            series[t]["output_tokens"] += md.get("output_tokens") or 0
        elif e["event_type"] in ISSUE_TYPES:
            per_agent[agent]["issues"][e["event_type"]] += 1
            if e["event_type"] == "transport_error":
                per_agent[agent]["transport_kinds"][md.get("kind") or "other"] += 1
            series[t]["issues"] += 1

    agents_out = []
    for agent, a in sorted(per_agent.items(), key=lambda kv: kv[0] or ""):
        if agent is None:
            continue
        info = agent_model.get(agent, {})
        agents_out.append({
            "agent_id": agent, **info,
            "calls": a["calls"], "input_tokens": a["input_tokens"], "output_tokens": a["output_tokens"],
            "calls_with_estimated_tokens": a["estimated"],
            "cost_usd": round(a["cost_usd"], 6),
            "latency_ms_p50": _pct(a["latency"], 0.5), "latency_ms_p95": _pct(a["latency"], 0.95),
            "latency_ms_max": max(a["latency"]) if a["latency"] else None,
            "tokens_per_s_p50": _pct(a["tps"], 0.5), "tokens_per_s_p05": _pct(a["tps"], 0.05),
            "issues": dict(a["issues"]), "transport_kinds": dict(a["transport_kinds"]), "finish_reasons": dict(a["finish"]),
            "error_rate": round(a["issues"].get("transport_error", 0) / max(1, a["calls"] + a["issues"].get("transport_error", 0)), 4),
            "parse_failure_rate": round(a["issues"].get("parse_failure", 0) / max(1, a["calls"]), 4),
        })

    endpoints: dict[str, dict] = defaultdict(lambda: {"calls": 0, "output_tokens": 0, "cost_usd": 0.0, "agents": [],
                                                      "transport_errors": 0, "latency": []})
    for a in agents_out:
        ep = endpoints[a.get("endpoint") or "?"]
        ep["calls"] += a["calls"]
        ep["output_tokens"] += a["output_tokens"]
        ep["cost_usd"] += a["cost_usd"]
        ep["agents"].append(a["agent_id"])
        ep["transport_errors"] += a["issues"].get("transport_error", 0)
        ep["latency"] += per_agent[a["agent_id"]]["latency"]
    endpoints_out = [{"endpoint": n, "calls": e["calls"], "output_tokens": e["output_tokens"],
                      "cost_usd": round(e["cost_usd"], 6), "agents": e["agents"], "transport_errors": e["transport_errors"],
                      "latency_ms_p50": _pct(e["latency"], 0.5), "latency_ms_p95": _pct(e["latency"], 0.95)}
                     for n, e in sorted(endpoints.items())]

    arms: dict[tuple, dict] = defaultdict(lambda: {"runs": 0, "durations": [], "calls": 0, "tokens": 0, "cost": 0.0,
                                                   "status": defaultdict(int)})
    run_calls: dict[str, int] = defaultdict(int)
    run_tokens: dict[str, int] = defaultdict(int)
    run_cost: dict[str, float] = defaultdict(float)
    for e in events:
        if e["event_type"] == "model_reply":
            run_calls[e["run_id"]] += 1
            run_tokens[e["run_id"]] += (e.get("metadata") or {}).get("tokens", 0)
            run_cost[e["run_id"]] += (e.get("metadata") or {}).get("cost_usd", 0.0)
    for r in runs.values():
        k = (r["population"], r["arm"])
        arms[k]["runs"] += 1
        arms[k]["status"][r["status"]] += 1
        arms[k]["calls"] += run_calls[r["run_id"]]
        arms[k]["tokens"] += run_tokens[r["run_id"]]
        arms[k]["cost"] += run_cost[r["run_id"]]
        if r.get("started_at") and r.get("finished_at"):
            arms[k]["durations"].append(_ts(r["finished_at"]) - _ts(r["started_at"]))
    arms_out = [{"population": p, "arm": arm, "runs": v["runs"], "status": dict(v["status"]),
                 "calls_per_run": round(v["calls"] / v["runs"], 2) if v["runs"] else None,
                 "tokens_per_run": round(v["tokens"] / v["runs"]) if v["runs"] else None,
                 "cost_per_run_usd": round(v["cost"] / v["runs"], 6) if v["runs"] else None,
                 "duration_s_p50": _pct(v["durations"], 0.5), "duration_s_p95": _pct(v["durations"], 0.95)}
                for (p, arm), v in sorted(arms.items())]

    statuses: dict[str, int] = defaultdict(int)
    for r in runs.values():
        statuses[r["status"]] += 1
    total_calls = sum(a["calls"] for a in agents_out)
    return {
        "totals": {
            "runs": len(runs), "status": dict(statuses), "calls": total_calls,
            "input_tokens": sum(a["input_tokens"] for a in agents_out),
            "output_tokens": sum(a["output_tokens"] for a in agents_out),
            "cost_usd": round(sum(a["cost_usd"] for a in agents_out), 6),
            "issues": {t: sum(a["issues"].get(t, 0) for a in agents_out) for t in ISSUE_TYPES},
            "latency_ms_p50": statistics.median([x for v in per_agent.values() for x in v["latency"]] or [0]) if total_calls else None,
        },
        "agents": agents_out,
        "endpoints": endpoints_out,
        "arms": arms_out,
        "series": [{"t": t, **v} for t, v in sorted(series.items())],
        "bucket_s": bucket_s,
    }
