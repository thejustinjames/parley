"""FastAPI control plane and the operator console.

The console (static files under parley/web) is the human's seat at the table:
observer, judge, enricher and facilitator. Every human action goes through an
endpoint here and is recorded as an event, a score, an annotation or an
operator action, attributed to the operator who took it.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import PROTOCOL_VERSION
from .analysis import report
from .config import ExperimentConfig, load_experiment
from .events import EventLog
from .exports import build_bundle
from .lab import Lab
from .models import Actor
from .orchestrator import approve_memory_candidate
from .sources import source_text, split_turns
from .storage import LabDB, get_verified

logger = logging.getLogger("parley.api")

WEB_DIR = Path(__file__).parent / "web"


class Operator(BaseModel):
    name: str
    admin: bool = False
    judge: bool = False  # a named judge token: the judging page only, name bound to the token


class PlanRequest(BaseModel):
    config_path: str | None = None
    config: dict | None = None
    task_ids: list[str] | None = None


class ConsultationMaterial(BaseModel):
    label: str = Field(default="", max_length=120)
    text: str = Field(min_length=1, max_length=200_000)


class ConsultationIn(BaseModel):
    question: str = Field(min_length=1, max_length=20_000)
    materials: list[ConsultationMaterial] = Field(default_factory=list, max_length=10)
    mode: Literal["solo", "ensemble", "debate", "swarm"] = "debate"
    population: str | None = None
    rounds_max: int = Field(default=2, ge=1, le=5)
    wait_s: float = Field(default=0.0, ge=0.0, le=120.0)
    requester: str | None = Field(default=None, max_length=64)


class FacilitatorMessage(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class MemoryApproval(BaseModel):
    verification_state: Literal["unverified", "verified", "refuted", "pending_human"] | None = None


class Judgment(BaseModel):
    value: float = Field(ge=0.0, le=1.0)
    metric: str = "accuracy"
    rubric_version: str = "rubric-v1"
    notes: str = ""
    flags: list[str] = Field(default_factory=list)  # e.g. invented_quote, attribution_error
    rescore: bool = False  # a second judgment by the same judge supersedes the first, and says so


class AnnotationIn(BaseModel):
    target_kind: Literal["source_turn", "event", "memory_item", "run", "task"]
    target_ref: str
    kind: Literal["correction", "note", "context", "flag", "question"]
    body: str = Field(min_length=1, max_length=20000)
    agent_visible: bool = False
    supersedes: str | None = None
    experiment: str | None = None


class MemoryReset(BaseModel):
    scope: str
    reason: str = Field(min_length=3)


class PrivacyDelete(BaseModel):
    run_id: str
    reason: str = Field(min_length=10)


class ConfigText(BaseModel):
    kind: Literal["experiment", "registry"]
    text: str = Field(max_length=200_000)


class RegistryActivate(BaseModel):
    path: str


class HarnessCapture(BaseModel):
    provider: Literal["claude-cli", "codex-cli"]
    model_id: str = Field(min_length=1, max_length=120)


class SecretIn(BaseModel):
    name: str = Field(max_length=64)
    value: str = Field(min_length=1, max_length=4096)


_VOTE_COUNT = re.compile(r"^minority answer \(\d+/\d+\): ")


def judge_view(output: dict) -> dict:
    """A submission as a judge sees it: vote counts and pooled duplicate claims would tell a judge how
    many agents answered, and so the arm. The stored submission is not changed."""
    out = dict(output)
    out["disagreements"] = [_VOTE_COUNT.sub("dissent: ", d) if isinstance(d, str) else d
                            for d in output.get("disagreements") or []]
    seen, claims = set(), []
    for c in output.get("claims") or []:
        k = (c.get("claim") or "").strip().lower() if isinstance(c, dict) else str(c)
        if k not in seen:
            seen.add(k)
            claims.append(c)
    out["claims"] = claims
    return out


def _token_ok(given: str | None, expected: str | None) -> bool:
    return bool(given and expected and hmac.compare_digest(given.encode(), expected.encode()))


_JUDGE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


def judge_tokens() -> dict[str, str]:
    """`PARLEY_JUDGE_TOKENS`: `name:token,name:token`. A judge's name comes from their token, so a
    judgment cannot be recorded under another judge's name, and a judge token reaches the judging
    page and nothing else (no runs, chat log or results, which would unblind it). Entries with a bad
    name or a token under 24 characters are ignored and logged."""
    out: dict[str, str] = {}
    for entry in filter(None, (e.strip() for e in os.environ.get("PARLEY_JUDGE_TOKENS", "").split(","))):
        name, _, token = entry.partition(":")
        if not _JUDGE_NAME.match(name) or len(token) < 24:
            logger.warning("PARLEY_JUDGE_TOKENS: ignoring an entry (bad name, or token under 24 characters)")
            continue
        out[name] = token
    return out


def _judge_for(given: str | None) -> str | None:
    for name, token in judge_tokens().items():
        if _token_ok(given, token):
            return name
    return None


def create_app(lab: Lab | None = None) -> FastAPI:
    app = FastAPI(title="Parley lab", version=PROTOCOL_VERSION, docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.lab = lab

    def get_lab() -> Lab:
        if app.state.lab is None:
            app.state.lab = Lab.from_env()
        return app.state.lab

    def operator(authorization: str | None = Header(default=None),
                 x_operator: str | None = Header(default=None)) -> Operator:
        token = os.environ.get("PARLEY_API_TOKEN")
        admin_token = os.environ.get("PARLEY_ADMIN_TOKEN")
        given = authorization.removeprefix("Bearer ").strip() if authorization else None
        name = (x_operator or "operator").strip()[:64] or "operator"
        if os.environ.get("PARLEY_DEV_NO_AUTH") == "1" and not token:
            return Operator(name=name, admin=True)
        if _token_ok(given, admin_token):
            return Operator(name=name, admin=True)
        if _token_ok(given, token):
            return Operator(name=name)
        if _judge_for(given):
            raise HTTPException(403, "a judge token reaches the judging page only")
        raise HTTPException(401, "missing or invalid bearer token")

    def judge_or_operator(authorization: str | None = Header(default=None),
                          x_operator: str | None = Header(default=None)) -> Operator:
        given = authorization.removeprefix("Bearer ").strip() if authorization else None
        name = _judge_for(given)
        if name:
            return Operator(name=name, judge=True)
        return operator(authorization, x_operator)

    @app.get("/api/whoami")
    def whoami(op: Operator = Depends(judge_or_operator)) -> dict:
        role = "admin" if op.admin else "judge" if op.judge else "operator"
        return {**op.model_dump(), "role": role, "judge_tokens_in_use": bool(judge_tokens())}

    def admin(op: Operator = Depends(operator)) -> Operator:
        if not op.admin:
            raise HTTPException(403, "admin token required")
        return op

    def exp_or_404(lab: Lab, ref: str) -> dict:
        exp = lab.db.get_experiment(ref)
        if not exp:
            raise HTTPException(404, f"experiment {ref} not found")
        return exp

    def run_or_404(lab: Lab, run_id: str) -> dict:
        run = lab.db.get_run(run_id)
        if not run:
            raise HTTPException(404, f"run {run_id} not found")
        return run

    def event_log(lab: Lab, run: dict) -> EventLog:
        exp = lab.db.get_experiment(run["experiment_id"])
        return EventLog(lab.db, lab.objects, exp["slug"])

    # ------------------------------------------------------------------ meta

    @app.get("/api/health")
    def health() -> dict:
        from .build import build_info, build_label

        return {"ok": True, "protocol_version": PROTOCOL_VERSION, "build": build_info(), "build_label": build_label()}

    @app.get("/api/overview")
    def overview(lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        exps = []
        for e in lab.db.list_experiments():
            runs = lab.db.list_runs(e["experiment_id"])
            counts: dict[str, int] = {}
            for r in runs:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            exps.append({**_exp_public(e), "run_counts": counts, "runs": len(runs)})
        pending_human = len(lab.db.list_submissions(needs_human=True))
        recent = lab.db.query("SELECT e.event_id, e.run_id, e.seq, e.event_type, e.phase, e.round, e.actor, "
                              "e.created_at, e.metadata, e.visibility FROM events e ORDER BY e.created_at DESC LIMIT 40")
        return {"experiments": exps, "worker": lab.worker.public(), "pending_human_judgments": pending_human,
                "recent_events": recent, "models_loaded": lab.registry is not None}

    @app.get("/api/preflight")
    async def preflight_check(population: list[str] | None = Query(default=None), lab: Lab = Depends(get_lab),
                              op: Operator = Depends(operator)) -> dict:
        from .preflight import preflight

        if lab.registry is None:
            raise HTTPException(409, "no model registry loaded (set PARLEY_MODELS)")
        return await preflight(lab.registry, population)

    @app.get("/api/status")
    async def status(refresh: bool = False, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        """Which agents are ready now, for the status pill. Never generates: no test call and no
        job; answers are cached for 25 seconds unless refresh is set."""
        from .preflight import status_snapshot

        if lab.registry is None:
            return {"ok": False, "endpoints": [], "agents": [], "warnings": [], "checked_at": None,
                    "summary": {"ready": 0, "total": 0, "state": "no_registry"}}
        from .observers import loaded_observers

        snap = await status_snapshot(lab.registry, force=refresh)
        return {**snap, "observers": [{"name": o.name, **o.status()} for o in loaded_observers()]}

    @app.get("/api/logins")
    async def logins(lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        """How each MCP queue gateway's workers are logged in, where the gateway reports it. Read-only: renewing
        a login needs the gateway host's own administrator, so the answer says how."""
        from .preflight import gateway_logins

        if lab.registry is None:
            raise HTTPException(409, "no model registry loaded (set PARLEY_MODELS)")
        return await gateway_logins(lab.registry)

    @app.get("/api/harnesses")
    async def harnesses(lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        from .harnesses import inspect

        return await inspect(lab.registry, lab.db, lab.objects)

    @app.get("/api/harnesses/context/{sha}")
    def harness_context(sha: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        from .harnesses import read_context

        if not all(c in "0123456789abcdef" for c in sha) or len(sha) != 64:
            raise HTTPException(400, "not a sha256")
        try:
            return read_context(lab.objects, sha)
        except (OSError, FileNotFoundError) as exc:
            raise HTTPException(404, "no harness context with that hash") from exc

    @app.post("/api/harnesses/capture")
    async def harness_capture(body: HarnessCapture, lab: Lab = Depends(get_lab), op: Operator = Depends(admin)) -> dict:
        from .harnesses import capture

        try:
            res = await capture(body.provider, body.model_id, lab.objects)
        except Exception as exc:  # noqa: BLE001 - surface the harness's own error
            raise HTTPException(502, f"capture failed: {exc}") from exc
        harness = "claude-code" if body.provider == "claude-cli" else "codex"
        lab.db.log_action("capture_harness", body.provider, op.name,
                          {"harness": harness, "sha256": res["sha256"], "model": res["actual_model_id"]})
        return res

    @app.get("/api/live")
    def live(experiment: str | None = None, window_s: int = Query(default=60, ge=5, le=3600),
             lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        from .live import snapshot

        eid = exp_or_404(lab, experiment)["experiment_id"] if experiment else None
        return snapshot(lab.db, lab.registry, worker=lab.worker.public(), window_s=window_s, experiment_id=eid)

    @app.post("/api/settings/keys")
    def set_key(body: SecretIn, lab: Lab = Depends(get_lab), op: Operator = Depends(admin)) -> dict:
        from . import secrets

        try:
            res = secrets.set_secret(body.name.strip(), body.value)
        except secrets.SecretError as exc:
            raise HTTPException(422, str(exc)) from exc
        lab.db.log_action("set_api_key", body.name, op.name, {"fingerprint": res["fingerprint"]})
        return res  # name, fingerprint, updated_at: never the value

    @app.delete("/api/settings/keys/{name}")
    def delete_key(name: str, lab: Lab = Depends(get_lab), op: Operator = Depends(admin)) -> dict:
        from . import secrets

        try:
            secrets.delete_secret(name)
        except secrets.SecretError as exc:
            raise HTTPException(409, str(exc)) from exc
        lab.db.log_action("delete_api_key", name, op.name)
        return {"deleted": name}

    # ------------------------------------------------------------------ metrics and settings

    @app.get("/api/metrics")
    def metrics(experiment: str | None = None, bucket_s: int = Query(default=300, ge=10, le=86400),
                lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        from .metrics import collect

        eid = exp_or_404(lab, experiment)["experiment_id"] if experiment else None
        out = collect(lab.db, lab.objects, eid, bucket_s=bucket_s)
        out["worker"] = lab.worker.public()
        out["running"] = [{"run_id": r["run_id"], "task_id": r["task_id"], "arm": r["arm"], "population": r["population"],
                           "started_at": r["started_at"], "heartbeat_at": r["heartbeat_at"]}
                          for r in lab.db.list_runs(eid, "running")]
        return out

    @app.get("/api/settings")
    def settings_overview(lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        from . import settings

        return {"configs": settings.list_configs(lab.db), "environment": settings.environment(lab.registry),
                "helpers": settings.helpers(lab.db), "can_write": op.admin,
                "active_registry": settings.active_registry_path(),
                "registry_loaded": lab.registry is not None}

    @app.get("/api/settings/file")
    def settings_file(path: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        from . import settings

        try:
            return {"path": path, "text": settings.read_config(path)}
        except (settings.SettingsError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/settings/template")
    def settings_template(kind: Literal["experiment", "registry"], lab: Lab = Depends(get_lab),
                          op: Operator = Depends(operator)) -> dict:
        from . import settings

        name = "experiment.example.yaml" if kind == "experiment" else "models.example.yaml"
        return {"text": (settings.CONFIG_DIR / name).read_text(encoding="utf-8")}

    @app.post("/api/settings/validate")
    def settings_validate(body: ConfigText, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        from . import settings

        return settings.validate(body.kind, body.text, lab.registry)

    @app.post("/api/settings/save")
    def settings_save(body: ConfigText, lab: Lab = Depends(get_lab), op: Operator = Depends(admin)) -> dict:
        from . import settings

        try:
            if body.kind == "experiment":
                res = settings.save_experiment(body.text, lab.registry, lab.db)
            else:
                res = settings.save_registry(body.text)
                lab.registry = settings.activate_registry(res["path"])
                lab.orchestrator_cache = None
        except settings.SettingsError as exc:
            raise HTTPException(409, str(exc)) from exc
        lab.db.log_action(f"save_{body.kind}_config", res["path"], op.name, {"warnings": res["warnings"]})
        return res

    @app.post("/api/settings/registry/activate")
    def settings_activate(body: RegistryActivate, lab: Lab = Depends(get_lab), op: Operator = Depends(admin)) -> dict:
        from . import settings

        try:
            lab.registry = settings.activate_registry(body.path)
        except (settings.SettingsError, OSError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc
        lab.db.log_action("activate_registry", body.path, op.name)
        return {"active_registry": body.path}

    # ------------------------------------------------------------------ experiments


    @app.get("/api/experiments")
    def experiments(include_consultations: bool = False, lab: Lab = Depends(get_lab),
                    op: Operator = Depends(judge_or_operator)) -> list[dict]:
        return [_exp_public(e) for e in lab.db.list_experiments()
                if include_consultations or (e["config"] or {}).get("kind", "study") != "consultation"]

    # ------------------------------------------------------------------ swarm tool (consultations)

    def swarm_caller(authorization: str | None = Header(default=None),
                     x_operator: str | None = Header(default=None)) -> Operator:
        """The swarm token reaches these routes and nothing else; an operator token also works."""
        from . import consult

        if not consult.enabled():
            raise HTTPException(404, "the swarm tool is off")
        given = authorization.removeprefix("Bearer ").strip() if authorization else None
        if _token_ok(given, os.environ.get("PARLEY_SWARM_TOKEN")):
            return Operator(name=("swarm:" + (x_operator or "caller").strip())[:64])
        return operator(authorization, x_operator)

    def consultations(lab: Lab):
        from . import consult

        if getattr(app.state, "consultations", None) is None or app.state.consultations.lab is not lab:
            app.state.consultations = consult.Consultations(lab)
        return app.state.consultations

    @app.post("/api/swarm/consultations")
    async def consult_create(body: ConsultationIn, lab: Lab = Depends(get_lab),
                             op: Operator = Depends(swarm_caller)) -> dict:
        from . import consult

        c = consultations(lab)
        try:
            created = c.create(question=body.question, materials=[m.model_dump() for m in body.materials],
                               mode=body.mode, population=body.population, rounds_max=body.rounds_max,
                               requester=body.requester or op.name)
        except consult.ConsultationError as exc:
            raise HTTPException(429 if str(exc).startswith("busy") else 422, str(exc)) from exc
        return await c.wait(created["consultation_id"], min(body.wait_s, 120.0))

    @app.get("/api/swarm/consultations/{cid}")
    async def consult_get(cid: str, wait_s: float = Query(default=0.0, ge=0.0, le=120.0),
                          lab: Lab = Depends(get_lab), op: Operator = Depends(swarm_caller)) -> dict:
        try:
            return await consultations(lab).wait(cid, wait_s)
        except KeyError as exc:
            raise HTTPException(404, f"consultation {cid} not found") from exc

    @app.get("/api/swarm/status")
    def swarm_status(lab: Lab = Depends(get_lab), op: Operator = Depends(swarm_caller)) -> dict:
        from . import consult
        from .observers import loaded_observers

        c = consultations(lab)
        cfg = {k: v for k, v in c.cfg.items() if k != "dir"}
        return {**cfg, "running_or_waiting": c.waiting(), "modes": list(consult.MODES),
                "populations_available": sorted(lab.registry.populations) if lab.registry else [],
                "guardrails": [{"name": o.name, **o.status()} for o in loaded_observers()]}

    @app.post("/api/experiments")
    def plan(body: PlanRequest, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        if body.config_path:
            cfg = load_experiment(body.config_path)
        elif body.config:
            cfg = ExperimentConfig.model_validate(body.config)
        else:
            raise HTTPException(422, "config_path or config required")
        result = lab.orchestrator().plan(cfg, lab.bank(cfg.task_bank), task_ids=body.task_ids)
        lab.db.log_action("plan_experiment", cfg.experiment_id, op.name, {"runs_created": result["runs_created"]})
        return {"experiment": _exp_public(result["experiment"]), "runs_created": result["runs_created"]}

    @app.get("/api/experiments/{ref}")
    def experiment(ref: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        exp = exp_or_404(lab, ref)
        runs = lab.db.list_runs(exp["experiment_id"])
        scores = lab.db.list_scores(experiment_id=exp["experiment_id"])
        latest: dict[tuple, float | None] = {}
        for s in sorted(scores, key=lambda s: s["created_at"]):
            if s["metric"] == "accuracy":
                latest[(s["run_id"], s["submission"])] = s["value"]
        usage: dict[str, dict] = {}
        for e in lab.db.list_events(experiment_id=exp["experiment_id"]):
            u = usage.setdefault(e["run_id"], {"events": 0, "tokens": 0, "cost_usd": 0.0, "facilitated": False})
            u["events"] += 1
            if e["event_type"] == "model_reply":
                u["tokens"] += e["metadata"].get("tokens", 0)
                u["cost_usd"] += e["metadata"].get("cost_usd", 0.0)
            if e["event_type"] == "facilitator_message":
                u["facilitated"] = True
        cfg = ExperimentConfig.model_validate(exp["config"])
        try:
            bank = lab.bank(cfg.task_bank)
            tasks = [{"task_id": t.task_id, "category": t.visible["category"], "timepoint": t.timepoint}
                     for t in bank.ordered()]
        except Exception as exc:  # noqa: BLE001
            tasks = []
            exp["bank_error"] = str(exc)
        return {
            "experiment": _exp_public(exp),
            "config": exp["config"],
            "tasks": tasks,
            "runs": [{
                "run_id": r["run_id"], "arm": r["arm"], "population": r["population"], "task_id": r["task_id"],
                "replicate_no": r["replicate_no"], "timepoint": r["timepoint"], "status": r["status"],
                "stop_reason": r["stop_reason"], "error": r["error"],
                "agents": [a["agent_id"] for a in r["config"]["agents"]],
                "initial_accuracy": latest.get((r["run_id"], "initial")),
                "final_accuracy": latest.get((r["run_id"], "final")),
                **usage.get(r["run_id"], {"events": 0, "tokens": 0, "cost_usd": 0.0, "facilitated": False}),
            } for r in runs],
        }

    @app.get("/api/experiments/{ref}/report")
    def experiment_report(ref: str, metric: str = "accuracy", include_facilitated: bool = False,
                          lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        exp = exp_or_404(lab, ref)
        return report(lab.db, exp["experiment_id"], metric=metric, exclude_facilitated=not include_facilitated)

    @app.get("/api/experiments/{ref}/tasks")
    def experiment_tasks(ref: str, include_private: bool = False, lab: Lab = Depends(get_lab),
                         op: Operator = Depends(judge_or_operator)) -> list[dict]:
        exp = exp_or_404(lab, ref)
        if include_private and not op.admin:
            raise HTTPException(403, "the answer keys need the admin token")
        bank = lab.bank(ExperimentConfig.model_validate(exp["config"]).task_bank)
        out = []
        for t in bank.ordered():
            item = {**t.visible, "materials": [
                {**m, "text": bank.material_text(m)} for m in t.visible.get("materials", [])]}
            if include_private:
                item["private_answer_key"] = t.key
            out.append(item)
        return out

    @app.post("/api/experiments/{ref}/worker")
    async def start_worker(ref: str, max_runs: int | None = None, lab: Lab = Depends(get_lab),
                           op: Operator = Depends(operator)) -> dict:
        exp_or_404(lab, ref)
        lab.db.log_action("start_worker", ref, op.name, {"max_runs": max_runs})
        return lab.start_worker(ref, max_runs).public()

    # ------------------------------------------------------------------ runs

    @app.get("/api/runs")
    def runs(experiment: str | None = None, status: str | None = None, lab: Lab = Depends(get_lab),
             op: Operator = Depends(operator)) -> list[dict]:
        eid = exp_or_404(lab, experiment)["experiment_id"] if experiment else None
        return [{k: v for k, v in r.items() if k != "config"} for r in lab.db.list_runs(eid, status)]

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        run = run_or_404(lab, run_id)
        log = event_log(lab, run)
        events = []
        for row in lab.db.list_events(run_id=run_id):
            if row["visibility"] == "evaluation_private" and not op.admin:
                continue  # the blind mapping and judge verdicts: admin only, as in exports
            try:
                payload = log.read_payload(row)
                integrity = "ok"
            except Exception as exc:  # noqa: BLE001
                payload, integrity = {}, f"integrity failure: {exc}"
            events.append({**row, "payload": payload, "integrity": integrity})
        scores = lab.db.list_scores(run_id=run_id)
        exp = lab.db.get_experiment(run["experiment_id"])
        cfg = ExperimentConfig.model_validate(run["config"]["experiment"])
        task = None
        try:
            bank = lab.bank(cfg.task_bank)
            t = bank.tasks[run["task_id"]]
            task = {**t.visible, "materials": [{**m, "text": bank.material_text(m)}
                                               for m in t.visible.get("materials", [])]}
            if op.admin:
                task["private_answer_key"] = t.key
        except Exception:  # noqa: BLE001
            pass
        annotations = lab.db.list_annotations(target_kind="event")
        ids = {e["event_id"] for e in events}
        return {
            "run": run, "experiment": _exp_public(exp), "task": task, "events": events, "scores": scores,
            "annotations": [a for a in annotations if a["target_ref"] in ids]
            + lab.db.list_annotations(target_kind="run", target_ref=run_id),
            "facilitation": cfg.facilitation.model_dump(),
        }

    def _transition(lab: Lab, run_id: str, to: str, frm: tuple[str, ...], action: str, op: Operator,
                    extra: dict | None = None) -> dict:
        run = run_or_404(lab, run_id)
        if not lab.db.transition_run(run_id, to, from_statuses=frm):
            raise HTTPException(409, f"cannot {action} a run that is {run['status']}")
        lab.db.log_action(action, run_id, op.name, extra or {})
        return lab.db.get_run(run_id)

    @app.post("/api/runs/{run_id}/pause")
    def pause(run_id: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        return _transition(lab, run_id, "paused", ("queued", "running"), "pause_run", op)

    @app.post("/api/runs/{run_id}/resume")
    def resume(run_id: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        return _transition(lab, run_id, "queued", ("paused",), "resume_run", op)

    @app.post("/api/runs/{run_id}/cancel")
    def cancel(run_id: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        return _transition(lab, run_id, "cancelled", ("queued", "running", "paused"), "cancel_run", op)

    @app.post("/api/runs/{run_id}/requeue")
    def requeue(run_id: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        run_or_404(lab, run_id)
        if not lab.db.requeue_run(run_id):
            raise HTTPException(409, "only failed runs can be requeued")
        lab.db.log_action("requeue_run", run_id, op.name)
        return lab.db.get_run(run_id)


    @app.post("/api/runs/{run_id}/facilitate")
    def facilitate(run_id: str, body: FacilitatorMessage, lab: Lab = Depends(get_lab),
                   op: Operator = Depends(operator)) -> dict:
        run = run_or_404(lab, run_id)
        cfg = ExperimentConfig.model_validate(run["config"]["experiment"])
        if not cfg.facilitation.allow_facilitator_messages:
            raise HTTPException(403, "facilitator messages are disabled for this experiment")
        if run["status"] in ("completed", "cancelled", "failed"):
            raise HTTPException(409, "the run has finished; add an annotation instead")
        ev = event_log(lab, run).append(run_id, "facilitator_message", Actor(kind="human", agent_id=op.name),
                                        {"text": body.text, "author": op.name}, phase="facilitation",
                                        metadata={"human_intervention": True})
        lab.db.log_action("facilitator_message", run_id, op.name, {"event_id": ev.event_id})
        return ev.row

    @app.post("/api/runs/{run_id}/continue")
    def continue_round(run_id: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        run = run_or_404(lab, run_id)
        log = event_log(lab, run)
        waiting = [e for e in log.list(run_id, event_type="awaiting_facilitator")]
        if not waiting:
            raise HTTPException(409, "the run is not waiting for the facilitator")
        r = waiting[-1].payload["round"]
        log.append(run_id, "facilitator_continue", Actor(kind="human", agent_id=op.name), {"round": r},
                   step_key=f"facilitator:continue:r{r}", phase="facilitation", round=r)
        lab.db.transition_run(run_id, "queued", from_statuses=("paused",))
        lab.db.log_action("facilitator_continue", run_id, op.name, {"round": r})
        return lab.db.get_run(run_id)


    @app.post("/api/runs/{run_id}/approve-memory")
    def approve_memory(run_id: str, body: MemoryApproval, lab: Lab = Depends(get_lab),
                       op: Operator = Depends(operator)) -> dict:
        run_or_404(lab, run_id)
        try:
            result = approve_memory_candidate(lab.db, lab.objects, run_id, op.name, body.verification_state)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        lab.db.log_action("approve_memory", run_id, op.name, result)
        return result

    @app.post("/api/runs/{run_id}/verify")
    def verify(run_id: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        run = run_or_404(lab, run_id)
        problems = event_log(lab, run).verify_run(run_id)
        return {"run_id": run_id, "intact": not problems, "problems": problems}

    @app.get("/api/events")
    def events(run_id: str | None = None, experiment: str | None = None, since: str | None = None,
               limit: int = Query(default=200, ge=1, le=2000), lab: Lab = Depends(get_lab),
               op: Operator = Depends(operator)) -> list[dict]:
        eid = exp_or_404(lab, experiment)["experiment_id"] if experiment else None
        rows = lab.db.list_events(run_id=run_id, experiment_id=eid)
        if since:
            rows = [r for r in rows if r["created_at"] > since]
        return rows[-limit:]

    @app.get("/api/chat")
    def chat(experiment: str | None = None, after: str | None = None, limit: int = Query(default=300, ge=1, le=1000),
             lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        """The chat log: agent messages and run milestones after a cursor, with who is mid-call.
        Evaluation-private events (answer keys, judging maps) are never included."""
        from .chatlog import chat_log

        eid = exp_or_404(lab, experiment)["experiment_id"] if experiment else None
        return chat_log(lab.db, lab.objects, lab.registry, eid, after, limit)

    # ------------------------------------------------------------------ judging (blind)

    @app.get("/api/judging/queue")
    def judging_queue(experiment: str | None = None, scope: Literal["needs_human", "all"] = "needs_human",
                      lab: Lab = Depends(get_lab), op: Operator = Depends(judge_or_operator)) -> list[dict]:
        eid = exp_or_404(lab, experiment)["experiment_id"] if experiment else None
        subs = lab.db.list_submissions(eid, needs_human=True if scope == "needs_human" else None)
        human_scores: dict[str, list[dict]] = {}
        for s in lab.db.query("SELECT * FROM scores WHERE evaluator_id LIKE 'human:%'"):
            sid = s["evidence"].get("submission_id")
            human_scores.setdefault(sid, []).append(s)
        out = []
        for s in subs:
            data = json.loads(get_verified(lab.objects, s["payload_object_key"], s["payload_sha256"]))
            mine = [h for h in human_scores.get(s["submission_id"], []) if h["evaluator_id"] == f"human:{op.name}"]
            out.append({
                # Deliberately no run id, arm, population or model.
                "submission_id": s["submission_id"], "task_id": s["task_id"], "output": judge_view(data["output"]),
                "needs_human": s["needs_human"], "human_judgments": len(human_scores.get(s["submission_id"], [])),
                "judged_by_me": bool(mine),
            })
        return out


    @app.post("/api/judging/{submission_id}")
    def judge(submission_id: str, body: Judgment, lab: Lab = Depends(get_lab),
              op: Operator = Depends(judge_or_operator)) -> dict:
        if judge_tokens() and not op.judge:
            raise HTTPException(403, "judge tokens are in use (PARLEY_JUDGE_TOKENS): judge with your own, "
                                     "so the judgment is recorded under the name the token belongs to")
        sub = lab.db.get_submission(submission_id)
        if not sub:
            raise HTTPException(404, "submission not found")
        mine = [s for s in lab.db.list_scores(run_id=str(sub["run_id"]))
                if s["evaluator_id"] == f"human:{op.name}" and s["metric"] == body.metric
                and (s["evidence"] or {}).get("submission_id") == submission_id]
        if mine and not body.rescore:
            raise HTTPException(409, f"you have already judged this submission ({body.metric}); "
                                     "send rescore: true to record a new judgment that supersedes it")
        lab.db.insert_score({
            "run_id": sub["run_id"], "submission": sub["kind"], "metric": body.metric, "value": body.value,
            "rubric_version": body.rubric_version, "evaluator_id": f"human:{op.name}",
            "evidence": {"submission_id": submission_id, "notes": body.notes, "flags": body.flags, "blind": True,
                         "rescore": body.rescore, "identity": "token" if op.judge else "header"},
        })
        for flag in body.flags:
            lab.db.insert_score({
                "run_id": sub["run_id"], "submission": sub["kind"], "metric": f"flag:{flag}", "value": 1.0,
                "rubric_version": body.rubric_version, "evaluator_id": f"human:{op.name}",
                "evidence": {"submission_id": submission_id, "blind": True},
            })
        lab.db.log_action("human_judgment", submission_id, op.name, {"metric": body.metric, "value": body.value})
        return {"ok": True}

    @app.get("/api/judging/reconcile")
    def reconcile(lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> list[dict]:
        by_sub: dict[str, list[dict]] = {}
        for s in lab.db.query("SELECT * FROM scores WHERE evaluator_id LIKE 'human:%' AND metric = 'accuracy'"):
            by_sub.setdefault(s["evidence"].get("submission_id"), []).append(s)
        out = []
        for sid, rows in by_sub.items():
            judges = {r["evaluator_id"]: r["value"] for r in rows}
            if len(judges) >= 2:
                out.append({"submission_id": sid, "judgments": judges,
                            "disagree": max(judges.values()) - min(judges.values()) >= 0.5})
        return out

    # ------------------------------------------------------------------ sources and enrichment

    @app.get("/api/sources")
    def sources(lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> list[dict]:
        return lab.db.list_sources()

    @app.get("/api/sources/{sha}")
    def source(sha: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        row = lab.db.get_source(sha)
        if not row:
            raise HTTPException(404, "source not found")
        text = source_text(lab.db, lab.objects, sha)
        turns = split_turns(text)
        anns = [a for a in lab.db.list_annotations(target_kind="source_turn") if a["target_ref"].startswith(sha)]
        return {"source": row, "turns": turns, "annotations": anns, "verbatim": True}


    @app.post("/api/annotations")
    def annotate(body: AnnotationIn, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        eid = exp_or_404(lab, body.experiment)["experiment_id"] if body.experiment else None
        row = lab.db.insert_annotation({
            "experiment_id": eid, "target_kind": body.target_kind, "target_ref": body.target_ref,
            "kind": body.kind, "body": body.body, "author": op.name, "agent_visible": body.agent_visible,
            "supersedes": body.supersedes,
        })
        lab.db.log_action("annotate", f"{body.target_kind}:{body.target_ref}", op.name,
                          {"annotation_id": row["annotation_id"], "agent_visible": body.agent_visible})
        return row

    @app.get("/api/annotations")
    def annotations(target_kind: str | None = None, target_ref: str | None = None, lab: Lab = Depends(get_lab),
                    op: Operator = Depends(operator)) -> list[dict]:
        return lab.db.list_annotations(target_kind=target_kind, target_ref=target_ref)

    # ------------------------------------------------------------------ memory

    @app.get("/api/experiments/{ref}/memory")
    def memory(ref: str, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        exp = exp_or_404(lab, ref)
        rows = lab.db.query("SELECT * FROM memory_items WHERE CAST(experiment_id AS text) = ? "
                            "ORDER BY scope, memory_version", (exp["experiment_id"],))
        resets = lab.db.query("SELECT * FROM memory_resets WHERE CAST(experiment_id AS text) = ? ORDER BY created_at",
                              (exp["experiment_id"],))
        scopes: dict[str, list] = {}
        for r in rows:
            content = json.loads(get_verified(lab.objects, r["content_object_key"], r["content_sha256"]))
            scopes.setdefault(r["scope"], []).append({**r, "content": content})
        pending = []
        for run in lab.db.list_runs(exp["experiment_id"]):
            if run["memory_scope"] is None:
                continue
            ev = lab.db.get_event_by_step(run["run_id"], "memory:write")
            if ev and ev["event_type"] == "memory_candidate" and not lab.db.get_event_by_step(run["run_id"], "memory:approved"):
                log = EventLog(lab.db, lab.objects, exp["slug"])
                pending.append({"run_id": run["run_id"], "task_id": run["task_id"], "scope": run["memory_scope"],
                                "candidate": log.read_payload(ev)})
        return {"scopes": scopes, "resets": resets, "pending_approval": pending}


    @app.post("/api/experiments/{ref}/memory/reset")
    def memory_reset(ref: str, body: MemoryReset, lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> dict:
        exp = exp_or_404(lab, ref)
        row = lab.db.reset_memory(exp["experiment_id"], body.scope, body.reason, op.name)
        lab.db.log_action("reset_memory", f"{ref}:{body.scope}", op.name, {"reason": body.reason})
        return row

    # ------------------------------------------------------------------ audit

    @app.get("/api/exports/{ref}")
    def export(ref: str, include_private: bool = False, lab: Lab = Depends(get_lab),
               op: Operator = Depends(operator)) -> Response:
        exp = exp_or_404(lab, ref)
        if include_private and not op.admin:
            raise HTTPException(403, "admin token required to export private evaluation material")
        data = build_bundle(lab.db, lab.objects, exp["experiment_id"], include_private=include_private)
        lab.db.log_action("export", ref, op.name, {"include_private": include_private, "bytes": len(data)})
        return Response(data, media_type="application/gzip",
                        headers={"Content-Disposition": f'attachment; filename="{exp["slug"]}-audit.tar.gz"'})

    @app.get("/api/actions")
    def actions(lab: Lab = Depends(get_lab), op: Operator = Depends(operator)) -> list[dict]:
        return lab.db.list_actions()[-500:]


    @app.post("/api/admin/privacy-delete")
    def privacy_delete(body: PrivacyDelete, lab: Lab = Depends(get_lab), op: Operator = Depends(admin)) -> dict:
        run = run_or_404(lab, body.run_id)
        rows = lab.db.list_events(run_id=body.run_id)
        # The answers live in submissions and memory items too, as objects of their own.
        extra_keys = [r["payload_object_key"] for r in lab.db.query(
            "SELECT payload_object_key FROM submissions WHERE CAST(run_id AS text) = ?", (body.run_id,))]
        extra_keys += [r["content_object_key"] for r in lab.db.query(
            "SELECT content_object_key FROM memory_items WHERE CAST(run_id AS text) = ?", (body.run_id,))]
        # In PostgreSQL the service role cannot delete evidence; deletion uses a separate admin login.
        admin_url = os.environ.get("PARLEY_ADMIN_DATABASE_URL")
        admin_db = LabDB(admin_url) if admin_url else lab.db
        try:
            n = admin_db.admin_delete_events(body.run_id, op.name, body.reason)
        finally:
            if admin_db is not lab.db:
                admin_db.close()
        for key in [r["payload_object_key"] for r in rows] + extra_keys:
            lab.objects.admin_delete(key)
        return {"deleted_rows": n, "deleted_objects": len(rows) + len(extra_keys), "run_id": run["run_id"]}

    # ------------------------------------------------------------------ console

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(WEB_DIR / "index.html")

        @app.get("/help", include_in_schema=False)
        def help_page() -> FileResponse:
            return FileResponse(WEB_DIR / "help.html")

    @app.exception_handler(KeyError)
    async def key_error(_: Request, exc: KeyError) -> JSONResponse:
        return JSONResponse({"detail": f"not found: {exc}"}, status_code=404)

    return app


def _exp_public(e: dict) -> dict:
    return {k: v for k, v in e.items() if k != "config"}


app = create_app()
