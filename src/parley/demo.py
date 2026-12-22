"""Offline demonstration: mock agents, the synthetic fixture and a populated console.

Everything lands under ./var/demo. Mock agents are labelled as mock in every
answer, so nothing produced here can be mistaken for a real model's output.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from .config import ExperimentConfig, load_registry
from .orchestrator import Orchestrator
from .sources import import_source
from .storage import FileObjectStore, LabDB
from .tasks import TaskBank, freeze_task_bank

REPO = Path(__file__).resolve().parents[2]


def setup_demo(root: str | Path = "var/demo", *, execute: bool = True) -> dict:
    os.environ.setdefault("PARLEY_ALLOW_DEV_SALT", "1")  # mock data only; real runs set PARLEY_BLIND_SALT
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    db = LabDB(f"sqlite:///{root / 'parley.db'}")
    db.migrate()
    objects = FileObjectStore(root / "objects")
    registry = load_registry(REPO / "config" / "models.demo.yaml")

    bank_dir = root / "tasks-example-v1"
    if not bank_dir.exists():
        shutil.copytree(REPO / "tasks" / "example-v1", bank_dir, ignore=shutil.ignore_patterns("freeze.json"))
    freeze_task_bank(bank_dir, frozen_by="demo")
    bank = TaskBank(bank_dir)
    src = import_source(db, objects, bank_dir / "materials" / "fixture-transcript.md", kind="transcript",
                        source_uri="fixture://synthetic/fixture-transcript.md")

    base = dict(source_sha256=src["source_sha256"], task_bank=str(bank_dir), task_bank_sha256=bank.sha256,
                populations=["frontier", "local"], replicates=1, rounds_max=3,
                solo_agent={"frontier": "mock-f1", "local": "mock-l1"})
    full = ExperimentConfig.model_validate({
        **base, "experiment_id": "demo-pilot", "title": "Demo pilot (mock agents)",
        "arms": ["solo", "solo_memory", "ensemble", "debate", "debate_memory", "ensemble_memory"],
    })
    live = ExperimentConfig.model_validate({
        **base, "experiment_id": "demo-facilitated", "title": "Facilitated session (step-through, mock agents)",
        "arms": ["debate_memory"], "populations": ["frontier"],
        "facilitation": {"pause_after_each_round": True, "allow_facilitator_messages": True},
        "memory": {"require_human_approval": True},
    })
    orch = Orchestrator(db, objects, registry, worker_id="demo")
    out = {}
    for cfg, tasks in ((full, None), (live, ["err-01", "ctx-03", "xfer-01"])):
        res = orch.plan(cfg, bank, task_ids=tasks)
        out[cfg.experiment_id] = {"runs_created": res["runs_created"]}
    if execute:
        n = asyncio.run(orch.work(bank, experiment_id=db.get_experiment("demo-pilot")["experiment_id"]))
        out["demo-pilot"]["runs_executed"] = n
    db.close()
    out["serve"] = (f"PARLEY_DATABASE_URL=sqlite:///{root}/parley.db PARLEY_OBJECT_ROOT={root}/objects "
                    f"PARLEY_MODELS=config/models.demo.yaml PARLEY_DEV_NO_AUTH=1 parley serve")
    return out
