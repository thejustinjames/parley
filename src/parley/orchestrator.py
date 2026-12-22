"""Experiment orchestrator: plans runs and executes the per-task dialogue protocol.

Every step has a deterministic step key. Before doing anything, a step looks for
its own event; if found, the stored result is reused. A run interrupted at any
point (crash, pause, budget stop) therefore resumes without repeating a model
call that already returned, and without duplicating events.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from . import PROTOCOL_VERSION
from .adapters import build_adapter, model_matches
from .build import build_info
from .config import AgentSpec, EndpointSpec, ExperimentConfig, ModelRegistry
from .context_builder import ContextItem, build_context
from .evaluator import BlindSubmission, Evaluator, Verdict, eligible_judges, judge_with_model
from .events import EventLog
from .memory import build_handover, memory_content_from_run, memory_scope, write_memory_item
from .observers import CallInfo, RunInfo
from .models import (
    ORCHESTRATOR,
    Actor,
    AdapterError,
    Arm,
    ModelAdapter,
    ModelRequest,
    Namespace,
    OutputParseError,
    agent_output_json_schema,
    parse_agent_output,
    parse_swarm_plan,
    swarm_plan_json_schema,
)
from .preflight import endpoint_snapshot
from .prompts import render_peer, repair_prompt
from .storage import LabDB, ObjectStore
from .tasks import TaskBank
from .util import ESTIMATE_METHOD, canonical_json, deterministic_id, estimate_tokens, sha256_bytes, sha256_json, utcnow

logger = logging.getLogger("parley.orchestrator")

LABELS = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta"]


class RunStopped(Exception):
    """Raised to leave a run early. `status` is the run status to record."""

    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


class BudgetExceeded(RunStopped):
    def __init__(self, reason: str):
        super().__init__("completed", f"budget:{reason}")


@dataclass
class AgentResult:
    agent_id: str
    output: dict
    event_id: str
    valid: bool


def normalise_answer(answer: str) -> str:
    return " ".join(answer.lower().split())


def aggregate(results: list[AgentResult]) -> dict:
    """Combine independent answers without interaction: majority vote, tie broken by mean confidence."""
    valid = [r for r in results if r.valid and not r.output.get("abstain")]
    if not valid:
        return {"answer": "", "claims": [], "uncertainties": ["no valid non-abstaining answers"],
                "disagreements": [], "corrections_of_prior_claims": [], "abstain": True}
    groups: dict[str, list[AgentResult]] = {}
    for r in valid:
        groups.setdefault(normalise_answer(r.output["answer"]), []).append(r)

    def conf(rs: list[AgentResult]) -> float:
        cs = [c["confidence"] for r in rs for c in r.output.get("claims", [])]
        return sum(cs) / len(cs) if cs else 0.0

    best_key = sorted(groups, key=lambda k: (-len(groups[k]), -conf(groups[k]), k))[0]
    best = groups[best_key]
    minority = [f"minority answer ({len(rs)}/{len(valid)}): {rs[0].output['answer']}"
                for k, rs in groups.items() if k != best_key]
    return {
        "answer": best[0].output["answer"],
        "claims": [c for r in best for c in r.output.get("claims", [])],
        "uncertainties": sorted({u for r in valid for u in r.output.get("uncertainties", [])}),
        "disagreements": minority,
        "corrections_of_prior_claims": [],
        "abstain": False,
    }


class Orchestrator:
    def __init__(self, db: LabDB, objects: ObjectStore, registry: ModelRegistry, *,
                 adapter_factory: Callable[[AgentSpec], ModelAdapter] = build_adapter,
                 worker_id: str = "worker-local", observers: list | None = None):
        from .observers import loaded_observers

        self.observers = loaded_observers() if observers is None else observers
        self.db = db
        self.objects = objects
        self.registry = registry
        self.adapter_factory = adapter_factory
        self.worker_id = worker_id
        self._adapters: dict[str, ModelAdapter] = {}
        self.halted: str | None = None  # set when the circuit breaker stops the worker
        self._consecutive_failures = 0  # survives across work() calls

    def adapter(self, spec: AgentSpec, endpoint: tuple[str, EndpointSpec] | None = None) -> ModelAdapter:
        if spec.agent_id not in self._adapters:
            if endpoint is None and spec.provider in ("local", "claude-cli", "codex-cli", "mcp"):
                endpoint = self.registry.endpoint_for(spec)
            self._adapters[spec.agent_id] = self.adapter_factory(spec, endpoint)
        return self._adapters[spec.agent_id]

    # ================================================================== planning

    def plan(self, config: ExperimentConfig, bank: TaskBank, *, task_ids: list[str] | None = None) -> dict:
        """Create the experiment and enqueue one run per population x arm x task x replicate."""
        if config.task_bank_sha256 and config.task_bank_sha256 != bank.sha256:
            raise ValueError(f"task bank hash {bank.sha256} does not match config {config.task_bank_sha256}")
        if not self.db.get_source(config.source_sha256) and not config.source_sha256.startswith("UNSET"):
            raise ValueError(f"source {config.source_sha256} has not been imported; run `parley import-source`")
        tasks = bank.ordered()
        if task_ids:
            tasks = [t for t in tasks if t.task_id in task_ids]
        # A material withheld until the critique round would never be shown in an arm without one.
        withheld = [t.task_id for t in tasks if any(m.get("reveal") for m in t.visible.get("materials", []))]
        no_rounds = [a.value for a in config.arms if not a.rounds]
        if withheld and no_rounds:
            raise ValueError(f"tasks {', '.join(withheld)} withhold a material until the critique round, which "
                             f"arms {', '.join(no_rounds)} do not have; plan them in a debate or swarm arm only, or leave them out with --tasks")
        if config.budgets.max_output_tokens_per_agent_round is None:
            # With no per-round budget each call allows the model's own maximum: an API needs a figure.
            missing = [f"{p}/{a.agent_id}" for p in config.populations for a in self.registry.agents(p)
                       if a.provider in ("openai", "anthropic", "gemini", "local") and not a.max_output_tokens]
            if missing:
                raise ValueError(f"no per-round output budget, and {', '.join(missing)} have no max_output_tokens "
                                 "in the registry: set one (from the vendor's documentation) or set a budget")
        experiment_id = deterministic_id("experiment", config.experiment_id)
        exp = self.db.create_experiment(
            experiment_id=experiment_id, slug=config.experiment_id, title=config.title,
            protocol_version=PROTOCOL_VERSION, source_sha256=config.source_sha256,
            task_bank_sha256=bank.sha256, config=config.model_dump(mode="json"),
        )
        created = 0
        for population in config.populations:
            agents = self.registry.agents(population)
            for arm in config.arms:
                for task_index, task in enumerate(tasks):
                    for rep in range(1, config.replicates + 1):
                        if arm.multi_agent:
                            chosen = agents
                        else:
                            solo_id = config.solo_agent.get(population, agents[0].agent_id)
                            chosen = [self.registry.find(solo_id)]
                        run_cfg = {
                            "experiment": config.model_dump(mode="json"),
                            "task_bank_sha256": bank.sha256,
                            "task_index": task_index,
                            "agents": [a.model_dump(mode="json") for a in chosen],
                            "judges": [j.model_dump(mode="json") for j in self.registry.judges
                                       if j.agent_id in config.evaluation.judge_ids],
                            # Endpoint settings as planned (names of key variables only, never keys).
                            "endpoints": {n: self.registry.endpoints[n].model_dump(mode="json")
                                          for n in sorted({a.endpoint for a in chosen if a.endpoint})},
                            "seed": None if config.sampling.seed is None else config.sampling.seed + rep,
                        }
                        run_id = deterministic_id(config.experiment_id, arm.value, population, task.task_id, str(rep))
                        _, was_created = self.db.create_run({
                            "run_id": run_id,
                            "experiment_id": exp["experiment_id"],
                            "arm": arm.value,
                            "population": population,
                            "task_id": task.task_id,
                            "replicate_no": rep,
                            "timepoint": task.timepoint,
                            "memory_scope": memory_scope(population, arm.value, rep) if arm.memory else None,
                            "config": run_cfg,
                            "config_sha256": sha256_json(run_cfg),
                        })
                        created += int(was_created)
        return {"experiment": exp, "runs_created": created}

    # ================================================================== execution

    async def execute(self, run_id: str, bank: TaskBank) -> dict:
        run = self.db.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        exp = self.db.get_experiment(run["experiment_id"])
        cfg = ExperimentConfig.model_validate(run["config"]["experiment"])
        log = EventLog(self.db, self.objects, exp["slug"])
        ctx = None
        try:
            if run["config"]["task_bank_sha256"] != bank.sha256:
                raise RunStopped("failed", "task bank changed since the run was planned")
            ctx = _RunContext(self, run, exp, cfg, bank, log)
            beat = asyncio.create_task(self._heartbeat(run_id))
            try:
                await ctx.go()
            finally:
                beat.cancel()
            self.db.transition_run(run_id, "completed", from_statuses=("running",), stop_reason=ctx.stop_reason)
        except RunStopped as stop:
            if stop.status in ("paused", "cancelled"):
                pass  # status already set by the operator action
            else:
                log.append(run_id, "run_stopped", ORCHESTRATOR, {"status": stop.status, "reason": stop.reason},
                           step_key=f"stopped:{stop.reason}", visibility="operator")
                self.db.transition_run(run_id, stop.status, from_statuses=("running",), stop_reason=stop.reason,
                                       error=stop.reason if stop.status == "failed" else None)
        except Exception as exc:  # noqa: BLE001 - every failure is recorded, then surfaced in the run
            log.append(run_id, "run_failed", ORCHESTRATOR, {"error": repr(exc)}, visibility="operator")
            self.db.transition_run(run_id, "failed", from_statuses=("running",), error=repr(exc))
        final = self.db.get_run(run_id)
        if ctx is not None and self.observers:
            await ctx.observe_end(final["status"], final.get("stop_reason") or final.get("error"))
        return final  # type: ignore[return-value]

    HEARTBEAT_S = 60.0

    async def _heartbeat(self, run_id: str) -> None:
        """Keep the claim fresh, so `requeue_stale` never hands a live run to a second worker."""
        while True:
            await asyncio.sleep(self.HEARTBEAT_S)
            try:
                self.db.heartbeat(run_id, self.worker_id)
            except Exception:  # noqa: BLE001 - a missed beat is retried; it must not end the run
                pass

    async def work(self, bank: TaskBank, *, experiment_id: str | None = None, max_runs: int | None = None,
                   stale_after_s: float = 900.0) -> int:
        """Claim and execute queued runs until none remain."""
        cutoff = datetime.fromtimestamp(utcnow().timestamp() - stale_after_s, tz=utcnow().tzinfo).isoformat()
        self.db.requeue_stale(cutoff)
        done = 0
        self.halted = None
        while max_runs is None or done < max_runs:
            run = self.db.claim_next_run(self.worker_id, experiment_id)
            if run is None:
                break
            result = await self.execute(run["run_id"], bank)
            done += 1
            # Circuit breaker: when an endpoint is down (studio or training window, a gateway
            # restart, memguard refusing), stop instead of failing every queued run in turn.
            if result["status"] == "failed" and (result.get("stop_reason") or "").startswith("transport:"):
                self._consecutive_failures += 1
                limit = ExperimentConfig.model_validate(run["config"]["experiment"]).parsing.max_consecutive_failed_runs
                if self._consecutive_failures >= limit:
                    self.halted = (f"stopped after {self._consecutive_failures} consecutive runs failed on transport errors; "
                                   f"last: {result['stop_reason']}. Check the endpoints (parley preflight), "
                                   "then requeue the failed runs.")
                    self.db.log_action("worker_halted", experiment_id or "*", self.worker_id, {"reason": self.halted})
                    break
            else:
                self._consecutive_failures = 0
        return done


async def gather_all(*aws):
    """Like asyncio.gather, but every sibling finishes before the first error is raised.

    Otherwise a failing agent call leaves its siblings running, and they write events
    after the run has already been recorded as failed.
    """
    results = await asyncio.gather(*aws, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            raise r
    return results


class _RunContext:
    """State for executing one run."""

    def __init__(self, orch: Orchestrator, run: dict, exp: dict, cfg: ExperimentConfig, bank: TaskBank, log: EventLog):
        self.o = orch
        self.db = orch.db
        self.run = run
        self.run_id = run["run_id"]
        self.exp = exp
        self.cfg = cfg
        self.bank = bank
        self.log = log
        self.arm = Arm(run["arm"])
        self.task = bank.tasks[run["task_id"]]
        self.agents = [AgentSpec.model_validate(a) for a in run["config"]["agents"]]
        self.seed = run["config"]["seed"]
        self.rng = random.Random(f"{self.seed}:{run['task_id']}:{run['replicate_no']}:{run['population']}")
        self.stop_reason = "protocol_complete"
        self.output_used, self.input_used, self.usd_used = self._usage_so_far()
        self.started = utcnow()
        self.endpoints = {n: EndpointSpec.model_validate(e) for n, e in run["config"].get("endpoints", {}).items()}
        self.info = RunInfo(run_id=str(self.run_id), experiment_slug=exp["slug"], arm=self.arm.value,
                            population=run["population"], task_id=run["task_id"], worker_id=orch.worker_id,
                            agents=tuple({"agent_id": a.agent_id, "provider": a.provider, "model_id": a.model_id}
                                         for a in self.agents),
                            kind=cfg.kind)

    # ------------------------------------------------------------------ observers (plugins)

    OBSERVER_TIMEOUT_S = 30.0

    def _observer_error(self, name: str, hook: str, exc: BaseException) -> None:
        logger.warning("observer %s failed in %s: %r", name, hook, exc)
        self.log.append(self.run_id, "observer_error", ORCHESTRATOR,
                        {"observer": name, "hook": hook, "error": repr(exc)[:500]}, visibility="operator")

    async def _observe(self, hook: str, *args):
        out = []
        for obs in self.o.observers:
            try:
                res = await asyncio.wait_for(getattr(obs, hook)(self.info, *args), timeout=self.OBSERVER_TIMEOUT_S)
                out.append((obs, res))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - an observer cannot fail a run
                self._observer_error(getattr(obs, "name", type(obs).__name__), hook, exc)
        return out

    async def observe_before(self, call: CallInfo) -> None:
        """Tell the observers a call is about to be made; record what they say; hold if asked."""
        for obs, notices in await self._observe("before_call", call):
            for n in notices or []:
                ev = self.log.append(self.run_id, "observer_notice", ORCHESTRATOR,
                                     {"observer": n.observer, "kind": n.kind, "summary": n.summary,
                                      "detail": n.detail, "step": call.step},
                                     phase=call.phase, round=call.round, visibility="operator")
                if n.kind != "hold":
                    continue
                key = f"observer:{obs.name}:hold:{call.step}"
                if self.log.by_step(self.run_id, key):
                    # This step was held before and a human resumed the run: the resume is the decision.
                    if not self.log.by_step(self.run_id, f"{key}:override"):
                        self.log.append(self.run_id, "observer_override", ORCHESTRATOR,
                                        {"observer": obs.name, "step": call.step, "notice_event_id": ev.event_id},
                                        step_key=f"{key}:override", phase=call.phase, visibility="operator")
                    continue
                self.log.append(self.run_id, "observer_hold", ORCHESTRATOR,
                                {"observer": obs.name, "step": call.step, "summary": n.summary,
                                 "notice_event_id": ev.event_id},
                                step_key=key, phase=call.phase, round=call.round, visibility="operator")
                reason = f"held by {obs.name}: {n.summary}"[:500]
                self.db.transition_run(self.run_id, "paused", from_statuses=("running",), stop_reason=reason)
                raise RunStopped("paused", reason)

    async def observe_end(self, status: str, reason: str | None) -> None:
        usage = {"usd": self.usd_used, "input": self.input_used, "output": self.output_used,
                 "duration_ms": int((utcnow() - self.started).total_seconds() * 1000)}
        await self._observe("run_ended", status, reason, usage)

    # ------------------------------------------------------------------ helpers

    def _usage_so_far(self) -> tuple[int, int, float]:
        out_tokens, in_tokens, usd = 0, 0, 0.0
        for ev in self.log.list(self.run_id, event_type="model_reply"):
            est = ev.payload.get("usage_estimated") or {}
            out = ev.payload.get("output_tokens")
            inp = ev.payload.get("input_tokens")
            out_tokens += (out if out is not None else est.get("output_tokens")) or 0
            in_tokens += (inp if inp is not None else est.get("input_tokens")) or 0
            usd += ev.payload.get("cost_usd") or 0.0
        return out_tokens, in_tokens, usd

    def check_controls(self) -> None:
        status = self.db.get_run(self.run_id)["status"]
        if status == "cancelled":
            raise RunStopped("cancelled", "cancelled by operator")
        if status == "paused":
            raise RunStopped("paused", "paused by operator")
        elapsed = (utcnow() - self.started).total_seconds()
        if elapsed > self.cfg.budgets.max_wall_seconds_per_run:
            raise BudgetExceeded("wall_clock")

    def check_window(self, spec: AgentSpec, messages: list[dict], system: str, max_out: int | None) -> None:
        """Refuse a prompt the model cannot take: its estimated size plus the reply's allowance must
        fit the model's context window. Never cut it to fit; the agent would answer another question."""
        if not spec.context_length:
            return
        prompt = estimate_tokens(system + "".join(str(m.get("content", "")) for m in messages))
        if prompt + (max_out or 0) > spec.context_length:
            raise AdapterError(f"{spec.agent_id}: the prompt is about {prompt:,} tokens ({ESTIMATE_METHOD}) and the reply "
                               f"may take {max_out or 0:,}, over {spec.model_id}'s context window of "
                               f"{spec.context_length:,}", kind="bad_request", retryable=False)

    def check_budget(self, spec: AgentSpec, max_out: int | None) -> None:
        b = self.cfg.budgets
        if b.max_total_tokens_per_run is not None and self.output_used >= b.max_total_tokens_per_run:
            raise BudgetExceeded(f"output_tokens ({self.output_used} used of {b.max_total_tokens_per_run})")
        if b.max_input_tokens_per_run is not None and self.input_used >= b.max_input_tokens_per_run:
            raise BudgetExceeded(f"input_tokens ({self.input_used} used of {b.max_input_tokens_per_run})")
        worst = (max_out or 0) * spec.pricing.output_per_mtok_usd / 1e6
        if self.usd_used + worst > b.max_usd_per_run:
            raise BudgetExceeded(f"usd ({self.usd_used:.4f} used of {b.max_usd_per_run})")

    def base_items(self, initial: bool = False) -> list[ContextItem]:
        items = []
        for m in self.task.visible.get("materials", []):
            label = m.get("label", "material")
            if m.get("reveal") == "after_initial":
                if initial:
                    continue  # withheld from the blind first answers
                label += " (withheld from your first answer; shown after it)"
            items.append(ContextItem(Namespace.CANONICAL_SOURCE, "material", label,
                                     self.bank.material_text(m), m.get("ref") or m.get("path")))
        if self.handover is not None:
            items.append(ContextItem(Namespace.AGENT_MEMORY, "memory", f"memory {self.run['memory_scope']}",
                                     self.handover["text"], "memory:handover"))
        if self.cfg.facilitation.agent_visible_annotations:
            for a in self.db.list_annotations(experiment_id=self.exp["experiment_id"], agent_visible=True):
                if a["target_kind"] in ("task", "source_turn") and (
                        a["target_kind"] != "task" or a["target_ref"] == self.task.task_id):
                    items.append(ContextItem(Namespace.CANONICAL_SOURCE, "annotation",
                                             f"annotation {a['kind']} on {a['target_ref']}", a["body"],
                                             a["annotation_id"]))
        for note in self.facilitator_notes():
            items.append(ContextItem(Namespace.CANONICAL_SOURCE, "facilitator", "facilitator note",
                                     note.payload["text"], note.event_id))
        return items

    def facilitator_notes(self):
        if not self.cfg.facilitation.allow_facilitator_messages:
            return []
        return self.log.list(self.run_id, event_type="facilitator_message")

    # ------------------------------------------------------------------ model calls

    async def call_agent(self, spec: AgentSpec, phase: str, round_no: int | None, step: str,
                         items: list[ContextItem], *, parser=parse_agent_output,
                         schema=agent_output_json_schema) -> AgentResult:
        done = self.log.by_step(self.run_id, f"{step}:message")
        if done:
            return AgentResult(spec.agent_id, done.payload["output"], done.event_id, done.payload["valid"])
        self.check_controls()
        actor = Actor(kind="model", provider=spec.provider, model_id=spec.model_id, agent_id=spec.agent_id)

        ctx_ev = self.log.by_step(self.run_id, f"{step}:context")
        if ctx_ev is None:
            built = build_context(self.task.visible, phase, items)
            ctx_ev = self.log.append(self.run_id, "context_snapshot", ORCHESTRATOR,
                                     {"agent_id": spec.agent_id, **built.record()},
                                     step_key=f"{step}:context", phase=phase, round=round_no,
                                     metadata={"agent_id": spec.agent_id, "context_sha256": built.sha256,
                                               "annotations": sum(1 for i in items if i.kind == "annotation")})
        context = ctx_ev.payload
        messages = list(context["messages"])
        call_info = CallInfo(step=step, phase=phase, round=round_no, agent_id=spec.agent_id,
                             provider=spec.provider, model_id=spec.model_id,
                             context_sha256=context.get("context_sha256") or "",
                             flags=tuple(context.get("quarantine_flags") or ()))
        # The per-round budget when the experiment sets one; with none, the model's own maximum.
        max_out = self.cfg.budgets.max_output_tokens_per_agent_round
        if max_out is None:
            max_out = spec.max_output_tokens
        temperature = spec.temperature if spec.temperature is not None else self.cfg.sampling.temperature
        if spec.provider == "anthropic" and spec.temperature is None:
            temperature = None  # current Claude models reject sampling parameters
        errors: list[str] = []
        policy = self.cfg.parsing
        parents = [ctx_ev.event_id]

        for attempt in range(policy.max_parse_retries + 1):
            reply_ev = self.log.by_step(self.run_id, f"{step}:a{attempt}:reply")
            if reply_ev is None:
                self.check_window(spec, messages, context["system"], max_out)
                self.check_budget(spec, max_out)
                if self.o.observers:
                    await self.observe_before(call_info)
                request = ModelRequest(model_id=spec.model_id, messages=messages, max_output_tokens=max_out,
                                       temperature=temperature, seed=self.seed, system=context["system"],
                                       json_schema=schema() if spec.structured_output else None,
                                       metadata={"phase": phase, "task_id": self.task.task_id, "round": round_no,
                                                 "run_id": self.run_id})
                reply = await self._generate_with_retries(spec, request, step, attempt, phase, round_no)
                # Usage the route does not report is estimated from the text, marked as such.
                estimated = {}
                if reply.input_tokens is None:
                    estimated["input_tokens"] = estimate_tokens(context["system"] + "".join(
                        str(m.get("content", "")) for m in messages))
                if reply.output_tokens is None:
                    estimated["output_tokens"] = estimate_tokens(reply.text)
                if estimated:
                    estimated["method"] = ESTIMATE_METHOD
                in_tok = reply.input_tokens if reply.input_tokens is not None else estimated.get("input_tokens", 0)
                out_tok = reply.output_tokens if reply.output_tokens is not None else estimated.get("output_tokens", 0)
                cost = ((reply.input_tokens or 0) * spec.pricing.input_per_mtok_usd
                        + (reply.output_tokens or 0) * spec.pricing.output_per_mtok_usd) / 1e6
                payload = {
                    "agent_id": spec.agent_id,
                    "request": {"model_id": spec.model_id, "max_output_tokens": max_out, "temperature": temperature,
                                "seed": self.seed, "context_event_id": ctx_ev.event_id,
                                "messages_sha256": sha256_json(messages), "attempt": attempt},
                    "text": reply.text,
                    "provider_response_id": reply.provider_response_id,
                    "actual_model_id": reply.actual_model_id,
                    "input_tokens": reply.input_tokens,
                    "output_tokens": reply.output_tokens,
                    "usage_estimated": estimated or None,
                    "latency_ms": reply.latency_ms,
                    "finish_reason": reply.finish_reason,
                    "raw_usage": reply.raw_usage,
                    "sampling_applied": reply.sampling_applied,
                    "raw_response": self._externalise_harness(reply.raw_response),
                    "cost_usd": round(cost, 8),
                    "pricing_source": spec.pricing.source,
                }
                reply_ev = self.log.append(self.run_id, "model_reply", actor, payload,
                                           step_key=f"{step}:a{attempt}:reply", phase=phase, round=round_no,
                                           parent_ids=parents,
                                           metadata={"agent_id": spec.agent_id, "cost_usd": round(cost, 8),
                                                     "tokens": in_tok + out_tok,
                                                     "input_tokens": in_tok,
                                                     "output_tokens": out_tok,
                                                     "tokens_estimated": bool(estimated),
                                                     "finish_reason": reply.finish_reason,
                                                     "harness_sha256": (payload["raw_response"] or {}).get(
                                                         "harness_context_ref", {}).get("sha256"),
                                                     "harness": reply.sampling_applied.get("harness"),
                                                     "latency_ms": reply.latency_ms})
                self.output_used += out_tok
                self.input_used += in_tok
                self.usd_used += cost
                if self.o.observers:
                    await self._observe("after_call", call_info, {
                        "actual_model_id": reply.actual_model_id, "input_tokens": in_tok, "output_tokens": out_tok,
                        "cost_usd": round(cost, 8), "latency_ms": reply.latency_ms,
                        "finish_reason": reply.finish_reason})
                tps = (reply.output_tokens / (reply.latency_ms / 1000)) if reply.output_tokens and reply.latency_ms else None
                if spec.min_tokens_per_s and tps is not None and (reply.output_tokens or 0) >= 50 \
                        and tps < spec.min_tokens_per_s:
                    # The protocol's "GPU runtime swaps to slow CPU execution" case, or a frozen GPU.
                    self.log.append(self.run_id, "slow_inference", ORCHESTRATOR,
                                    {"agent_id": spec.agent_id, "tokens_per_s": round(tps, 2),
                                     "threshold": spec.min_tokens_per_s, "latency_ms": reply.latency_ms},
                                    step_key=f"{step}:a{attempt}:slow", phase=phase, round=round_no,
                                    parent_ids=[reply_ev.event_id], visibility="operator",
                                    metadata={"agent_id": spec.agent_id})
            reported = reply_ev.payload.get("actual_model_id")
            if not model_matches(spec.model_id, reported):
                # Checked on every reply, stored ones included: a run requeued after a mismatch
                # must not complete on the other model's answer.
                self.log.append(self.run_id, "model_version_mismatch", ORCHESTRATOR,
                                {"agent_id": spec.agent_id, "pinned": spec.model_id,
                                 "reported": reported, "policy": spec.on_model_mismatch},
                                step_key=f"{step}:a{attempt}:mismatch", phase=phase, round=round_no,
                                parent_ids=[reply_ev.event_id], visibility="operator",
                                metadata={"agent_id": spec.agent_id})
                if spec.on_model_mismatch == "fail":
                    raise RunStopped("failed", f"model mismatch for {spec.agent_id}: "
                                               f"{reported!r} != {spec.model_id!r}")
            text = reply_ev.payload["text"]
            parents.append(reply_ev.event_id)
            try:
                output = parser(text).model_dump()
            except OutputParseError as exc:
                errors.append(str(exc))
                self.log.append(self.run_id, "parse_failure", ORCHESTRATOR,
                                {"agent_id": spec.agent_id, "attempt": attempt, "error": str(exc)[:2000],
                                 "finish_reason": reply_ev.payload.get("finish_reason"),
                                 "truncated": reply_ev.payload.get("finish_reason") in ("length", "max_tokens"),
                                 "policy": policy.model_dump()},
                                step_key=f"{step}:a{attempt}:parse_failure", phase=phase, round=round_no,
                                parent_ids=[reply_ev.event_id], metadata={"agent_id": spec.agent_id})
                messages = messages + [{"role": "assistant", "content": text},
                                       {"role": "user", "content": repair_prompt(str(exc))}]
                continue
            ev = self.log.append(self.run_id, "agent_message", actor,
                                 {"agent_id": spec.agent_id, "output": output, "valid": True, "attempts": attempt + 1},
                                 step_key=f"{step}:message", phase=phase, round=round_no, parent_ids=parents,
                                 metadata={"agent_id": spec.agent_id})
            return AgentResult(spec.agent_id, output, ev.event_id, True)

        invalid = {"invalid": True, "answer": "", "errors": errors}
        ev = self.log.append(self.run_id, "agent_message", actor,
                             {"agent_id": spec.agent_id, "output": invalid, "valid": False,
                              "attempts": policy.max_parse_retries + 1},
                             step_key=f"{step}:message", phase=phase, round=round_no, parent_ids=parents,
                             metadata={"agent_id": spec.agent_id, "invalid": True})
        return AgentResult(spec.agent_id, invalid, ev.event_id, False)

    def _externalise_harness(self, raw: dict | None) -> dict | None:
        """Harness context (Codex's ~17k-token prompt, Claude Code's init) is stored once by content hash;
        the reply keeps a reference. Identical contexts across thousands of calls cost one object."""
        if not raw or "harness_context" not in raw:
            return raw
        data = canonical_json(raw["harness_context"])
        digest = sha256_bytes(data)
        key = f"harness/{digest}.json"
        self.o.objects.put(key, data)
        hc = raw["harness_context"]
        return {**{k: v for k, v in raw.items() if k != "harness_context"},
                "harness_context_ref": {"key": key, "sha256": digest, "harness": hc.get("harness"),
                                        "version": hc.get("version")}}

    def endpoint_of(self, spec: AgentSpec) -> tuple[str, EndpointSpec] | None:
        if spec.endpoint and spec.endpoint in self.endpoints:
            return spec.endpoint, self.endpoints[spec.endpoint]
        return self.o.registry.endpoint_for(spec) if spec.provider in ("local", "claude-cli", "codex-cli", "mcp") else None

    async def _generate_with_retries(self, spec, request, step, attempt, phase, round_no):
        endpoint = self.endpoint_of(spec)
        adapter = self.o.adapter(spec, endpoint)
        tries = self.cfg.parsing.max_transport_retries
        max_wait = endpoint[1].retry_max_wait_s if endpoint else 300.0
        waited = 0.0
        for t in range(tries + 1):
            try:
                return await adapter.generate(request)
            except AdapterError as exc:
                base = self.cfg.budgets.transport_backoff_s
                # Retry-After when the server gives one; otherwise exponential back-off with
                # jitter, capped at 60 s. A memguard refusal waits longer: memory frees slowly.
                delay = exc.retry_after if exc.retry_after is not None else min(60.0, base * (2 ** t))
                if exc.kind == "load_refused" and base:
                    delay = max(delay, 30.0)
                delay = delay * random.uniform(1.0, 1.25) if delay else 0.0
                give_up = not exc.retryable or t == tries or waited + delay > max_wait
                self.log.append(self.run_id, "transport_error", ORCHESTRATOR,
                                {"agent_id": spec.agent_id, "endpoint": endpoint[0] if endpoint else None,
                                 "kind": exc.kind, "error": str(exc)[:2000], "status": exc.status,
                                 "retryable": exc.retryable, "try": t, "retry_after": exc.retry_after,
                                 "next_delay_s": None if give_up else round(delay, 2), "waited_s": round(waited, 2)},
                                step_key=f"{step}:a{attempt}:t{t}:error:{utcnow().timestamp():.3f}",
                                phase=phase, round=round_no, visibility="operator",
                                metadata={"agent_id": spec.agent_id, "kind": exc.kind,
                                          "endpoint": endpoint[0] if endpoint else None})
                if give_up:
                    # No silent fallback to another model or endpoint: the run fails and says why.
                    raise RunStopped("failed", f"transport:{exc.kind}: {spec.agent_id}: {exc}") from exc
                self.check_controls()
                await asyncio.sleep(delay)
                waited += delay
        raise AssertionError("unreachable")

    # ------------------------------------------------------------------ protocol

    async def go(self) -> None:
        snapshots = {}
        if not self.log.by_step(self.run_id, "run_started"):
            for a in self.agents:
                ep = self.endpoint_of(a)
                if ep and a.provider == "local":
                    snap = await endpoint_snapshot(*ep)
                    snapshots[ep[0]] = {k: snap.get(k) for k in ("host", "base_url", "models", "topology", "error")}
        self.log.append(self.run_id, "run_started", ORCHESTRATOR,
                        {"endpoints_seen": snapshots, "arm": self.arm.value, "letter": self.arm.letter, "population": self.run["population"],
                         "task_id": self.task.task_id, "agents": [a.agent_id for a in self.agents],
                         "config_sha256": self.run["config_sha256"], "worker": self.o.worker_id,
                         "build": build_info()},
                        step_key="run_started", visibility="operator")
        if self.o.observers:
            await self._observe("run_started")
        self.handover = self._handover()
        items = self.base_items(initial=True)

        # Phase 0: independent initial answers. Blind by construction: the context
        # builder rejects peer material in this phase.
        initial = await gather_all(*[
            self.call_agent(a, "initial", 0, f"p0:{a.agent_id}", items) for a in self.agents
        ])
        current = {r.agent_id: r for r in initial}
        self.log.append(self.run_id, "barrier_initial", ORCHESTRATOR,
                        {"agents": sorted(current), "event_ids": [r.event_id for r in initial]},
                        step_key="barrier_initial", phase="initial", round=0,
                        parent_ids=[r.event_id for r in initial])
        initial_combined = initial[0].output if len(initial) == 1 else aggregate(list(initial))

        if not self.arm.multi_agent:
            final, final_parent = initial[0].output, [initial[0].event_id]
        elif self.arm.swarm:
            final_res = await self._swarm(current)
            final, final_parent = final_res.output, [final_res.event_id]
        elif not self.arm.debate:
            final = initial_combined
            ev = self.log.append(self.run_id, "ensemble_aggregate", ORCHESTRATOR,
                                 {"method": "majority_vote_tiebreak_mean_confidence", "output": final},
                                 step_key="ensemble_aggregate", phase="synthesis",
                                 parent_ids=[r.event_id for r in initial])
            final_parent = [ev.event_id]
        else:
            current = await self._debate(current)
            final_res = await self._synthesis(current)
            final, final_parent = final_res.output, [final_res.event_id]

        final_ev = self.log.append(self.run_id, "final_answer", ORCHESTRATOR,
                                   {"initial": initial_combined, "final": final,
                                    "initial_event_ids": [r.event_id for r in initial]},
                                   step_key="final_answer", phase="synthesis", parent_ids=final_parent)
        self.check_controls()
        if self.cfg.kind == "consultation":
            return  # an outside question: no answer key to score against, and nothing for memory
        verdicts = await self._evaluate(initial_combined, final)
        self._memory_write(final, {r.agent_id: r.output for r in initial}, final_ev.event_id, verdicts)

    def _handover(self) -> dict | None:
        if not self.arm.memory:
            return None
        ev = self.log.by_step(self.run_id, "memory:handover")
        if ev is None:
            h = build_handover(self.db, self.o.objects, experiment_id=self.exp["experiment_id"],
                               source_sha256=self.exp["source_sha256"], scope=self.run["memory_scope"],
                               task=self.task.visible, mode=self.cfg.memory.handover,
                               budget_tokens=self.cfg.memory.max_context_tokens)
            ev = self.log.append(self.run_id, "memory_handover", ORCHESTRATOR,
                                 {"packet": h.packet, "text": h.text, "memory_ids": h.memory_ids, "tokens": h.tokens},
                                 step_key="memory:handover", phase="initial")
        return ev.payload

    def _labels(self, round_no: int) -> tuple[list[AgentSpec], dict[str, str]]:
        """Randomised speaker order and fresh anonymous labels for a round (deterministic per seed)."""
        rng = random.Random(f"{self.seed}:{self.task.task_id}:{self.run['replicate_no']}:round:{round_no}")
        order = list(self.agents)
        rng.shuffle(order)
        names = LABELS[: len(order)]
        rng.shuffle(names)
        return order, {a.agent_id: names[i] for i, a in enumerate(order)}

    async def _debate(self, current: dict[str, AgentResult]) -> dict[str, AgentResult]:
        previous_answers = None
        for r in range(1, self.cfg.rounds_max + 1):
            self.check_controls()
            order, labels = self._labels(r)
            self.log.append(self.run_id, "exchange", ORCHESTRATOR,
                            {"round": r, "speaker_order": [a.agent_id for a in order], "labels": labels},
                            step_key=f"r{r}:exchange", phase="exchange", round=r, visibility="operator")
            items = self.base_items()

            def peers_for(agent_id: str, source: dict[str, AgentResult], kind: str) -> list[ContextItem]:
                return [ContextItem(Namespace.AGENT_MEMORY, kind, f"participant {labels[a.agent_id]}",
                                    render_peer(labels[a.agent_id], source[a.agent_id].output,
                                                source[a.agent_id].event_id),
                                    source[a.agent_id].event_id)
                        for a in order if a.agent_id != agent_id]

            def own(agent_id: str) -> ContextItem:
                res = current[agent_id]
                return ContextItem(Namespace.AGENT_MEMORY, "own", "your answer",
                                   render_peer("you", res.output, res.event_id), res.event_id)

            critiques = await gather_all(*[
                self.call_agent(a, "critique", r, f"r{r}:critique:{a.agent_id}",
                                items + [own(a.agent_id)] + peers_for(a.agent_id, current, "peer"))
                for a in order
            ])
            crit = {c.agent_id: c for c in critiques}
            revisions = await gather_all(*[
                self.call_agent(a, "revision", r, f"r{r}:revision:{a.agent_id}",
                                items + [own(a.agent_id)] + peers_for(a.agent_id, crit, "critique"))
                for a in order
            ])
            current = {res.agent_id: res for res in revisions}

            answers = {k: normalise_answer(v.output.get("answer", "")) for k, v in current.items()}
            unanimous = len(set(answers.values())) == 1
            unchanged = previous_answers == answers
            self.log.append(self.run_id, "round_complete", ORCHESTRATOR,
                            {"round": r, "answers_by_label": {labels[k]: v for k, v in answers.items()},
                             "unanimous": unanimous, "unchanged": unchanged},
                            step_key=f"r{r}:complete", phase="revision", round=r,
                            parent_ids=[x.event_id for x in revisions])
            if unanimous or unchanged:
                self.log.append(self.run_id, "convergence_stop", ORCHESTRATOR,
                                {"round": r, "reason": "unanimous" if unanimous else "answers_unchanged"},
                                step_key=f"r{r}:converged", phase="revision", round=r)
                break
            previous_answers = answers
            if self.cfg.facilitation.pause_after_each_round and r < self.cfg.rounds_max:
                if self.log.by_step(self.run_id, f"facilitator:continue:r{r}") is None:
                    self.log.append(self.run_id, "awaiting_facilitator", ORCHESTRATOR, {"round": r},
                                    step_key=f"r{r}:awaiting_facilitator", phase="revision", round=r)
                    self.db.transition_run(self.run_id, "paused", from_statuses=("running",),
                                           stop_reason=f"awaiting facilitator after round {r}")
                    raise RunStopped("paused", f"awaiting facilitator after round {r}")
        return current

    def _rotating_role(self) -> tuple[AgentSpec, int]:
        ordered = sorted(self.agents, key=lambda a: a.agent_id)
        idx = (self.run["config"]["task_index"] + self.run["replicate_no"]) % len(ordered)
        return (ordered[idx] if self.cfg.synthesis_agent_rotation else ordered[0]), idx

    async def _synthesis(self, current: dict[str, AgentResult]) -> AgentResult:
        ordered = sorted(self.agents, key=lambda a: a.agent_id)
        synth, idx = self._rotating_role()
        _, labels = self._labels(99)
        items = self.base_items() + [
            ContextItem(Namespace.AGENT_MEMORY, "peer", f"participant {labels[a.agent_id]}",
                        render_peer(labels[a.agent_id], current[a.agent_id].output, current[a.agent_id].event_id),
                        current[a.agent_id].event_id)
            for a in ordered
        ]
        self.log.append(self.run_id, "synthesis_role", ORCHESTRATOR,
                        {"synthesiser": synth.agent_id, "rotation_index": idx, "labels": labels},
                        step_key="synthesis:role", phase="synthesis", visibility="operator")
        return await self.call_agent(synth, "synthesis", None, f"synthesis:{synth.agent_id}", items)

    async def _swarm(self, initial: dict[str, AgentResult]) -> AgentResult:
        """Arm G. A rotating coordinator splits the task into parts after the blind first answers;
        the parts are worked in parallel in waves, each part by a different agent in each wave, and
        from the second wave every worker sees the findings on every part; the coordinator then
        synthesises the findings, keeping dissent. Agents never address each other: findings are
        relayed anonymised, as peers' answers are in a debate."""
        coord, idx = self._rotating_role()
        _, labels = self._labels(0)
        base = self.base_items()
        peers = [ContextItem(Namespace.AGENT_MEMORY, "peer", f"participant {labels[a.agent_id]}",
                             render_peer(labels[a.agent_id], initial[a.agent_id].output, initial[a.agent_id].event_id),
                             initial[a.agent_id].event_id)
                 for a in sorted(self.agents, key=lambda a: labels[a.agent_id])]
        self.log.append(self.run_id, "swarm_role", ORCHESTRATOR,
                        {"coordinator": coord.agent_id, "rotation_index": idx, "labels": labels},
                        step_key="swarm:role", phase="decomposition", visibility="operator")
        plan = await self.call_agent(coord, "decomposition", None, f"swarm:plan:{coord.agent_id}", base + peers,
                                     parser=parse_swarm_plan, schema=swarm_plan_json_schema)
        if plan.valid:
            parts = [s["question"] for s in plan.output["subtasks"]]
        else:
            # No usable plan: the whole task becomes the one part, and the run says so.
            parts = [self.task.visible["prompt"]]
            self.log.append(self.run_id, "swarm_plan_failed", ORCHESTRATOR,
                            {"coordinator": coord.agent_id, "fallback": "whole task as one part"},
                            step_key="swarm:plan_failed", phase="decomposition", parent_ids=[plan.event_id])
        parts_text = "\n".join(f"Part {i + 1}: {q}" for i, q in enumerate(parts))

        findings: dict[int, AgentResult] = {}
        previous: dict[int, str] | None = None
        for w in range(1, self.cfg.rounds_max + 1):
            self.check_controls()
            order, _ = self._labels(w)
            # Part i goes to a different agent in each wave, so every part is re-worked by fresh eyes.
            assignment = {i: order[(i + w - 1) % len(order)] for i in range(len(parts))}
            self.log.append(self.run_id, "swarm_assignment", ORCHESTRATOR,
                            {"wave": w, "parts": len(parts),
                             "assignment": {str(i + 1): a.agent_id for i, a in assignment.items()}},
                            step_key=f"w{w}:assignment", phase="work", round=w, visibility="operator")
            shown = [ContextItem(Namespace.AGENT_MEMORY, "finding", f"part {i + 1}",
                                 render_peer(f"part {i + 1}", findings[i].output, findings[i].event_id),
                                 findings[i].event_id) for i in sorted(findings)]

            def work(i: int, w: int = w, shown: list = shown):
                own = ContextItem(Namespace.AGENT_MEMORY, "subtask", f"part {i + 1} of {len(parts)}",
                                  f"All parts:\n{parts_text}\n\nYour part: Part {i + 1}", plan.event_id)
                return self.call_agent(assignment[i], "work", w, f"w{w}:part{i + 1}:{assignment[i].agent_id}",
                                       base + [own] + shown)

            results = await gather_all(*[work(i) for i in range(len(parts))])
            for i, res in enumerate(results):
                if res.valid or i not in findings:  # an invalid reply keeps the part's last valid finding
                    findings[i] = res
            answers = {i: normalise_answer(r.output.get("answer", "")) for i, r in findings.items()}
            unchanged = previous == answers
            self.log.append(self.run_id, "wave_complete", ORCHESTRATOR,
                            {"wave": w, "answers_by_part": {str(i + 1): a for i, a in answers.items()},
                             "unchanged": unchanged},
                            step_key=f"w{w}:complete", phase="work", round=w,
                            parent_ids=[r.event_id for r in results])
            if unchanged:
                self.log.append(self.run_id, "convergence_stop", ORCHESTRATOR,
                                {"round": w, "reason": "findings_unchanged"},
                                step_key=f"w{w}:converged", phase="work", round=w)
                break
            previous = answers

        items = base + [ContextItem(Namespace.AGENT_MEMORY, "subtask", "the parts of the task", parts_text,
                                    plan.event_id)] + [
            ContextItem(Namespace.AGENT_MEMORY, "finding", f"part {i + 1}",
                        render_peer(f"part {i + 1}", findings[i].output, findings[i].event_id), findings[i].event_id)
            for i in sorted(findings)]
        self.log.append(self.run_id, "synthesis_role", ORCHESTRATOR,
                        {"synthesiser": coord.agent_id, "rotation_index": idx, "labels": labels},
                        step_key="synthesis:role", phase="synthesis", visibility="operator")
        return await self.call_agent(coord, "synthesis", None, f"synthesis:{coord.agent_id}", items)

    # ------------------------------------------------------------------ phase 5 and 6


    def _blind_id(self, kind: str) -> str:
        salt = os.environ.get("PARLEY_BLIND_SALT")
        if not salt:
            # The default is public, so anyone with run ids could recompute the blind ids.
            if os.environ.get("PARLEY_DEV_NO_AUTH") != "1" and os.environ.get("PARLEY_ALLOW_DEV_SALT") != "1":
                raise RunStopped("failed", "PARLEY_BLIND_SALT is not set; blind ids would be recomputable")
            salt = "dev-salt-change-me"
        return deterministic_id("submission", salt, self.run_id, kind)

    async def _evaluate(self, initial: dict, final: dict) -> dict[str, dict]:
        evaluator = Evaluator(self.cfg.evaluation)
        key = self.task.key
        verdicts: dict[str, dict] = {}
        existing = {s["metric"] + ":" + s["submission"] for s in self.db.list_scores(run_id=self.run_id)}
        mapping = {}
        for kind, output in (("initial", initial), ("final", final)):
            sid = self._blind_id(kind)
            mapping[kind] = sid
            data = canonical_json({"submission_id": sid, "task_id": self.task.task_id, "output": output})
            okey = f"eval/{self.exp['slug']}/submissions/{sid}.json"
            digest = self.o.objects.put(okey, data)
            sub = BlindSubmission(sid, self.task.task_id, output)
            verdict = evaluator.score(sub, key)
            if key["method"] == "model_judge" and not output.get("invalid"):
                verdict = await self._model_judge(kind, sub, key) or verdict
            self.db.insert_submission({"submission_id": sid, "run_id": self.run_id, "kind": kind,
                                       "task_id": self.task.task_id, "payload_object_key": okey,
                                       "payload_sha256": digest, "needs_human": verdict.needs_human})
            for metric, value in verdict.metrics.items():
                if f"{metric}:{kind}" in existing:
                    continue
                self.db.insert_score({"run_id": self.run_id, "submission": kind, "metric": metric, "value": value,
                                      "rubric_version": key.get("rubric_version", "rubric-v1"),
                                      "evaluator_id": verdict.evaluator_id,
                                      "evidence": {**verdict.evidence, "submission_id": sid}})
            verdicts[kind] = {"metrics": verdict.metrics, "needs_human": verdict.needs_human}
        # The link between blind ids and the run lives only in the private namespace.
        self.log.append(self.run_id, "evaluation_mapping", Actor(kind="evaluator", agent_id=EVALUATOR_NAME),
                        {"submissions": mapping, "verdicts": verdicts, "rubric_version": key.get("rubric_version")},
                        step_key="evaluation", phase="evaluation", visibility="evaluation_private")
        return verdicts

    async def _model_judge(self, kind: str, sub: BlindSubmission, key: dict):
        """A model judge's verdict, recorded once by step and reused on resume, so the scores and
        the evaluation mapping always agree. Recorded in the private namespace: it names the run."""
        stored = self.log.by_step(self.run_id, f"judge:{kind}")
        if stored is None:
            families = {a.family for a in self.agents}
            judges = eligible_judges([AgentSpec.model_validate(j) for j in self.run["config"]["judges"]], families)
            if not judges:
                return None
            judge = judges[(self.run["replicate_no"] + len(kind)) % len(judges)]  # rotate judges
            try:
                v = await judge_with_model(self.o.adapter(judge, self.endpoint_of(judge)), judge, sub, key)
            except AdapterError as exc:
                v = Verdict({"accuracy": None}, {"judge_error": str(exc)[:500], "kind": exc.kind},
                            needs_human=True, evaluator_id=f"model:{judge.agent_id}")
            stored = self.log.append(self.run_id, "judge_verdict", Actor(kind="evaluator", agent_id=judge.agent_id),
                                     {"submission_id": sub.submission_id, "metrics": v.metrics,
                                      "evidence": v.evidence, "needs_human": v.needs_human,
                                      "evaluator_id": v.evaluator_id},
                                     step_key=f"judge:{kind}", phase="evaluation",
                                     visibility="evaluation_private")
        p = stored.payload
        return Verdict(dict(p["metrics"]), dict(p["evidence"]), needs_human=p["needs_human"],
                       evaluator_id=p["evaluator_id"])

    def _memory_write(self, final: dict, initial_outputs: dict[str, dict], final_event_id: str,
                      verdicts: dict[str, dict]) -> None:
        if not (self.arm.memory and self.cfg.memory.write_after_score):
            return
        if self.log.by_step(self.run_id, "memory:write"):
            return
        lineage = [e.event_id for e in self.log.list(self.run_id, event_type="agent_message")] + [final_event_id]
        invalidated = [c for c in final.get("corrections_of_prior_claims", [])]
        content = memory_content_from_run(self.run, self.task.visible, final, initial_outputs, lineage, invalidated)
        state = "unverified"
        if self.cfg.memory.include_score_feedback:
            acc = verdicts.get("final", {}).get("metrics", {}).get("accuracy")
            state = "pending_human" if acc is None else ("verified" if acc >= 1.0 else "refuted")
        if self.cfg.memory.require_human_approval:
            self.log.append(self.run_id, "memory_candidate", ORCHESTRATOR,
                            {"scope": self.run["memory_scope"], "content": content, "verification_state": state},
                            step_key="memory:write", phase="memory_write")
            return
        item = write_memory_item(self.db, self.o.objects, experiment_id=self.exp["experiment_id"],
                                 experiment_slug=self.exp["slug"], scope=self.run["memory_scope"],
                                 run_id=self.run_id, content=content, verification_state=state)
        self.log.append(self.run_id, "memory_written", ORCHESTRATOR,
                        {"memory_id": item["memory_id"], "memory_version": item["memory_version"],
                         "scope": item["scope"], "verification_state": state},
                        step_key="memory:write", phase="memory_write", parent_ids=lineage[-1:])


EVALUATOR_NAME = "programmatic-v0.1"


def approve_memory_candidate(db: LabDB, objects: ObjectStore, run_id: str, approver: str,
                             edited_state: str | None = None) -> dict:
    """Human approval of a gated memory candidate (facilitator role)."""
    run = db.get_run(run_id)
    exp = db.get_experiment(run["experiment_id"])
    log = EventLog(db, objects, exp["slug"])
    cand = log.by_step(run_id, "memory:write")
    if cand is None or cand.event_type != "memory_candidate":
        raise ValueError("no pending memory candidate for this run")
    done = log.by_step(run_id, "memory:approved")
    if done:
        return done.payload
    state = edited_state or cand.payload["verification_state"]
    item = write_memory_item(db, objects, experiment_id=exp["experiment_id"], experiment_slug=exp["slug"],
                             scope=cand.payload["scope"], run_id=run_id, content=cand.payload["content"],
                             verification_state=state)
    ev = log.append(run_id, "memory_approved", Actor(kind="human", agent_id=approver),
                    {"memory_id": item["memory_id"], "memory_version": item["memory_version"],
                     "verification_state": state}, step_key="memory:approved", phase="memory_write",
                    parent_ids=[cand.event_id])
    return ev.payload

