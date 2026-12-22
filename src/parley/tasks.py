"""Task bank loading and freezing.

A task bank directory holds:
  tasks.jsonl          agent-visible tasks (namespace canonical_source / task material)
  answer_key.jsonl     hidden gold answers and scoring rules (namespace evaluation_private)
  rubric.md            the human-readable scoring rubric
  materials/           agent-visible evidence files referenced by tasks
  freeze.json          written by `freeze_task_bank`; hashes of all of the above

Runs refuse a bank whose files no longer match its freeze manifest.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .util import iso_now, sha256_bytes, sha256_json

FREEZE_FILE = "freeze.json"
VISIBLE_FIELDS = {"task_id", "category", "prompt", "timepoint", "materials", "prior_answer", "tags"}
CATEGORIES = {"technical", "calibration", "error_correction", "context_fidelity", "transfer", "inquiry"}
# A material may be withheld from the blind first answers and shown from the critique round on
# ("reveal": "after_initial"), so an agent forms its own view before reading another model's.
REVEAL = {"after_initial"}


class TaskBankError(RuntimeError):
    pass


def _under_materials(rel: str) -> bool:
    parts = Path(rel).parts
    return len(parts) >= 2 and parts[0] == "materials" and ".." not in parts


def _read_jsonl(path: Path) -> list[dict]:
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise TaskBankError(f"{path}:{n}: {exc}") from exc
    return out


def _bank_files(root: Path) -> list[Path]:
    files = [root / "tasks.jsonl", root / "answer_key.jsonl", root / "rubric.md"]
    mat = root / "materials"
    if mat.is_dir():
        files += sorted(p for p in mat.rglob("*") if p.is_file())
    return files


def compute_manifest(root: Path) -> dict:
    files = {}
    for path in _bank_files(root):
        if not path.exists():
            raise TaskBankError(f"missing task bank file {path}")
        files[path.relative_to(root).as_posix()] = sha256_bytes(path.read_bytes())
    return {"files": files, "bank_sha256": sha256_json(files)}


def freeze_task_bank(root: str | Path, *, frozen_by: str) -> dict:
    root = Path(root)
    bank = TaskBank(root, require_frozen=False)
    bank.validate()
    manifest = compute_manifest(root)
    freeze_path = root / FREEZE_FILE
    if freeze_path.exists():
        prior = json.loads(freeze_path.read_text(encoding="utf-8"))
        if prior["bank_sha256"] == manifest["bank_sha256"]:
            return prior
        raise TaskBankError(
            f"{freeze_path} exists with a different hash. A frozen bank is not edited: copy it to a new "
            "version directory (e.g. my-bank-v2) and freeze that."
        )
    record = {**manifest, "frozen_at": iso_now(), "frozen_by": frozen_by, "task_count": len(bank.tasks)}
    freeze_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return record


@dataclass
class Task:
    visible: dict  # everything an agent may see
    key: dict  # private gold answer and scoring rule

    @property
    def task_id(self) -> str:
        return self.visible["task_id"]

    @property
    def timepoint(self) -> int:
        return int(self.visible.get("timepoint", 1))


class TaskBank:
    def __init__(self, root: str | Path, *, require_frozen: bool = True):
        self.root = Path(root)
        visible = _read_jsonl(self.root / "tasks.jsonl")
        keys = {k["task_id"]: k for k in _read_jsonl(self.root / "answer_key.jsonl")}
        self.tasks: dict[str, Task] = {}
        for t in visible:
            leaked = set(t) - VISIBLE_FIELDS
            if leaked:
                raise TaskBankError(f"task {t.get('task_id')}: non-visible fields in tasks.jsonl: {sorted(leaked)}")
            if t["task_id"] not in keys:
                raise TaskBankError(f"task {t['task_id']} has no answer key entry")
            self.tasks[t["task_id"]] = Task(visible=t, key=keys[t["task_id"]])
        self.manifest: dict | None = None
        if require_frozen:
            freeze_path = self.root / FREEZE_FILE
            if not freeze_path.exists():
                raise TaskBankError(f"task bank {self.root} is not frozen; run `parley freeze-tasks` first")
            self.manifest = json.loads(freeze_path.read_text(encoding="utf-8"))
            current = compute_manifest(self.root)
            if current["bank_sha256"] != self.manifest["bank_sha256"]:
                changed = [f for f, h in current["files"].items() if self.manifest["files"].get(f) != h]
                raise TaskBankError(f"task bank changed since it was frozen: {changed}")

    @property
    def sha256(self) -> str | None:
        return self.manifest["bank_sha256"] if self.manifest else None

    def validate(self) -> None:
        for task in self.tasks.values():
            if task.visible["category"] not in CATEGORIES:
                raise TaskBankError(f"task {task.task_id}: unknown category {task.visible['category']!r}")
            if "method" not in task.key:
                raise TaskBankError(f"task {task.task_id}: answer key has no scoring method")
            for m in task.visible.get("materials", []):
                if m.get("reveal") is not None and m["reveal"] not in REVEAL:
                    raise TaskBankError(f"task {task.task_id}: material reveal must be one of {sorted(REVEAL)}")
                if "path" in m and not _under_materials(m["path"]):
                    raise TaskBankError(f"task {task.task_id}: material {m['path']} must be under materials/, "
                                        "where the freeze covers it")
                if "path" in m and not (self.root / m["path"]).is_file():
                    raise TaskBankError(f"task {task.task_id}: material {m['path']} not found")

    def material_text(self, material: dict) -> str:
        if "path" in material:
            path = (self.root / material["path"]).resolve()
            if (self.root / "materials").resolve() not in path.parents:
                # Only materials/ is frozen, and nothing else (the answer key above all) may be shown.
                raise TaskBankError(f"material path is not under materials/: {material['path']}")
            return path.read_text(encoding="utf-8")
        if "text" in material:
            return material["text"]
        raise TaskBankError(f"material {material.get('label')} has no path or text")

    def ordered(self) -> list[Task]:
        return sorted(self.tasks.values(), key=lambda t: (t.timepoint, t.task_id))
