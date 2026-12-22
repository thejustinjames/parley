"""Regression tests for the defects found in the December 2026 review."""

from __future__ import annotations

import asyncio
import json

import pytest

from parley.adapters.mock import MockAdapter
from parley.api import judge_view
from parley.config import EvaluationConfig
from parley.evaluator import BlindSubmission, Evaluator
from parley.exports import build_bundle
from parley.orchestrator import approve_memory_candidate
from parley.tasks import TaskBank, TaskBankError, freeze_task_bank

from .conftest import agent_json


class SwappedModel(MockAdapter):
    """A server that answers with a model other than the one pinned."""

    swap = True

    async def generate(self, request):
        reply = await super().generate(request)
        if SwappedModel.swap:
            reply.actual_model_id = "some-other-model"
        return reply


def test_a_requeued_mismatch_does_not_complete_on_the_other_models_answer(lab):
    orch = lab.orchestrator(lambda s, r: agent_json("4"), adapter_factory=lambda spec, ep=None: SwappedModel(spec))
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.list_runs()[0]
    assert run["status"] == "failed" and "mismatch" in run["stop_reason"]
    # Requeued: the stored reply is the substituted model's, and must fail again, not be scored.
    assert lab.db.requeue_run(run["run_id"])
    asyncio.run(orch.work(lab.bank))
    run = lab.db.get_run(run["run_id"])
    assert run["status"] == "failed"
    assert not lab.db.list_scores(run_id=run["run_id"])


def test_only_failed_runs_can_be_requeued(lab):
    orch = lab.orchestrator(lambda s, r: agent_json("4"))
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    run = lab.db.claim_next_run("w")
    assert not lab.db.requeue_run(run["run_id"]), "a running run would get a second executor"


def test_timepoint_two_waits_for_approved_memory(lab):
    orch = lab.orchestrator(lambda s, r: agent_json("4"))
    cfg = lab.config(arms=["solo_memory"], memory={"require_human_approval": True})
    orch.plan(cfg, lab.bank, task_ids=["tech-01", "tech-04"])
    asyncio.run(orch.work(lab.bank))
    by_task = {r["task_id"]: r for r in lab.db.list_runs()}
    assert by_task["tech-01"]["status"] == "completed"
    assert by_task["tech-04"]["status"] == "queued", "t2 must not start before t1's memory is approved"
    approve_memory_candidate(lab.db, lab.objects, by_task["tech-01"]["run_id"], "tester")
    asyncio.run(orch.work(lab.bank))
    t2 = lab.db.get_run(by_task["tech-04"]["run_id"])
    assert t2["status"] == "completed"
    handover = [e for e in lab.db.list_events(run_id=t2["run_id"]) if e["event_type"] == "memory_handover"]
    assert handover


def test_code_tests_scores_a_correct_solution(lab):
    ev = Evaluator(EvaluationConfig(allow_code_execution=True))
    sub = BlindSubmission("s", "t", {"answer": "def add(a, b):\n    return a + b\n"})
    assert ev.score(sub, {"method": "code_tests", "tests": "assert add(2, 3) == 5\n"}).metrics["accuracy"] == 1.0
    wrong = BlindSubmission("s", "t", {"answer": "def add(a, b):\n    return a - b\n"})
    assert ev.score(wrong, {"method": "code_tests", "tests": "assert add(2, 3) == 5\n"}).metrics["accuracy"] == 0.0


def test_a_material_outside_materials_is_refused(lab, tmp_path):
    bank_dir = lab.bank_dir
    lines = (bank_dir / "tasks.jsonl").read_text().splitlines()
    first = json.loads(lines[0])
    first["materials"] = [{"label": "key", "path": "answer_key.jsonl"}]
    lines[0] = json.dumps(first)
    (bank_dir / "tasks.jsonl").write_text("\n".join(lines) + "\n")
    (bank_dir / "freeze.json").unlink()
    with pytest.raises(TaskBankError):
        freeze_task_bank(bank_dir, frozen_by="tests")
    bank = TaskBank(bank_dir, require_frozen=False)
    with pytest.raises(TaskBankError):
        bank.material_text({"path": "answer_key.jsonl"})


def test_judge_view_hides_vote_counts_and_pooled_duplicates():
    out = judge_view({"answer": "x", "disagreements": ["minority answer (1/3): y"],
                      "claims": [{"claim": "A", "confidence": 0.5}, {"claim": "a ", "confidence": 0.6}]})
    assert out["disagreements"] == ["dissent: y"]
    assert len(out["claims"]) == 1


def test_a_non_private_bundle_carries_no_blind_ids(lab, tmp_path):
    orch = lab.orchestrator(lambda s, r: agent_json("4"))
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    import io
    import tarfile

    data = build_bundle(lab.db, lab.objects, "test-exp", include_private=False)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member = next(m for m in tar.getmembers() if m.name.endswith("scores.jsonl"))
        text = tar.extractfile(member).read().decode()
    assert "submission_id" not in text
