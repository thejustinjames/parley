"""Settings editable from the console: experiment configs and the model registry.

Rules, because configuration is evidence too:
- Files are only ever created, never overwritten. A changed experiment is a new
  experiment id; a changed registry is a new versioned file that becomes active.
- Everything is validated with the same models the orchestrator uses before it is saved.
- Paths are confined to the config directory.
- Secrets never pass through here: configs name environment variables, and the
  environment view reports only whether each variable is set.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import yaml
from pydantic import ValidationError

from .config import ExperimentConfig, ModelRegistry
from .preflight import KEY_ENVS
from .secrets import status as secret_status
from .util import iso_now

CONFIG_DIR = Path(os.environ.get("PARLEY_CONFIG_DIR", "config"))
TASKS_DIR = Path(os.environ.get("PARLEY_TASKS_DIR", "tasks"))
STATE_FILE = Path(os.environ.get("PARLEY_SETTINGS_STATE", "var/settings.json"))


class SettingsError(ValueError):
    pass


def _inside_config(path: str | Path) -> Path:
    p = Path(path)
    if not p.is_absolute():
        p = (Path.cwd() / p)
    p = p.resolve()
    root = CONFIG_DIR.resolve()
    if p != root and root not in p.parents:
        raise SettingsError(f"{path} is outside the config directory")
    return p


def state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(data: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def active_registry_path() -> str:
    return state().get("active_registry") or os.environ.get("PARLEY_MODELS", "config/models.yaml")


def _errors(exc: Exception) -> list[str]:
    if isinstance(exc, ValidationError):
        return [f"{'.'.join(str(x) for x in e['loc']) or '(top)'}: {e['msg']}" for e in exc.errors(include_url=False)]
    return [str(exc)]


def validate(kind: str, text: str, registry: ModelRegistry | None = None) -> dict:
    try:
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise SettingsError("expected a YAML mapping at the top level")
        if kind == "registry":
            obj = ModelRegistry.model_validate(data)
            warnings = []
            for pop, agents in obj.populations.items():
                fams = [a.family for a in agents]
                if len(set(fams)) < len(fams):
                    warnings.append(f"{pop}: agents share a weight family")
                for a in agents:
                    if "REPLACE" in a.model_id or "REPLACE" in a.family:
                        warnings.append(f"{pop}/{a.agent_id}: placeholder still in place")
            return {"ok": True, "errors": [], "warnings": warnings, "parsed": obj.model_dump(mode="json")}
        if kind == "experiment":
            obj = ExperimentConfig.model_validate(data)
            warnings = []
            if registry is not None:
                for p in obj.populations:
                    if p not in registry.populations:
                        warnings.append(f"population {p!r} is not in the active model registry")
                    elif not registry.populations[p]:
                        warnings.append(f"population {p!r} has no agents in the active registry")
                for p, aid in obj.solo_agent.items():
                    try:
                        registry.find(aid)
                    except KeyError:
                        warnings.append(f"solo_agent {aid!r} is not in the active registry")
            if obj.source_sha256.startswith("REPLACE"):
                warnings.append("source_sha256 is still a placeholder")
            bank = Path(obj.task_bank) / "freeze.json"
            if not bank.exists():
                warnings.append(f"task bank {obj.task_bank} is not frozen")
            elif obj.task_bank_sha256 and json.loads(bank.read_text())["bank_sha256"] != obj.task_bank_sha256:
                warnings.append("task_bank_sha256 does not match the bank's freeze.json")
            return {"ok": True, "errors": [], "warnings": warnings, "parsed": obj.model_dump(mode="json")}
        raise SettingsError(f"unknown kind {kind!r}")
    except (yaml.YAMLError, ValidationError, SettingsError, ValueError) as exc:
        return {"ok": False, "errors": _errors(exc), "warnings": [], "parsed": None}


def list_configs(db=None) -> dict:
    experiments, registries = [], []
    for p in sorted(CONFIG_DIR.rglob("*.y*ml")):
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            data = {}
        rel = p.as_posix()
        if isinstance(data, dict) and "experiment_id" in data:
            v = validate("experiment", p.read_text(encoding="utf-8"))
            planned = bool(db and db.get_experiment(str(data["experiment_id"])))
            experiments.append({"path": rel, "experiment_id": data["experiment_id"], "valid": v["ok"],
                                "errors": v["errors"], "planned": planned, "title": data.get("title")})
        elif isinstance(data, dict) and "populations" in data:
            v = validate("registry", p.read_text(encoding="utf-8"))
            registries.append({"path": rel, "valid": v["ok"], "errors": v["errors"],
                               "active": Path(rel).resolve() == Path(active_registry_path()).resolve(),
                               "populations": sorted((data.get("populations") or {}).keys())})
    return {"experiments": experiments, "registries": registries, "active_registry": active_registry_path()}


def read_config(path: str) -> str:
    return _inside_config(path).read_text(encoding="utf-8")


def _write_new(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as fh:  # "x": refuse to overwrite
            fh.write(text if text.endswith("\n") else text + "\n")
    except FileExistsError as exc:
        raise SettingsError(f"{path} already exists; configs are never overwritten") from exc


def save_experiment(text: str, registry: ModelRegistry | None, db=None) -> dict:
    v = validate("experiment", text, registry)
    if not v["ok"]:
        raise SettingsError("; ".join(v["errors"]))
    eid = v["parsed"]["experiment_id"]
    if db is not None and db.get_experiment(eid):
        raise SettingsError(f"experiment {eid!r} is already planned; give the changed design a new experiment_id")
    path = _inside_config(CONFIG_DIR / "experiments" / f"{eid}.yaml")
    _write_new(path, text)
    return {"path": path.relative_to(Path.cwd()).as_posix() if Path.cwd() in path.parents else str(path),
            "warnings": v["warnings"]}


def save_registry(text: str) -> dict:
    v = validate("registry", text)
    if not v["ok"]:
        raise SettingsError("; ".join(v["errors"]))
    stamp = iso_now().replace(":", "").replace("-", "")[:15]
    path = _inside_config(CONFIG_DIR / "registry" / f"models-{stamp}.yaml")
    _write_new(path, text)
    rel = path.relative_to(Path.cwd()).as_posix() if Path.cwd() in path.parents else str(path)
    activate_registry(rel)
    return {"path": rel, "warnings": v["warnings"]}


def activate_registry(path: str) -> ModelRegistry:
    p = _inside_config(path)
    reg = ModelRegistry.model_validate(yaml.safe_load(p.read_text(encoding="utf-8")))
    data = state()
    data["active_registry"] = path
    data["active_registry_since"] = iso_now()
    _save_state(data)
    return reg


def environment(registry: ModelRegistry | None) -> dict:
    names: dict[str, str] = {}
    if registry:
        for name, ep in registry.endpoints.items():
            if ep.api_key_env:
                names[ep.api_key_env] = f"endpoint {name}"
        for agents in [*registry.populations.values(), registry.judges]:
            for a in agents:
                env = a.api_key_env or KEY_ENVS.get(a.provider)
                if env and env not in names:
                    names[env] = f"agent {a.agent_id}"
    url = os.environ.get("PARLEY_DATABASE_URL", "sqlite:///./var/parley.db")
    return {
        "keys": [{**k, "used_by": names.get(k["name"])} for k in secret_status(list(names))],
        "database": "postgres" if url.startswith("postgres") else "sqlite",
        "object_store": os.environ.get("PARLEY_OBJECT_STORE", "file"),
        "auth": "dev (no token)" if os.environ.get("PARLEY_DEV_NO_AUTH") == "1" and not os.environ.get("PARLEY_API_TOKEN")
        else "bearer token",
        "admin_token_set": bool(os.environ.get("PARLEY_ADMIN_TOKEN")),
        "blind_salt_is_default": not os.environ.get("PARLEY_BLIND_SALT"),
        "admin_database": bool(os.environ.get("PARLEY_ADMIN_DATABASE_URL")),
    }


def helpers(db) -> dict:
    """What a new experiment can point at: imported sources and frozen task banks."""
    banks = []
    for f in sorted(TASKS_DIR.glob("*/freeze.json")) + sorted(Path("var").glob("**/freeze.json")):
        try:
            d = json.loads(f.read_text())
            banks.append({"path": f.parent.as_posix(), "bank_sha256": d["bank_sha256"], "tasks": d.get("task_count"),
                          "frozen_by": d.get("frozen_by"), "frozen_at": d.get("frozen_at")})
        except (OSError, ValueError, KeyError):
            continue
    unfrozen = [p.parent.as_posix() for p in sorted(TASKS_DIR.glob("*/tasks.jsonl")) if not (p.parent / "freeze.json").exists()]
    sources = [{"sha256": s["source_sha256"], "kind": s["kind"], "file": s["manifest"].get("file_name"),
                "uri": s["source_uri"]} for s in db.list_sources()]
    return {"banks": banks, "unfrozen_banks": unfrozen, "sources": sources,
            "arms": ["solo", "solo_memory", "ensemble", "debate", "debate_memory", "ensemble_memory", "swarm"]}
