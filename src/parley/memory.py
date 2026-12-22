"""Versioned derived memory and handover packets.

Memory is derived context, never an imagined inner life. Each item links back to
the events it came from. Writes happen only after a run is scored (phase 6), and
only from agent-visible material: gold answers and evaluator rationale never enter
memory. Scopes keep arms and replicates from contaminating each other.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import PROTOCOL_VERSION
from .storage import LabDB, ObjectStore, get_verified
from .util import approx_tokens, canonical_json, new_id

_WORD = re.compile(r"[a-z0-9]{3,}")


def memory_scope(population: str, arm: str, replicate_no: int) -> str:
    return f"{population}/{arm}/r{replicate_no}"


@dataclass
class Handover:
    packet: dict
    text: str
    memory_ids: list[str]
    tokens: int


def _terms(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def load_items(db: LabDB, objects: ObjectStore, experiment_id: str, scope: str) -> list[tuple[dict, dict]]:
    out = []
    for row in db.list_memory(experiment_id, scope):
        content = json.loads(get_verified(objects, row["content_object_key"], row["content_sha256"]))
        out.append((row, content))
    return out


def build_handover(db: LabDB, objects: ObjectStore, *, experiment_id: str, source_sha256: str, scope: str,
                   task: dict, mode: str, budget_tokens: int, annotations: list[dict] | None = None) -> Handover:
    """Assemble the handover packet for one task, within a token budget.

    `full`: whole memory items, most relevant first. `summary`: one line per item
    with its lineage. `none`: an empty packet (the control condition).
    """
    items = load_items(db, objects, experiment_id, scope) if mode != "none" else []
    query = _terms(task.get("prompt", ""))
    ranked = sorted(
        items,
        key=lambda rc: (-len(query & _terms(json.dumps(rc[1]))), -rc[0]["memory_version"]),
    )
    verified, open_q, disagreements, invalidated, used = [], [], [], [], []
    lines: list[str] = []
    spent = 0
    for row, content in ranked:
        if mode == "summary":
            claims = content.get("claims") or []
            top = max(claims, key=lambda c: c.get("confidence", 0))["claim"] if claims else ""
            entry = (f"- [memory v{row['memory_version']} from task {content['task_id']}, "
                     f"events {','.join(e[:8] for e in content['lineage_event_ids'][:3])}] "
                     f"answer: {content['final_answer'][:240]} | key claim: {top[:200]} | "
                     f"state: {row['verification_state']}")
        else:
            entry = json.dumps({"memory_version": row["memory_version"], **content}, ensure_ascii=False)
        cost = approx_tokens(entry)
        if spent + cost > budget_tokens:
            continue
        spent += cost
        lines.append(entry)
        used.append(row["memory_id"])
        disagreements += content.get("disagreements", [])
        open_q += content.get("uncertainties", [])
        invalidated += content.get("invalidated_claims", [])
        if row["verification_state"] == "verified":
            verified.append(content.get("final_answer"))
    packet = {
        "handover_version": 1,
        "source_transcript_sha256": source_sha256,
        "protocol_version": PROTOCOL_VERSION,
        "memory_scope": scope,
        "mode": mode,
        "run_lineage": sorted({c["run_id"] for r, c in ranked if r["memory_id"] in used}),
        "verified_facts": verified,
        "open_questions": open_q[:20],
        "disagreements": disagreements[:20],
        "invalidated_claims": invalidated,
        "memory_budget_tokens": budget_tokens,
        "memory_tokens_used": spent,
        "retrieval_policy": "source-first, cite-lineage, no hidden-rubric access",
    }
    if annotations:
        packet["human_annotations"] = [
            {"annotation_id": a["annotation_id"], "kind": a["kind"], "target": a["target_ref"], "body": a["body"]}
            for a in annotations
        ]
    text = "\n".join(lines) if lines else "(no prior memory in this scope)"
    return Handover(packet=packet, text=text, memory_ids=used, tokens=spent)


def memory_content_from_run(run: dict, task: dict, final_output: dict, initial_outputs: dict[str, dict],
                            lineage_event_ids: list[str], invalidated: list[str]) -> dict:
    """Only agent-visible facts: the run's own answers, claims and dissent."""
    return {
        "run_id": run["run_id"],
        "task_id": task["task_id"],
        "category": task["category"],
        "arm": run["arm"],
        "final_answer": final_output.get("answer", ""),
        "claims": final_output.get("claims", []),
        "uncertainties": final_output.get("uncertainties", []),
        "disagreements": final_output.get("disagreements", []),
        "initial_answers_anonymised": sorted(o.get("answer", "") for o in initial_outputs.values()),
        "invalidated_claims": invalidated,
        "lineage_event_ids": lineage_event_ids,
    }


def write_memory_item(db: LabDB, objects: ObjectStore, *, experiment_id: str, experiment_slug: str, scope: str,
                      run_id: str | None, content: dict, verification_state: str,
                      namespace: str = "agent_memory") -> dict:
    if not content.get("lineage_event_ids") and namespace == "agent_memory":
        raise ValueError("memory items must cite the events they derive from")
    memory_id = new_id()
    key = f"memory/{experiment_slug}/{scope}/{memory_id}.json"
    digest = objects.put(key, canonical_json(content))
    return db.insert_memory_item({
        "memory_id": memory_id,
        "experiment_id": experiment_id,
        "scope": scope,
        "namespace": namespace,
        "run_id": run_id,
        "lineage_event_ids": content.get("lineage_event_ids", []),
        "content_object_key": key,
        "content_sha256": digest,
        "verification_state": verification_state,
    })
