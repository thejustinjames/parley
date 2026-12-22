import asyncio
import hashlib
import io
import json
import shutil
import tarfile

import pytest

from parley.analysis import bootstrap_ci, report
from parley.exports import build_bundle, verify_bundle
from parley.sources import import_source, split_turns
from parley.tasks import TaskBank, TaskBankError, freeze_task_bank

from .conftest import agent_json


def test_import_hashes_original_bytes_and_keeps_them(lab, tmp_path):
    p = tmp_path / "capsule.md"
    raw = b"Human: hello\r\nAssistant: hi\r\n"
    p.write_bytes(raw)
    row = import_source(lab.db, lab.objects, p, kind="transcript", normalise_line_endings=True)
    assert row["source_sha256"] == hashlib.sha256(raw).hexdigest()
    assert lab.objects.get(row["manifest"]["original_object_key"]) == raw
    assert row["normalisation"] == "line_endings_crlf_to_lf"
    assert lab.objects.get(row["object_key"]) == raw.replace(b"\r\n", b"\n")
    again = import_source(lab.db, lab.objects, p, kind="transcript", normalise_line_endings=True)
    assert again["source_sha256"] == row["source_sha256"]


def test_turn_spans_reproduce_the_text_exactly():
    text = "Preamble\nHuman: one\nmore\nAssistant: two\n"
    turns = split_turns(text)
    assert "".join(t["text"] for t in turns) == text
    assert [t["speaker"] for t in turns] == ["(preamble)", "Human", "Assistant"]


def test_frozen_bank_rejects_edits(lab):
    with open(lab.bank_dir / "answer_key.jsonl", "a") as fh:
        fh.write("\n")
    with pytest.raises(TaskBankError, match="changed since it was frozen"):
        TaskBank(lab.bank_dir)


def test_refreezing_a_changed_bank_is_refused(lab):
    (lab.bank_dir / "rubric.md").write_text("edited")
    with pytest.raises(TaskBankError, match="new version directory"):
        freeze_task_bank(lab.bank_dir, frozen_by="x")


def test_visible_tasks_cannot_carry_answers(lab, tmp_path):
    d = tmp_path / "bad"
    shutil.copytree(lab.bank_dir, d)
    (d / "freeze.json").unlink()
    (d / "tasks.jsonl").write_text(json.dumps({"task_id": "x", "category": "technical", "prompt": "p", "gold": 1}) + "\n")
    with pytest.raises(TaskBankError, match="non-visible fields"):
        TaskBank(d, require_frozen=False)


def test_audit_bundle_is_complete_and_verifiable(lab):
    orch = lab.orchestrator(lambda spec, req: agent_json("4"))
    orch.plan(lab.config(arms=["solo", "debate"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    data = build_bundle(lab.db, lab.objects, "test-exp")
    assert verify_bundle(data) == []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = {m.name.split("/", 1)[1] for m in tar.getmembers()}
        events = tar.extractfile("test-exp/events.jsonl").read().decode()
    assert {"MANIFEST.json", "runs.jsonl", "events.jsonl", "scores.jsonl"} <= names
    assert "evaluation_private" not in events  # private mapping left out by default
    private = build_bundle(lab.db, lab.objects, "test-exp", include_private=True)
    assert verify_bundle(private) == []


def test_report_pairs_by_task(lab):
    def by_arm(spec, req):
        return agent_json("4")  # tech-01 gold is 4

    orch = lab.orchestrator(by_arm)
    orch.plan(lab.config(arms=["solo", "solo_memory", "ensemble", "debate"]), lab.bank, task_ids=["tech-01", "tech-03"])
    asyncio.run(orch.work(lab.bank))
    exp = lab.db.get_experiment("test-exp")
    r = report(lab.db, exp["experiment_id"])
    names = {e["estimand"] for e in r["estimands"]}
    assert {"debate_effect_no_memory", "solo_memory_effect"} <= names
    debate = next(a for a in r["arms"] if a["arm"] == "debate")
    assert debate["tasks_scored"] == 2 and debate["final_mean"] == 0.5


def test_bootstrap_ci_is_seeded():
    diffs = [0.1, 0.0, 0.2, -0.1, 0.3]
    assert bootstrap_ci(diffs) == bootstrap_ci(diffs)
    assert bootstrap_ci([0.1]) is None
