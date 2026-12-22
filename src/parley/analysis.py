"""Scoring reports: per-arm summaries and the protocol's key estimands.

Comparisons are paired by task: for each estimand only tasks scored in both arms
count, replicate scores are averaged within a task first, and confidence intervals
come from a seeded bootstrap over tasks. Failed, abstained and invalid runs are
reported, not dropped.
"""

from __future__ import annotations

import random
import statistics
from collections import defaultdict

from .storage import LabDB

ESTIMANDS = [
    ("debate_effect_no_memory", "debate", "ensemble", "Score(D) - Score(C)"),
    ("memory_effect_with_debate", "debate_memory", "debate", "Score(E) - Score(D)"),
    ("memory_effect_without_debate", "ensemble_memory", "ensemble", "Score(F) - Score(C)"),
    ("solo_memory_effect", "solo_memory", "solo", "Score(B) - Score(A)"),
    # Protocol extension, 22 Dec 2026: the swarm arm against the same agents answering independently,
    # and against the same agents debating.
    ("swarm_vs_ensemble", "swarm", "ensemble", "Score(G) - Score(C)"),
    ("swarm_vs_debate", "swarm", "debate", "Score(G) - Score(D)"),
]


def bootstrap_ci(diffs: list[float], *, n: int = 2000, seed: int = 0, alpha: float = 0.05) -> tuple[float, float] | None:
    if len(diffs) < 2:
        return None
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(diffs, k=len(diffs))) for _ in range(n))
    return means[int(alpha / 2 * n)], means[int((1 - alpha / 2) * n) - 1]


FACILITATION_EVENTS = {"facilitator_message", "facilitator_continue", "observer_override"}


def facilitated_runs(db: LabDB, experiment_id: str) -> set[str]:
    """Runs a human stepped into: a note, a "continue" in step-through mode, an override of a
    plugin's hold, or a context that carried human annotations."""
    out = set()
    for e in db.list_events(experiment_id=experiment_id):
        if e["event_type"] in FACILITATION_EVENTS or (
                e["event_type"] == "context_snapshot" and (e["metadata"] or {}).get("annotations")):
            out.add(e["run_id"])
    return out


def run_values(scores: list[dict], metric: str, submission: str, exclude: set[str]) -> dict[str, float]:
    """{run_id: value}, the latest score for each run (a re-score supersedes)."""
    out: dict[str, float] = {}
    for s in sorted(scores, key=lambda s: s["created_at"]):
        if s["metric"] == metric and s["submission"] == submission and s["value"] is not None \
                and s["run_id"] not in exclude:
            out[s["run_id"]] = float(s["value"])
    return out


def task_means(scores: list[dict], metric: str, submission: str, exclude: set[str]) -> dict[tuple, dict[str, float]]:
    """{(population, arm): {task_id: mean over replicates}}"""
    acc: dict[tuple, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    seen = set()
    # Later scores for the same run/metric/submission (e.g. a human re-score) supersede earlier ones.
    for s in sorted(scores, key=lambda s: s["created_at"], reverse=True):
        if s["metric"] != metric or s["submission"] != submission or s["value"] is None or s["run_id"] in exclude:
            continue
        k = (s["run_id"], s["metric"], s["submission"])
        if k in seen:
            continue
        seen.add(k)
        acc[(s["population"], s["arm"])][s["task_id"]].append(float(s["value"]))
    return {k: {t: statistics.fmean(v) for t, v in tasks.items()} for k, tasks in acc.items()}


def report(db: LabDB, experiment_id: str, *, metric: str = "accuracy", exclude_facilitated: bool = True) -> dict:
    exclude = facilitated_runs(db, experiment_id) if exclude_facilitated else set()
    scores = db.list_scores(experiment_id=experiment_id)
    runs = db.list_runs(experiment_id)
    events = db.list_events(experiment_id=experiment_id)
    final = task_means(scores, metric, "final", exclude)
    per_run_final = run_values(scores, metric, "final", exclude)
    initial = task_means(scores, metric, "initial", exclude)

    usage: dict[str, dict[str, float]] = defaultdict(lambda: {"tokens": 0, "cost_usd": 0.0, "calls": 0, "estimated": 0})
    for e in events:
        if e["event_type"] == "model_reply":
            u = usage[e["run_id"]]
            u["tokens"] += e["metadata"].get("tokens", 0)
            u["cost_usd"] += e["metadata"].get("cost_usd", 0.0)
            u["calls"] += 1
            u["estimated"] += 1 if e["metadata"].get("tokens_estimated") else 0

    arms = []
    for (pop, arm) in sorted({(r["population"], r["arm"]) for r in runs}):
        rs = [r for r in runs if r["population"] == pop and r["arm"] == arm]
        f = final.get((pop, arm), {})
        i = initial.get((pop, arm), {})
        # Correct answers counted per run, like the cost and tokens they are divided into.
        n_correct = sum(per_run_final.get(r["run_id"], 0.0) for r in rs)
        unscored = [r for r in rs if r["run_id"] not in per_run_final and r["run_id"] not in exclude]
        cost = sum(usage[r["run_id"]]["cost_usd"] for r in rs)
        tokens = sum(usage[r["run_id"]]["tokens"] for r in rs)
        fixed = broke = 0
        for t in f:
            if t in i:
                fixed += int(i[t] < 0.5 <= f[t])
                broke += int(i[t] >= 0.5 > f[t])
        abst = [s for s in scores if s["metric"] == "abstained" and s["submission"] == "final"
                and s["population"] == pop and s["arm"] == arm and s["value"]]
        invalid = [s for s in scores if s["metric"] == "invalid_output" and s["population"] == pop and s["arm"] == arm]
        arms.append({
            "population": pop, "arm": arm, "runs": len(rs),
            "status": dict(sorted(_count(r["status"] for r in rs).items())),
            "tasks_scored": len(f),
            # Runs with no final score (failed, budget-stopped, unfinished, awaiting a judge): the
            # means are over scored runs only, so read them beside this.
            "runs_without_final_score": len(unscored),
            "final_mean": statistics.fmean(f.values()) if f else None,
            "initial_mean": statistics.fmean(i.values()) if i else None,
            "debate_fixed": fixed, "debate_broke": broke,
            "abstained_final": len(abst), "invalid_outputs": len(invalid),
            "budget_stopped": sum(1 for r in rs if (r["stop_reason"] or "").startswith("budget:")),
            "tokens": tokens, "cost_usd": round(cost, 6), "calls": sum(usage[r["run_id"]]["calls"] for r in rs),
            # Calls whose tokens the route did not report, estimated from the text (characters/4).
            "calls_with_estimated_tokens": sum(usage[r["run_id"]]["estimated"] for r in rs),
            "cost_per_correct_usd": round(cost / n_correct, 6) if n_correct else None,
            "tokens_per_correct": round(tokens / n_correct, 1) if n_correct else None,
        })

    estimands = []
    pops = sorted({r["population"] for r in runs})
    for pop in pops:
        for name, a, b, formula in ESTIMANDS:
            fa, fb = final.get((pop, a)), final.get((pop, b))
            if not fa or not fb:
                continue
            paired = sorted(set(fa) & set(fb))
            diffs = [fa[t] - fb[t] for t in paired]
            estimands.append({
                "population": pop, "estimand": name, "formula": formula, "n_tasks": len(paired),
                "mean_diff": statistics.fmean(diffs) if diffs else None,
                "ci95": bootstrap_ci(diffs), "per_task": dict(zip(paired, diffs)),
            })
    if {"frontier", "local"} <= set(pops):
        def uplift(pop: str) -> dict[str, float]:
            e, c = final.get((pop, "debate_memory"), {}), final.get((pop, "ensemble"), {})
            return {t: e[t] - c[t] for t in set(e) & set(c)}
        ul, uf = uplift("local"), uplift("frontier")
        common = sorted(set(ul) & set(uf))
        diffs = [ul[t] - uf[t] for t in common]
        if diffs:
            estimands.append({
                "population": "local-vs-frontier", "estimand": "local_vs_frontier_uplift",
                "formula": "[E(L)-C(L)] - [E(F)-C(F)]  (interaction contrast; interpret cautiously)",
                "n_tasks": len(common), "mean_diff": statistics.fmean(diffs), "ci95": bootstrap_ci(diffs),
                "per_task": dict(zip(common, diffs)),
            })
    return {"metric": metric, "excluded_facilitated_runs": sorted(exclude), "arms": arms, "estimands": estimands,
            "caveat": "Pilot figures. Operational checks, not evidence that multi-agent reasoning is superior."}


def _count(values) -> dict:
    out: dict = defaultdict(int)
    for v in values:
        out[v] += 1
    return out
