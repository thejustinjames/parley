"""Model limits, optional budgets and estimated usage: a route that reports no tokens (a queue worker's
Claude worker) still counts against the budget, a prompt over a model's window fails before it
is sent, and an experiment may run with no output cap as long as every API agent has its own."""

import asyncio
import dataclasses

import pytest

from parley.adapters.mock import MockAdapter

from .conftest import agent_json


@pytest.fixture
def unreported(monkeypatch):
    """The mock route, but reporting no usage at all."""
    original = MockAdapter.generate

    async def generate(self, request):
        reply = await original(self, request)
        return dataclasses.replace(reply, input_tokens=None, output_tokens=None)

    monkeypatch.setattr(MockAdapter, "generate", generate)


def _replies(lab):
    run = lab.db.list_runs()[0]
    return run, [e for e in lab.db.list_events(run_id=run["run_id"]) if e["event_type"] == "model_reply"]


def test_unreported_usage_is_estimated_marked_and_counted(lab, unreported):
    orch = lab.orchestrator(lambda spec, req: agent_json("4"))
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run, replies = _replies(lab)
    assert run["status"] == "completed"
    md = replies[0]["metadata"]
    assert md["tokens_estimated"] is True and md["output_tokens"] > 0 and md["input_tokens"] > 0
    from parley.analysis import report

    arm = report(lab.db, lab.db.list_experiments()[0]["experiment_id"])["arms"][0]
    assert arm["calls_with_estimated_tokens"] == arm["calls"] == 1 and arm["tokens"] == md["tokens"]


def test_an_estimated_budget_stops_a_run_like_a_reported_one(lab, unreported):
    long = agent_json("x " * 400)  # about 200 estimated output tokens per call
    orch = lab.orchestrator(lambda spec, req: long)
    orch.plan(lab.config(arms=["debate"], budgets={"max_total_tokens_per_run": 300, "transport_backoff_s": 0.0}),
              lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["stop_reason"].startswith("budget:output_tokens"), run["stop_reason"]


def test_a_prompt_over_the_models_window_fails_before_it_is_sent(lab):
    for spec in lab.registry.populations["frontier"]:
        spec.context_length = 50  # tokens: far smaller than any task's prompt
    orch = lab.orchestrator(lambda spec, req: agent_json("4"))
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run, replies = _replies(lab)
    assert run["status"] == "failed" and replies == []
    failed = [e for e in lab.db.list_events(run_id=run["run_id"]) if e["event_type"] == "run_failed"]
    assert failed


def test_no_output_budget_sends_each_agents_own_maximum(lab):
    seen = []

    def responder(spec, req):
        seen.append(req.max_output_tokens)
        return agent_json("4")

    for spec in lab.registry.populations["frontier"]:
        spec.max_output_tokens = 4321
    orch = lab.orchestrator(responder)
    orch.plan(lab.config(arms=["solo"], budgets={"max_output_tokens_per_agent_round": None,
                                                 "max_total_tokens_per_run": None, "transport_backoff_s": 0.0}),
              lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    assert lab.db.list_runs()[0]["status"] == "completed" and seen == [4321]


def test_no_output_budget_is_refused_when_an_api_agent_has_no_maximum(lab):
    for spec in lab.registry.populations["frontier"]:
        spec.provider, spec.max_output_tokens = "anthropic", None
    orch = lab.orchestrator(lambda spec, req: agent_json("4"))
    with pytest.raises(ValueError, match="no max_output_tokens"):
        orch.plan(lab.config(arms=["solo"], budgets={"max_output_tokens_per_agent_round": None}), lab.bank,
                  task_ids=["tech-01"])
    assert lab.db.list_experiments() == []
