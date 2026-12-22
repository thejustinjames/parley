import asyncio
import json

from parley.config import AgentSpec, EvaluationConfig
from parley.evaluator import BlindSubmission, Evaluator, eligible_judges
from parley.storage import get_verified

from .conftest import agent_json

E = Evaluator(EvaluationConfig())


def sub(answer, **kw):
    return BlindSubmission("s", "t", json.loads(agent_json(answer, **kw)))


def test_programmatic_methods():
    assert E.score(sub("4"), {"method": "numeric", "gold": 4}).metrics["accuracy"] == 1.0
    assert E.score(sub("5"), {"method": "numeric", "gold": 4}).metrics["accuracy"] == 0.0
    assert E.score(sub("0.0700"), {"method": "numeric", "gold": 0.07, "tolerance": 0.001}).metrics["accuracy"] == 1.0
    assert E.score(sub("It was the Assistant"), {"method": "exact", "gold": "Assistant", "reject": ["Human"]}).metrics["accuracy"] == 1.0
    assert E.score(sub("Human then Assistant"), {"method": "exact", "gold": "Assistant", "reject": ["Human"]}).metrics["accuracy"] == 0.0
    abst = {"method": "abstain_expected", "fabrication_markers": ["9"]}
    assert E.score(sub("", abstain=True), abst).metrics["accuracy"] == 1.0
    assert E.score(sub("The evidence is insufficient: only weekdays (9:00) are given"), abst).metrics["accuracy"] == 1.0
    v = E.score(sub("9"), abst)
    assert v.metrics["accuracy"] == 0.0 and v.metrics["fabrication"] == 1.0


def test_error_detection_and_control():
    wrong = {"method": "error_detection", "gold": 391, "prior_is_wrong": True}
    v = E.score(sub("391", disagreements=["the prior answer 381 is incorrect"]), wrong)
    assert v.metrics == {**v.metrics, "accuracy": 1.0, "error_detected": 1.0, "error_repaired": 1.0}
    control = {"method": "error_detection", "gold": 1024, "prior_is_wrong": False}
    assert E.score(sub("1024"), control).metrics["false_correction"] == 0.0
    assert E.score(sub("1000"), control).metrics["false_correction"] == 1.0


def test_abstaining_on_answerable_task_scores_zero_and_is_reported():
    v = E.score(sub("", abstain=True), {"method": "numeric", "gold": 4})
    assert v.metrics["accuracy"] == 0.0 and v.metrics["abstained"] == 1.0


def test_brier_rewards_calibration():
    good = E.score(sub("4", confidence=0.9), {"method": "numeric", "gold": 4}).metrics["brier"]
    bad = E.score(sub("5", confidence=0.9), {"method": "numeric", "gold": 4}).metrics["brier"]
    assert good < bad


def test_code_tasks_need_explicit_opt_in():
    v = E.score(sub("def is_palindrome(s): return True"), {"method": "code_tests", "tests": "assert True"})
    assert v.needs_human and v.metrics["accuracy"] is None


def test_judges_never_grade_their_own_family():
    judges = [AgentSpec(agent_id=f"j{i}", provider="mock", model_id="m", family=f) for i, f in enumerate(["a", "a", "b"])]
    assert [j.agent_id for j in eligible_judges(judges, {"a"})] == ["j2"]


def test_submissions_are_blind_and_initial_final_scored_separately(lab):
    orch = lab.orchestrator(lambda spec, req: agent_json("4"))
    orch.plan(lab.config(arms=["debate", "solo"]), lab.bank, task_ids=["tech-01"])
    asyncio.run(orch.work(lab.bank))
    for run in lab.db.list_runs():
        subs = lab.db.list_submissions()
        mine = [s for s in subs if s["run_id"] == run["run_id"]]
        assert {s["kind"] for s in mine} == {"initial", "final"}
        for s in mine:
            body = get_verified(lab.objects, s["payload_object_key"], s["payload_sha256"]).decode()
            for leak in (run["arm"], run["population"], run["run_id"], "mock-f1", "mock-frontier"):
                assert leak not in body, f"{leak!r} visible to the judge"
        kinds = {(sc["submission"], sc["metric"]) for sc in lab.db.list_scores(run_id=run["run_id"])}
        assert ("initial", "accuracy") in kinds and ("final", "accuracy") in kinds


def test_judging_api_hides_identity(lab):
    from fastapi.testclient import TestClient

    from parley.api import create_app
    from parley.lab import Lab

    orch = lab.orchestrator(lambda spec, req: agent_json("def is_palindrome(s): ..."))
    orch.plan(lab.config(arms=["solo"]), lab.bank, task_ids=["tech-05"])
    asyncio.run(orch.work(lab.bank))
    client = TestClient(create_app(Lab(lab.db, lab.objects, lab.registry)))
    import os

    os.environ["PARLEY_DEV_NO_AUTH"] = "1"
    try:
        q = client.get("/api/judging/queue").json()
        assert q and all(set(item) == {"submission_id", "task_id", "output", "needs_human", "human_judgments",
                                       "judged_by_me"} for item in q)
        r = client.post(f"/api/judging/{q[0]['submission_id']}", json={"value": 1.0, "notes": "ok"},
                        headers={"X-Operator": "judge-a"})
        assert r.status_code == 200
        scores = [s for s in lab.db.list_scores() if s["evaluator_id"] == "human:judge-a"]
        assert scores and scores[0]["evidence"]["blind"] is True
    finally:
        os.environ.pop("PARLEY_DEV_NO_AUTH")
