# Evaluation rubric

The rubric that scores a run lives with its task bank (`tasks/<bank>/rubric.md`) and is
frozen with it. This page describes the scoring machinery that every bank uses.

## Submissions

Each run produces two blind submissions, `initial` and `final`, scored independently. A
submission holds only an opaque id, the task id and the agent output. The link back to
the run is stored in the `evaluation_private` namespace and in the `submissions` table,
which judge-facing endpoints never return.

## Metrics written per submission

| Metric | Meaning |
|---|---|
| `accuracy` | 1, 0, a fraction from a judge, or empty while awaiting judgment |
| `abstained` | 1 when the agent abstained |
| `brier` | squared error between mean claim confidence and accuracy |
| `error_detected`, `error_repaired` | seeded-error tasks |
| `false_correction` | control tasks whose prior answer was right |
| `fabrication` | committed to a value the evidence does not support |
| `invalid_output` | no valid output after the retry policy |
| `flag:<name>` | human-judge flags such as `flag:invented_quote` |

Scores are append-only. A later score for the same run, metric and submission (a human
re-score, say) supersedes earlier ones in the report; both stay in the record.

## Human judging

1. Open the Judge page. Choose "Needs a human" for routed items, or "Everything" to
   audit a sample of programmatic scores.
2. Score 0, ½ or 1, tick any flags, and write a reason.
3. Use two judges for anything qualitative. The Reconcile tab lists items where two
   judges differ by ½ or more; discuss, then each judge re-scores.
4. Reveal the reference answer only when the rubric needs it.

## Model judges

Set `evaluation.judge_ids` and use `method: model_judge` in the answer key. A judge is
never drawn from a family present in the answering population. Judges rotate by
replicate. Audit model-judged items against human judgments before relying on them.

## Estimands

| Estimand | Formula |
|---|---|
| Debate effect without memory | Score(D) − Score(C) |
| Memory effect with debate | Score(E) − Score(D) |
| Memory effect without debate | Score(F) − Score(C) |
| Solo memory effect | Score(B) − Score(A) |
| Local-versus-frontier uplift | [E(L) − C(L)] − [E(F) − C(F)] |

Differences are paired by task (replicates averaged within a task first) with a seeded
bootstrap 95% interval over tasks. The last row is an interaction contrast across
different model sets; read it cautiously.
