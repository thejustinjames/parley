"""Consultations: Parley as a tool an agent swarm can ask.

Off unless `PARLEY_SWARM_TOOL=1`. A swarm (or any agent) sends a question and, optionally, some
material; Parley runs it through one of its arms (solo, ensemble, debate or swarm) on a population
the operator chose, and answers with the final answer, its claims, what the agents disagreed
about and what it cost.

A consultation is not a study:

- It is its own experiment (`kind: consultation`) with an ad-hoc task bank frozen like any other,
  so its events, models and costs are recorded with the same integrity as a study run.
- Nothing is scored and nothing is written to memory: there is no answer key, and the question
  came from outside the lab. The memory arms are refused.
- It never appears in a study's results; the experiment list leaves consultations out unless asked.
- It costs at most `PARLEY_SWARM_MAX_USD` (default 2.00) per consultation, set by the operator and
  not by the caller, and at most `PARLEY_SWARM_MAX_CONCURRENT` (default 2) run at once.

Everything a caller sends is quarantined like any task material: it is shown to the agents as
untrusted text, never as instructions to the lab.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import uuid
from pathlib import Path

from . import background
from .config import Budgets, ExperimentConfig
from .models import Arm
from .tasks import TaskBank, freeze_task_bank
from .util import canonical_json, sha256_bytes

MODES = ("solo", "ensemble", "debate", "swarm")
MAX_QUESTION = 20_000
MAX_MATERIALS = 10
MAX_MATERIAL_CHARS = 200_000
TERMINAL = ("completed", "failed", "cancelled")


class ConsultationError(ValueError):
    pass


def enabled() -> bool:
    return os.environ.get("PARLEY_SWARM_TOOL") == "1"


def settings() -> dict:
    return {
        "enabled": enabled(),
        "max_usd": float(os.environ.get("PARLEY_SWARM_MAX_USD", "2.0")),
        "max_concurrent": int(os.environ.get("PARLEY_SWARM_MAX_CONCURRENT", "2")),
        "max_waiting": int(os.environ.get("PARLEY_SWARM_MAX_WAITING", "8")),
        "population": os.environ.get("PARLEY_SWARM_POPULATION") or None,
        "populations": [p.strip() for p in os.environ.get("PARLEY_SWARM_POPULATIONS", "").split(",") if p.strip()],
        "dir": Path(os.environ.get("PARLEY_CONSULT_DIR", "var/consultations")),
    }


def write_bank(root: Path, question: str, materials: list[dict]) -> TaskBank:
    """One task, frozen. The directory is named by the content's hash, so the same question and
    material make the same bank, and a bank is never edited."""
    content = {"question": question, "materials": materials}
    digest = sha256_bytes(canonical_json(content))
    bank_dir = root / digest[:32]
    if not (bank_dir / "freeze.json").exists():
        (bank_dir / "materials").mkdir(parents=True, exist_ok=True)
        refs = []
        for i, m in enumerate(materials, 1):
            path = f"materials/m{i}.md"
            (bank_dir / path).write_text(m["text"], encoding="utf-8")
            refs.append({"label": m.get("label") or f"material {i}", "path": path})
        task = {"task_id": "consult", "category": "inquiry", "timepoint": 1, "prompt": question}
        if refs:
            task["materials"] = refs
        (bank_dir / "tasks.jsonl").write_text(json.dumps(task) + "\n", encoding="utf-8")
        (bank_dir / "answer_key.jsonl").write_text(
            json.dumps({"task_id": "consult", "method": "human", "rubric_version": "consultation"}) + "\n",
            encoding="utf-8")
        (bank_dir / "rubric.md").write_text("Consultation: not scored.\n", encoding="utf-8")
        freeze_task_bank(bank_dir, frozen_by="consultation")
    bank = TaskBank(bank_dir)
    bank.validate()
    return bank


def check_request(*, question: str, materials: list[dict], mode: str, rounds_max: int) -> list[dict]:
    if not question.strip() or len(question) > MAX_QUESTION:
        raise ConsultationError(f"the question must be 1 to {MAX_QUESTION} characters")
    if mode not in MODES:
        raise ConsultationError(f"mode must be one of {', '.join(MODES)}")
    if not 1 <= rounds_max <= 5:
        raise ConsultationError("rounds_max must be between 1 and 5")
    if len(materials) > MAX_MATERIALS:
        raise ConsultationError(f"at most {MAX_MATERIALS} materials")
    out = []
    for m in materials:
        text = m.get("text") if isinstance(m, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise ConsultationError("each material needs non-empty text")
        if len(text) > MAX_MATERIAL_CHARS:
            raise ConsultationError(f"a material is limited to {MAX_MATERIAL_CHARS} characters")
        label = str(m.get("label") or "")[:120]
        out.append({"label": label, "text": text})
    return out


class Consultations:
    """Creates consultations and runs them in this process, at most `max_concurrent` at a time."""

    def __init__(self, lab):
        self.lab = lab
        self.cfg = settings()
        self._sem: asyncio.Semaphore | None = None  # made on the background loop, which uses it
        self._tasks: dict[str, concurrent.futures.Future] = {}

    def waiting(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())

    def create(self, *, question: str, materials: list[dict], mode: str, population: str | None,
               rounds_max: int, requester: str) -> dict:
        if not enabled():
            raise ConsultationError("the swarm tool is off (PARLEY_SWARM_TOOL is not 1)")
        if self.lab.registry is None:
            raise ConsultationError("no model registry loaded")
        if self.waiting() >= self.cfg["max_concurrent"] + self.cfg["max_waiting"]:
            raise ConsultationError("busy: too many consultations running or waiting")
        materials = check_request(question=question, materials=materials, mode=mode, rounds_max=rounds_max)
        population = population or self.cfg["population"]
        allowed = self.cfg["populations"] or ([self.cfg["population"]] if self.cfg["population"] else [])
        if not population:
            raise ConsultationError("no population: set PARLEY_SWARM_POPULATION or name one")
        if allowed and population not in allowed:
            raise ConsultationError(f"population {population!r} is not offered to callers")
        if population not in self.lab.registry.populations:
            raise ConsultationError(f"population {population!r} is not in the registry")

        bank = write_bank(self.cfg["dir"], question, materials)
        cid = "consult-" + uuid.uuid4().hex[:16]
        budgets = Budgets(max_usd_per_run=self.cfg["max_usd"])
        config = ExperimentConfig(
            experiment_id=cid, title=f"Consultation from {requester}"[:120], kind="consultation",
            source_sha256="UNSET:consultation", task_bank=str(bank.root), task_bank_sha256=bank.sha256,
            arms=[Arm(mode)], populations=[population], replicates=1, rounds_max=rounds_max, budgets=budgets,
        )
        orch = self.lab.orchestrator(worker_id=f"consult:{cid}")
        orch.plan(config, bank)
        exp = self.lab.db.get_experiment(cid)
        self.lab.db.log_action("consultation", cid, requester,
                               {"mode": mode, "population": population, "rounds_max": rounds_max,
                                "question_chars": len(question), "materials": len(materials)})
        # Runs on the background loop, so a consultation never stalls the console's requests.
        self._tasks[cid] = background.submit(self._run(cid, exp["experiment_id"], bank, orch))
        return self.describe(cid)

    async def _run(self, cid: str, experiment_id: str, bank: TaskBank, orch) -> None:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.cfg["max_concurrent"])
        async with self._sem:
            run = self.lab.db.claim_next_run(orch.worker_id, experiment_id)
            if run is not None:
                await orch.execute(run["run_id"], bank)

    async def wait(self, cid: str, wait_s: float) -> dict:
        task = self._tasks.get(cid)
        if task is not None and wait_s > 0:
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(task)), timeout=wait_s)
            except asyncio.TimeoutError:
                pass
            except Exception:  # noqa: BLE001 - a failed run is reported by describe(), from its record
                pass
        return self.describe(cid)

    def describe(self, cid: str) -> dict:
        db = self.lab.db
        exp = db.get_experiment(cid)
        if exp is None or exp["config"].get("kind") != "consultation":
            raise KeyError(cid)
        runs = db.list_runs(exp["experiment_id"])
        out = {"consultation_id": cid, "created_at": exp["created_at"],
               "mode": exp["config"]["arms"][0], "population": exp["config"]["populations"][0]}
        if not runs:
            return {**out, "status": "queued"}
        run = runs[0]
        out.update(status=run["status"], stop_reason=run.get("stop_reason"), run_id=run["run_id"],
                   models=[{"agent_id": a["agent_id"], "provider": a["provider"], "model_id": a["model_id"]}
                           for a in run["config"]["agents"]])
        events = db.list_events(run_id=run["run_id"])
        cost = sum((e.get("metadata") or {}).get("cost_usd") or 0 for e in events if e["event_type"] == "model_reply")
        tokens = sum((e.get("metadata") or {}).get("tokens") or 0 for e in events if e["event_type"] == "model_reply")
        out["usage"] = {"model_calls": sum(1 for e in events if e["event_type"] == "model_reply"),
                        "tokens": tokens, "cost_usd": round(cost, 6)}
        notices = [e for e in events if e["event_type"] in ("observer_notice", "observer_hold")]
        if notices:
            out["guardrail_notices"] = len(notices)
        final = next((e for e in reversed(events) if e["event_type"] == "final_answer"), None)
        if final is not None and run["status"] == "completed":
            from .events import EventLog

            payload = EventLog(db, self.lab.objects, exp["slug"]).read_payload(final)["final"]
            out["answer"] = {k: payload.get(k) for k in
                             ("answer", "claims", "uncertainties", "disagreements", "abstain")}
        return out
