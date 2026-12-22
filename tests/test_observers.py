"""Run observers: a plugin may hold a run for a human; it can never fail one."""

from __future__ import annotations

import asyncio

from parley.observers import Notice, load_observers

from .conftest import agent_json


class Recorder:
    """A toy observer: records what it is told and, if asked, holds every call."""

    name = "recorder"

    def __init__(self, hold: bool = False):
        self.hold, self.seen = hold, []

    async def run_started(self, run):
        self.seen.append(("start", run.arm))

    async def before_call(self, run, call):
        self.seen.append(("before", call.phase, len(call.context_sha256)))
        if self.hold:
            return [Notice(observer=self.name, kind="hold", summary="held by recorder")]
        return [Notice(observer=self.name, kind="notice", summary="seen")]

    async def after_call(self, run, call, reply):
        self.seen.append(("after", call.phase))

    async def run_ended(self, run, status, reason, usage):
        self.seen.append(("end", status))

    def status(self):
        return {"enabled": True}


class Exploding(Recorder):
    name = "exploding"

    async def run_started(self, run):
        raise RuntimeError("plugin bug")

    async def before_call(self, run, call):
        raise RuntimeError("plugin bug")

    async def after_call(self, run, call, reply):
        raise RuntimeError("plugin bug")

    async def run_ended(self, run, status, reason, usage):
        raise RuntimeError("plugin bug")


def test_an_observer_sees_metadata_and_its_notices_are_evidence(lab):
    rec = Recorder()
    orch = lab.orchestrator(lambda s, r: agent_json("4"), observers=[rec])
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "completed"
    assert rec.seen[0] == ("start", "solo") and rec.seen[-1] == ("end", "completed")
    assert ("before", "initial", 64) in rec.seen  # a hash of the context, never the text
    kinds = [e["event_type"] for e in lab.db.list_events(run_id=run["run_id"])]
    assert "observer_notice" in kinds


def test_a_broken_observer_cannot_fail_a_run(lab):
    orch = lab.orchestrator(lambda s, r: agent_json("4"), observers=[Exploding()])
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "completed"
    assert any(e["event_type"] == "observer_error" for e in lab.db.list_events(run_id=run["run_id"]))


def test_a_hold_pauses_the_run_and_a_resume_is_an_override(lab):
    calls = {"n": 0}

    def answer(spec, req):
        calls["n"] += 1
        return agent_json("4")

    orch = lab.orchestrator(answer, observers=[Recorder(hold=True)])
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "paused" and calls["n"] == 0, "a held call must not be made"
    kinds = [e["event_type"] for e in lab.db.list_events(run_id=run["run_id"])]
    assert "observer_hold" in kinds

    assert lab.db.transition_run(run["run_id"], "queued", from_statuses=("paused",))
    asyncio.run(orch.work(lab.bank))
    run = lab.db.get_run(run["run_id"])
    assert run["status"] == "completed" and calls["n"] >= 1
    assert "observer_override" in [e["event_type"] for e in lab.db.list_events(run_id=run["run_id"])]


def test_no_plugins_installed_means_no_observers(monkeypatch):
    monkeypatch.delenv("PARLEY_OBSERVERS", raising=False)
    assert load_observers() == []
    monkeypatch.setenv("PARLEY_OBSERVERS", "none")
    assert load_observers() == []
