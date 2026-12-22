import asyncio
import json

from parley.events import EventLog
from parley.memory import load_items
from parley.orchestrator import approve_memory_candidate

from .conftest import agent_json


def answer_all(spec, req):
    return agent_json(f"answer from {spec.agent_id}")


def test_memory_is_written_after_scoring_with_lineage(lab):
    orch = lab.orchestrator(answer_all)
    orch.plan(lab.config(arms=["solo_memory"]), lab.bank, task_ids=["tech-01", "tech-04"])
    asyncio.run(orch.work(lab.bank))
    runs = lab.db.list_runs()
    exp_id = runs[0]["experiment_id"]
    items = load_items(lab.db, lab.objects, exp_id, "frontier/solo_memory/r1")
    assert [r["memory_version"] for r, _ in items] == [1, 2]
    for row, content in items:
        assert content["lineage_event_ids"]
        assert row["verification_state"] == "unverified"  # no score feedback by default
        for ev_id in content["lineage_event_ids"]:
            assert lab.db.get_event(ev_id)
    # Memory write follows evaluation in the event order.
    events = lab.db.list_events(run_id=runs[0]["run_id"])
    order = [e["event_type"] for e in events]
    assert order.index("memory_written") > order.index("evaluation_mapping")


def test_timepoint_two_sees_timepoint_one_memory(lab):
    orch = lab.orchestrator(answer_all)
    orch.plan(lab.config(arms=["solo_memory"]), lab.bank, task_ids=["tech-01", "tech-04"])  # t1, t2
    asyncio.run(orch.work(lab.bank))
    t2 = [r for r in lab.db.list_runs() if r["task_id"] == "tech-04"][0]
    exp = lab.db.get_experiment(t2["experiment_id"])
    h = EventLog(lab.db, lab.objects, exp["slug"]).by_step(t2["run_id"], "memory:handover")
    assert h.payload["memory_ids"], "the later task should receive the earlier task's memory"


def test_scopes_do_not_leak_between_arms_or_replicates(lab):
    orch = lab.orchestrator(answer_all)
    orch.plan(lab.config(arms=["solo_memory", "debate_memory"], replicates=2), lab.bank, task_ids=["tech-01", "tech-04"])
    asyncio.run(orch.work(lab.bank))
    for run in lab.db.list_runs():
        exp = lab.db.get_experiment(run["experiment_id"])
        h = EventLog(lab.db, lab.objects, exp["slug"]).by_step(run["run_id"], "memory:handover")
        for mid in h.payload["memory_ids"]:
            row = lab.db.query_one("SELECT scope FROM memory_items WHERE memory_id = ?", (mid,))
            assert row["scope"] == run["memory_scope"]


def test_memory_contains_no_gold_or_evaluator_rationale(lab):
    orch = lab.orchestrator(answer_all)
    orch.plan(lab.config(arms=["solo_memory"]), lab.bank, task_ids=["err-01", "cal-03"])
    asyncio.run(orch.work(lab.bank))
    exp_id = lab.db.list_runs()[0]["experiment_id"]
    for _, content in load_items(lab.db, lab.objects, exp_id, "frontier/solo_memory/r1"):
        text = json.dumps(content)
        assert "399" not in text and "31700" not in text and "accuracy" not in text and "gold" not in text


def test_non_memory_arms_get_no_handover(lab):
    orch = lab.orchestrator(answer_all)
    orch.plan(lab.config(arms=["solo", "debate", "ensemble"]), lab.bank, task_ids=["tech-01", "tech-04"])
    asyncio.run(orch.work(lab.bank))
    for run in lab.db.list_runs():
        types = {e["event_type"] for e in lab.db.list_events(run_id=run["run_id"])}
        assert "memory_handover" not in types and "memory_written" not in types


def test_human_approval_gate_and_reset(lab):
    orch = lab.orchestrator(answer_all)
    orch.plan(lab.config(arms=["solo_memory"], memory={"require_human_approval": True}), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert not lab.db.list_memory(run["experiment_id"], run["memory_scope"])
    res = approve_memory_candidate(lab.db, lab.objects, run["run_id"], "facilitator", "verified")
    assert res["memory_version"] == 1
    assert len(lab.db.list_memory(run["experiment_id"], run["memory_scope"])) == 1
    lab.db.reset_memory(run["experiment_id"], run["memory_scope"], "contaminated by a test", "facilitator")
    assert lab.db.list_memory(run["experiment_id"], run["memory_scope"]) == []
    # Reset hides, it does not delete.
    assert lab.db.query("SELECT * FROM memory_items")
