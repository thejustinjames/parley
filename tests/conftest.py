from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from parley.adapters.mock import MockAdapter
from parley.config import ExperimentConfig, load_registry
from parley.orchestrator import Orchestrator
from parley.sources import import_source
from parley.storage import FileObjectStore, LabDB
from parley.tasks import TaskBank, freeze_task_bank

REPO = Path(__file__).resolve().parents[1]
# Tests run with the public development salt; a deployment must set PARLEY_BLIND_SALT.
os.environ.setdefault("PARLEY_ALLOW_DEV_SALT", "1")


@pytest.fixture
def lab(tmp_path):
    """A fresh lab: SQLite (or Postgres when PARLEY_TEST_PG_DSN is set), file objects, a frozen bank."""
    dsn = os.environ.get("PARLEY_TEST_PG_DSN")
    db = LabDB(dsn if dsn else f"sqlite:///{tmp_path / 'lab.db'}")
    db.migrate()
    objects = FileObjectStore(tmp_path / "objects")
    bank_dir = tmp_path / "bank"
    shutil.copytree(REPO / "tasks" / "example-v1", bank_dir, ignore=shutil.ignore_patterns("freeze.json"))
    freeze_task_bank(bank_dir, frozen_by="tests")
    bank = TaskBank(bank_dir)
    src = import_source(db, objects, bank_dir / "materials" / "fixture-transcript.md", kind="transcript")
    registry = load_registry(REPO / "config" / "models.demo.yaml")

    class Lab:
        pass

    lab = Lab()
    lab.db, lab.objects, lab.bank, lab.bank_dir, lab.registry, lab.source = db, objects, bank, bank_dir, registry, src
    lab.tmp = tmp_path

    def config(**over) -> ExperimentConfig:
        base = {
            "experiment_id": over.pop("experiment_id", "test-exp"),
            "source_sha256": src["source_sha256"],
            "task_bank": str(bank_dir),
            "task_bank_sha256": bank.sha256,
            "arms": ["debate"],
            "populations": ["frontier"],
            "replicates": 1,
            "rounds_max": 2,
            "budgets": {"transport_backoff_s": 0.0},
        }
        base.update(over)
        return ExperimentConfig.model_validate(base)

    def orchestrator(responder=None, **kw) -> Orchestrator:
        if responder is not None:
            MockAdapter.responders["test"] = responder
            for specs in registry.populations.values():
                for s in specs:
                    s.mock_script = "test"
        else:
            for specs in registry.populations.values():
                for s in specs:
                    s.mock_script = None
        return Orchestrator(db, objects, registry, **kw)

    lab.config, lab.orchestrator = config, orchestrator
    yield lab
    MockAdapter.responders.pop("test", None)
    if dsn:
        _drop_pg(db)
    db.close()


def _drop_pg(db: LabDB) -> None:
    db.execute("DROP SCHEMA public CASCADE")
    db.execute("CREATE SCHEMA public")


def agent_json(answer: str, *, confidence: float = 0.8, abstain: bool = False, disagreements=None) -> str:
    return json.dumps({
        "answer": answer,
        "claims": [{"claim": answer, "evidence_refs": [], "confidence": confidence}],
        "uncertainties": [],
        "disagreements": disagreements or [],
        "corrections_of_prior_claims": [],
        "abstain": abstain,
    })
