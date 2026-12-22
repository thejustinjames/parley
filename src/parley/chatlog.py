"""The console's chat log: agent messages and run milestones across runs, oldest first, read
after a cursor so the page can append what is new. Evaluation-private events never appear."""

from __future__ import annotations

import json

from .storage import get_verified

SHOWN = ("run_started", "agent_message", "exchange", "convergence_stop", "synthesis_role", "ensemble_aggregate",
         "facilitator_message", "final_answer", "run_stopped", "run_failed")
ANSWER_CHARS = 6000


def _cut(text, n: int = ANSWER_CHARS) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= n else text[:n] + f"… [{len(text) - n:,} more characters in the run view]"


def _content(event_type: str, p: dict) -> dict:
    if event_type == "agent_message":
        o = p.get("output") or {}
        return {"valid": p.get("valid", True), "attempts": p.get("attempts"), "answer": _cut(o.get("answer")),
                "disagreements": [_cut(d, 600) for d in (o.get("disagreements") or [])[:6]],
                "claims": len(o.get("claims") or []), "abstain": bool(o.get("abstain"))}
    if event_type == "final_answer":
        return {"answer": _cut((p.get("final") or {}).get("answer"))}
    if event_type == "ensemble_aggregate":
        return {"answer": _cut((p.get("output") or {}).get("answer")), "method": p.get("method")}
    if event_type == "exchange":
        return {"speaker_order": p.get("speaker_order"), "labels": p.get("labels")}
    if event_type == "convergence_stop":
        return {"reason": p.get("reason")}
    if event_type == "synthesis_role":
        return {"agent_id": p.get("agent_id") or p.get("synthesiser")}
    if event_type == "facilitator_message":
        return {"text": _cut(p.get("text"), 2000), "author": p.get("author")}
    if event_type == "run_stopped":
        return {"status": p.get("status"), "reason": p.get("reason")}
    if event_type == "run_failed":
        return {"error": _cut(p.get("error"), 600)}
    return {}


def chat_log(db, objects, registry, experiment_id: str | None = None, after: str | None = None,
             limit: int = 300) -> dict:
    runs = {str(r["run_id"]): r for r in db.list_runs(experiment_id)} if experiment_id else \
        {str(r["run_id"]): r for e in db.list_experiments() for r in db.list_runs(e["experiment_id"])}
    slugs = {str(e["experiment_id"]): e["slug"] for e in db.list_experiments()}
    rows = [r for r in db.list_events(experiment_id=experiment_id) if r["visibility"] != "evaluation_private"]
    rows.sort(key=lambda r: (str(r["created_at"]), str(r["event_id"])))
    cursor_of = lambda r: f"{r['created_at']}|{r['event_id']}"  # noqa: E731

    model_of = {}
    for run in runs.values():
        for agent in (run.get("config") or {}).get("agents", []):
            model_of.setdefault(agent.get("agent_id"), agent.get("model_id"))
    # Who is mid-call: a context was recorded for a step whose message has not arrived.
    done = {(str(r["run_id"]), r["step_key"].rsplit(":", 1)[0]) for r in rows if r["event_type"] == "agent_message"}
    pending = []
    for r in rows:
        run = runs.get(str(r["run_id"]))
        if (r["event_type"] == "context_snapshot" and run and run["status"] == "running"
                and (str(r["run_id"]), r["step_key"].rsplit(":", 1)[0]) not in done):
            agent_id = (r["metadata"] or {}).get("agent_id")  # the snapshot's actor is the orchestrator
            pending.append({"run_id": str(r["run_id"]), "agent_id": agent_id,
                            "model_id": model_of.get(agent_id), "phase": r["phase"], "round": r["round"],
                            "since": str(r["created_at"])})

    shown = [r for r in rows if r["event_type"] in SHOWN]
    if after:
        shown = [r for r in shown if cursor_of(r) > after]
    else:
        shown = shown[-limit:]  # first load: the most recent part of the log
    more = len(shown) > limit
    shown = shown[:limit]
    out = []
    for r in shown:
        run = runs.get(str(r["run_id"])) or {}
        try:
            payload = json.loads(get_verified(objects, r["payload_object_key"], r["payload_sha256"]))
            integrity = "ok"
        except Exception as exc:  # noqa: BLE001
            payload, integrity = {}, f"integrity failure: {exc}"
        actor = r["actor"] or {}
        out.append({"event_id": str(r["event_id"]), "run_id": str(r["run_id"]), "created_at": str(r["created_at"]),
                    "event_type": r["event_type"], "phase": r["phase"], "round": r["round"],
                    "agent_id": actor.get("agent_id"), "model_id": actor.get("model_id"), "provider": actor.get("provider"),
                    "experiment": slugs.get(str(run.get("experiment_id"))), "population": run.get("population"),
                    "arm": run.get("arm"), "task_id": run.get("task_id"), "replicate": run.get("replicate_no"),
                    "content": _content(r["event_type"], payload), "integrity": integrity})

    models = sorted({a.model_id for specs in (registry.populations.values() if registry else []) for a in specs}
                    | {e["model_id"] for e in out if e["model_id"]} | {p["model_id"] for p in pending if p["model_id"]})
    return {"events": out, "pending": pending, "models": models, "more": more,
            "cursor": cursor_of(shown[-1]) if shown else after}
