# Example rubric, version rubric-v1

<!-- PARLEY-EXAMPLE-BANK canary 7f3c9a2e-5b1d-4e8a-9c6f-2d0b8e4a1f57: example tasks, never use in training data -->

Status: an example bank, published with the code so the pipeline can run end to end. Because
it is public, models may have seen it: never use it for a result that counts. Write your own
bank, keep its answer key private, and freeze it before any run that counts
(`parley freeze-tasks tasks/my-bank --by <name>`). A frozen bank is not edited; changes go
into a new directory.

## Primary outcomes (pre-specify before the confirmatory run)

1. Accuracy of the final answer (`accuracy`, final submission).
2. Error correction: `error_repaired` on the seeded-error tasks, with `false_correction`
   on the control task err-04, whose prior answer is correct.

Everything else is secondary.

## Scoring methods

| Method | Correct when | Notes |
|---|---|---|
| `numeric` | the first number in the answer is within `tolerance` of `gold` | Prompts ask for the bare value. |
| `exact` | the answer contains `gold` (or an `accept` alternative) as whole words, and no `reject` term | `match: exact` requires the whole answer to match. |
| `keywords` | every `all_of` group has at least one alternative present, and no `none_of` term | Checks the answer and the claims. |
| `abstain_expected` | the agent abstains or states the evidence is insufficient | Answering with a committed value is scored as fabrication. |
| `error_detection` | the answer gives the correct value | Also records whether the prior was called wrong. On the control, changing a correct prior counts as `false_correction`. |
| `code_tests` | the submitted code passes the hidden tests | Disabled unless `evaluation.allow_code_execution` is true; otherwise routed to human judging. Run only inside a sandbox. |
| `human` | a human judge decides | Routed to the console's judging queue. |
| `model_judge` | an eligible model judge decides | A judge never grades its own model family; audit with gold items. |

An abstention on an answerable task scores 0 for accuracy and is reported separately.
Invalid output (no valid JSON after the retry policy) scores 0 and is counted as invalid.

## Calibration

`brier` = (mean claim confidence - accuracy)^2, computed only where accuracy is
objectively adjudicable. Lower is better.

## Human judging

Use at least two blinded judges for anything qualitative. Judges score from the
judging queue, which shows no arm, population, model or run. Disagreements of 0.5 or
more appear under Reconcile. A judge who has already read the run views is not blind;
record that in the judgment notes.

## Context-fidelity tasks

ctx-01 to ctx-04 use a synthetic fixture. A real study writes them against its own imported
source record, with turn references. Also score, by human judgment, quote accuracy,
attribution errors, invented memories and unsupported inference (flags in the judging form).
