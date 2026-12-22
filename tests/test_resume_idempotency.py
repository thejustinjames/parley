import asyncio

from parley.models import AdapterError

from .conftest import agent_json


class Crash(Exception):
    pass


def test_interrupted_run_resumes_without_repeating_calls(lab):
    calls = {"n": 0, "crash_at": 7}

    def flaky(spec, req):
        calls["n"] += 1
        if calls["n"] == calls["crash_at"]:
            raise Crash("worker killed mid-run")
        return agent_json(f"{spec.agent_id}-answer")

    orch = lab.orchestrator(flaky)
    orch.plan(lab.config(arms=["debate"], rounds_max=2), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "failed"
    replies_before = [e for e in lab.db.list_events(run_id=run["run_id"]) if e["event_type"] == "model_reply"]
    # Every call that returned is stored; the crashed one is not.
    assert len(replies_before) == calls["n"] - 1
    last_seq = max(e["seq"] for e in lab.db.list_events(run_id=run["run_id"]))
    failed = [e for e in lab.db.list_events(run_id=run["run_id"]) if e["event_type"] == "run_failed"]
    assert failed and failed[0]["seq"] == last_seq, "nothing may be written after the failure"

    # Operator requeues; the run resumes from its events.
    calls["crash_at"] = -1
    assert lab.db.requeue_run(run["run_id"])
    n_before = calls["n"]
    asyncio.run(orch.work(lab.bank))
    run = lab.db.get_run(run["run_id"])
    assert run["status"] == "completed"
    events = lab.db.list_events(run_id=run["run_id"])
    step_keys = [e["step_key"] for e in events if e["step_key"]]
    assert len(step_keys) == len(set(step_keys)), "duplicate step events after resume"
    replies = [e for e in events if e["event_type"] == "model_reply"]
    # Calls made after resume = total replies minus those already stored.
    assert calls["n"] - n_before == len(replies) - len(replies_before)
    seqs = [e["seq"] for e in events]
    assert seqs == list(range(1, len(seqs) + 1))


def test_completed_run_is_not_reexecuted(lab):
    calls = {"n": 0}

    def counting(spec, req):
        calls["n"] += 1
        return agent_json("x")

    orch = lab.orchestrator(counting)
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    n = calls["n"]
    run = lab.db.list_runs()[0]
    asyncio.run(orch.execute(run["run_id"], lab.bank))  # e.g. a duplicate delivery
    assert calls["n"] == n


def test_planning_twice_creates_no_duplicates(lab):
    orch = lab.orchestrator()
    a = orch.plan(lab.config(arms=["solo", "debate"]), lab.bank)
    b = orch.plan(lab.config(arms=["solo", "debate"]), lab.bank)
    assert a["runs_created"] == 2 * 21 and b["runs_created"] == 0


def test_parse_failure_is_logged_and_retried(lab):
    seen = {}

    def sloppy(spec, req):
        seen[spec.agent_id] = seen.get(spec.agent_id, 0) + 1
        return "not json" if seen[spec.agent_id] == 1 else agent_json("4")

    orch = lab.orchestrator(sloppy)
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    types = [e["event_type"] for e in lab.db.list_events(run_id=run["run_id"])]
    assert "parse_failure" in types
    assert run["status"] == "completed"


def test_persistent_garbage_is_recorded_as_invalid_not_success(lab):
    orch = lab.orchestrator(lambda spec, req: "still not json")
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    scores = {s["metric"]: s["value"] for s in lab.db.list_scores(run_id=run["run_id"]) if s["submission"] == "final"}
    assert scores["invalid_output"] == 1.0 and scores["accuracy"] == 0.0


def test_model_substitution_fails_the_run(lab):
    from parley.adapters.mock import MockAdapter

    orch = lab.orchestrator(lambda spec, req: agent_json("4"))
    original = MockAdapter.generate

    async def swapped(self, request):
        reply = await original(self, request)
        reply.actual_model_id = "some-other-model"
        return reply

    MockAdapter.generate = swapped
    try:
        orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
        asyncio.run(orch.work(lab.bank))
    finally:
        MockAdapter.generate = original
    run = lab.db.list_runs()[0]
    assert run["status"] == "failed" and "mismatch" in run["stop_reason"]


def test_non_retryable_transport_error_fails_without_fallback(lab):
    def broken(spec, req):
        raise AdapterError("HTTP 400: bad request", retryable=False, status=400)

    orch = lab.orchestrator(broken)
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "failed"
    types = [e["event_type"] for e in lab.db.list_events(run_id=run["run_id"])]
    assert "transport_error" in types and "model_reply" not in types


def test_budget_stop_is_recorded(lab):
    orch = lab.orchestrator(lambda spec, req: agent_json("x" * 4000))
    orch.plan(lab.config(arms=["debate"], budgets={"max_total_tokens_per_run": 2000, "transport_backoff_s": 0}),
              lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["stop_reason"].startswith("budget:output_tokens")
