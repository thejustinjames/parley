"""Process-level wiring: storage, registry, task banks and the in-process worker."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from .config import ExperimentConfig, ModelRegistry, load_registry
from .orchestrator import Orchestrator
from .storage import LabDB, ObjectStore, db_from_env, object_store_from_env
from .tasks import TaskBank

log = logging.getLogger("parley")


@dataclass
class WorkerState:
    running: bool = False
    experiment: str | None = None
    runs_done: int = 0
    last_error: str | None = None
    preflight: dict | None = None
    task: "concurrent.futures.Future | None" = field(default=None, repr=False)

    def public(self) -> dict:
        return {"running": self.running, "experiment": self.experiment, "runs_done": self.runs_done,
                "last_error": self.last_error}


class Lab:
    def __init__(self, db: LabDB, objects: ObjectStore, registry: ModelRegistry | None, *, adapter_factory=None):
        self.db = db
        self.objects = objects
        self.registry = registry
        self.adapter_factory = adapter_factory
        self._banks: dict[str, TaskBank] = {}
        self.worker = WorkerState()

    @classmethod
    def from_env(cls) -> "Lab":
        from .secrets import load_into_env

        load_into_env()  # keys entered in the console (var/secrets.env); the environment wins
        db = db_from_env()
        db.migrate()
        from .settings import active_registry_path

        registry_path = active_registry_path()  # the console's last activated registry, else PARLEY_MODELS
        registry = load_registry(registry_path) if Path(registry_path).exists() else None
        return cls(db, object_store_from_env(), registry)

    def bank(self, path: str) -> TaskBank:
        if path not in self._banks:
            self._banks[path] = TaskBank(path)
        return self._banks[path]

    def experiment_config(self, ref: str) -> ExperimentConfig:
        exp = self.db.get_experiment(ref)
        if exp is None:
            raise KeyError(ref)
        return ExperimentConfig.model_validate(exp["config"])

    def orchestrator(self, worker_id: str = "console-worker") -> Orchestrator:
        if self.registry is None:
            raise RuntimeError("no model registry loaded (set PARLEY_MODELS)")
        kwargs = {"worker_id": worker_id}
        if self.adapter_factory:
            kwargs["adapter_factory"] = self.adapter_factory
        return Orchestrator(self.db, self.objects, self.registry, **kwargs)

    async def run_worker(self, experiment_ref: str, max_runs: int | None = None) -> None:
        cfg = self.experiment_config(experiment_ref)
        exp = self.db.get_experiment(experiment_ref)
        self.worker.running, self.worker.experiment, self.worker.last_error = True, exp["slug"], None
        try:
            orch = self.orchestrator()
            # Refuse to start if a pinned model is not being served: better a clear stop than
            # a queue of failed runs, and never a silently different model.
            from .preflight import preflight

            queued = self.db.list_runs(exp["experiment_id"], "queued")
            agent_ids = {a["agent_id"] for r in queued for a in r["config"]["agents"]}
            if agent_ids:
                rep = await preflight(self.registry, cfg.populations, agent_ids)
                self.worker.preflight = rep
                if not rep["ok"]:
                    bad = [f"{a['agent_id']}: {a['problem']}" for a in rep["agents"] if not a["ok"]]
                    self.worker.last_error = "preflight failed: " + "; ".join(bad)
                    self.db.log_action("worker_refused", exp["slug"], "worker", {"problems": bad})
                    return
            while max_runs is None or self.worker.runs_done < max_runs:
                n = await orch.work(self.bank(cfg.task_bank), experiment_id=exp["experiment_id"], max_runs=1)
                if n == 0:
                    break
                self.worker.runs_done += n
                if orch.halted:
                    self.worker.last_error = orch.halted
                    break
        except Exception as exc:  # noqa: BLE001
            log.exception("worker stopped")
            self.worker.last_error = repr(exc)
        finally:
            self.worker.running = False

    def start_worker(self, experiment_ref: str, max_runs: int | None = None) -> WorkerState:
        if self.worker.running:
            return self.worker
        from . import background

        exp = self.db.get_experiment(experiment_ref)
        if exp is None:
            raise KeyError(experiment_ref)
        # Marked running here, not in the thread, so a second request cannot start a second worker.
        self.worker.running, self.worker.experiment, self.worker.runs_done = True, exp["slug"], 0
        self.worker.task = background.submit(self.run_worker(experiment_ref, max_runs))
        return self.worker
