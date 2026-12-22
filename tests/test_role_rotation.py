import asyncio

from parley.events import EventLog

from .conftest import agent_json

ANSWERS = {"mock-f1": "one", "mock-f2": "two", "mock-f3": "three"}


def stubborn(spec, req):
    # Everyone keeps a different answer, so debates run all rounds.
    return agent_json(ANSWERS[spec.agent_id])


def _events(lab, run, etype):
    exp = lab.db.get_experiment(run["experiment_id"])
    return EventLog(lab.db, lab.objects, exp["slug"]).list(run["run_id"], event_type=etype)


def test_speaker_order_and_labels_are_randomised_but_reproducible(lab):
    orch = lab.orchestrator(stubborn)
    orch.plan(lab.config(arms=["debate"], rounds_max=3), lab.bank,
              task_ids=["tech-01", "tech-02", "tech-03", "cal-01"])
    asyncio.run(orch.work(lab.bank))
    orders, label_maps = set(), set()
    for run in lab.db.list_runs():
        for ex in _events(lab, run, "exchange"):
            orders.add(tuple(ex.payload["speaker_order"]))
            label_maps.add(tuple(sorted(ex.payload["labels"].items())))
    assert len(orders) > 1, "speaker order never changed"
    assert len(label_maps) > 1, "anonymous labels never changed"

    # Same seed, same task: identical schedule.
    run = lab.db.list_runs()[0]
    from parley.orchestrator import _RunContext  # noqa: PLC0415

    exp = lab.db.get_experiment(run["experiment_id"])
    from parley.config import ExperimentConfig  # noqa: PLC0415

    cfg = ExperimentConfig.model_validate(run["config"]["experiment"])
    log = EventLog(lab.db, lab.objects, exp["slug"])
    a = _RunContext(orch, run, exp, cfg, lab.bank, log)._labels(1)
    b = _RunContext(orch, run, exp, cfg, lab.bank, log)._labels(1)
    assert [x.agent_id for x in a[0]] == [x.agent_id for x in b[0]] and a[1] == b[1]


def test_synthesiser_rotates_across_tasks(lab):
    orch = lab.orchestrator(stubborn)
    orch.plan(lab.config(arms=["debate"], rounds_max=1), lab.bank,
              task_ids=["tech-01", "tech-02", "tech-03"])
    asyncio.run(orch.work(lab.bank))
    synths = {_events(lab, r, "synthesis_role")[0].payload["synthesiser"] for r in lab.db.list_runs()}
    assert len(synths) == 3


def test_dissent_survives_synthesis(lab):
    orch = lab.orchestrator(stubborn)
    orch.plan(lab.config(arms=["ensemble"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    final = _events(lab, run, "final_answer")[0].payload["final"]
    assert len(final["disagreements"]) == 2, "minority answers must be kept in the register"


def test_every_arm_runs_with_two_agents(lab):
    # A two-agent population, one fewer than the protocol's three.
    from .conftest import agent_json

    lab.registry.populations["frontier"] = lab.registry.populations["frontier"][:2]
    ids = [a.agent_id for a in lab.registry.populations["frontier"]]
    orch = lab.orchestrator(lambda spec, req: agent_json(f"{spec.agent_id}-{req.metadata.get('round')}"))
    arms = ["solo", "solo_memory", "ensemble", "debate", "debate_memory", "ensemble_memory"]
    orch.plan(lab.config(arms=arms), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    runs = lab.db.list_runs()
    assert {r["arm"] for r in runs} == set(arms)
    assert all(r["status"] == "completed" for r in runs), [(r["arm"], r["status"]) for r in runs]
    for r in runs:
        assert {a["agent_id"] for a in r["config"]["agents"]} <= set(ids)
