"""Arm G, the swarm: decomposition, parallel work in waves, synthesis."""

from __future__ import annotations

import asyncio
import json

from parley.models import Arm

from .conftest import agent_json


def swarm_responder(seen: list):
    def respond(spec, req):
        phase = req.metadata.get("phase")
        seen.append((phase, spec.agent_id, req.messages[-1]["content"]))
        if phase == "decomposition":
            return json.dumps({"subtasks": [{"question": "What does y += [4] do to x?", "rationale": "aliasing"},
                                            {"question": "What is len of the list after?", "rationale": "count"}],
                               "notes": ""})
        return agent_json("4")
    return respond


def test_swarm_runs_plan_waves_and_synthesis(lab):
    seen: list = []
    orch = lab.orchestrator(swarm_responder(seen))
    orch.plan(lab.config(arms=["swarm"], rounds_max=3), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "completed", run["stop_reason"]
    events = lab.db.list_events(run_id=run["run_id"])
    kinds = [e["event_type"] for e in events]
    assert "swarm_role" in kinds and "swarm_assignment" in kinds and "wave_complete" in kinds
    # Wave 2 repeats wave 1's findings, so the swarm stops there rather than running a third wave.
    assert kinds.count("wave_complete") == 2 and "convergence_stop" in kinds
    phases = [p for p, _, _ in seen]
    assert phases.count("decomposition") == 1 and phases.count("synthesis") == 1
    assert phases.count("work") == 4  # two parts, two waves
    # A worker sees its own part; in wave 2 it sees the findings on every part.
    work_prompts = [c for p, _, c in seen if p == "work"]
    assert all("Your part: Part" in c for c in work_prompts)
    assert any("Findings on the parts of the task" in c for c in work_prompts[2:])
    assert not any("Findings on the parts of the task" in c for c in work_prompts[:2])
    # Each part goes to a different agent in the second wave.
    assigns = [e for e in events if e["event_type"] == "swarm_assignment"]
    assert len(assigns) == 2
    assert lab.db.list_scores(run_id=run["run_id"])


def test_an_unusable_plan_falls_back_to_the_whole_task(lab):
    def bad_plan(spec, req):
        return "not json" if req.metadata.get("phase") == "decomposition" else agent_json("4")
    orch = lab.orchestrator(bad_plan)
    orch.plan(lab.config(arms=["swarm"], rounds_max=1), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "completed"
    assert any(e["event_type"] == "swarm_plan_failed" for e in lab.db.list_events(run_id=run["run_id"]))


def test_swarm_is_multi_agent_and_has_rounds():
    assert Arm.SWARM.multi_agent and Arm.SWARM.rounds and not Arm.SWARM.debate and not Arm.SWARM.memory
