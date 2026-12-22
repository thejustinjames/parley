# Protocol v0.1: how the code implements it

The protocol asks whether distinct models, talking through explicit messages and a versioned
shared memory, improve over repeated sessions without any change to their weights, and
separates the contributions of debate, memory and plain extra sampling. Its parts are listed
below with where each lives in the code, followed by the decisions the implementation made
where the protocol left a choice open.

## Section map

| Protocol | Where it lives |
|---|---|
| 1. Research question, null results valid | `analysis.py` reports nulls and failures; the console's results page carries the caveat |
| 2. Two populations | `config/models*.yaml` (`populations.frontier`, `populations.local`) |
| 3. Arms A to F | `models.Arm`; `orchestrator.Orchestrator.plan` creates one run per population × arm × task × replicate |
| 3. Equal budgets | `config.Budgets`, enforced in `_RunContext.check_budget`; tokens and cost per run in the report |
| 4. Canonical record | `sources.py` (hash original bytes, opt-in line-ending normalisation stored separately) |
| 4. Agent messages | `events.py`, event types `agent_message`, `model_reply`, `context_snapshot` |
| 4. Derived memory | `memory.py`, table `memory_items`, lineage to event ids |
| 4. Trust model | `prompts.quarantine`, `context_builder` namespace checks |
| 4. Append-only events | `migrations/001_initial.sql` (grants and triggers), `storage/objects.py` (write-once) |
| 5. Dialogue phases 0 to 6 | `orchestrator._RunContext.go`, `_debate`, `_synthesis`, `_evaluate`, `_memory_write` |
| 5. Output contract | `models.AgentOutput`, `parse_agent_output`, retry policy in `config.ParsePolicy` |
| 6. Gateway contract | `models.ModelRequest`, `ModelReply`, `ModelAdapter`; `adapters/` |
| 7. Database | `migrations/001_initial.sql`, `storage/db.py` |
| 8. Handover packet | `memory.build_handover` (modes `full`, `summary`, `none`) |
| 9. Evaluation | `evaluator.py`, `analysis.py` |
| 9. Pilot acceptance criteria | see below |
| 12. Operations and security | `docs/threat-model.md` |

## Decisions the protocol left open

- **Token budget.** `max_total_tokens_per_run` counts output tokens, because the protocol
  equalises output budgets. Input is capped separately (`max_input_tokens_per_run`). The
  check runs before each call, so a run can overshoot by at most one call's output. A
  budget stop ends the run as `completed` with `stop_reason: budget:...`; the report
  counts these per arm.
- **Initial answer of a multi-agent arm.** For scoring "initial versus final", the initial
  answer of arms C to F is the majority vote of the independent phase-0 answers (tie broken
  by mean claim confidence). The same rule produces arm C's final answer.
- **Solo arms** use one named agent per population (`solo_agent`). To compare each model
  solo, run the solo arms once per agent as separate experiments.
- **Convergence stop.** A debate stops early when all answers are identical, or when no
  answer changed since the previous round. Both are logged as `convergence_stop`.
- **Phase 1 (exchange)** is not a model call: it is the anonymised presentation of peers'
  answers inside the critique context. The label map and speaker order are logged as an
  operator-visible `exchange` event.
- **Synthesiser rotation.** The synthesiser for a task is chosen by
  `(task index + replicate) mod agents`, so the role rotates across tasks and replicates.
- **Memory scope.** One scope per population, arm and replicate (`frontier/debate_memory/r2`).
  Timepoint-1 runs execute before timepoint-2 runs, so later tasks receive earlier memory.
- **Score feedback into memory** is off by default (`include_score_feedback: false`); with
  it on, memory items carry `verified` or `refuted`, which is a different condition and
  should be labelled as such.
- **Human facilitation** is a protocol extension. Facilitator notes enter every later
  context, labelled as human-written. Any run that received one is flagged and excluded
  from the primary analysis by default. Step-through mode (`pause_after_each_round`) and
  memory approval (`require_human_approval`) are opt-in per experiment.
- **Populations with a shared weight family.** Preflight warns when two agents in one
  population share a weight family: correlated errors make their agreement weaker evidence.
  Report such a population as a deviation and do not pool it with one whose families are
  distinct.
- **Withheld material (inquiry tasks).** A material marked `"reveal": "after_initial"` is
  kept out of phase 0 and shown from the critique round on, so that each agent reads the source
  and forms its own view before seeing someone else's reading of it. Only the debate arms have a critique round, so
  planning these tasks in any other arm is refused.
- **Swarm arm, G (extension).** Not in the protocol. After the blind first
  answers a rotating coordinator splits the task into parts; the parts are worked in parallel in
  waves (each part by a different agent each wave, findings shared anonymised from the second
  wave); the coordinator synthesises. Same budgets and output contract as the other arms;
  estimands `swarm_vs_ensemble` (G − C) and `swarm_vs_debate` (G − D). Report it as an
  extension and keep it out of the protocol's own estimands. Details in `docs/swarm.md`.
- **Consultations (extension).** Questions from outside callers through the
  swarm tool are recorded as experiments of `kind: consultation`, are never scored or written to
  memory, and are kept out of study results.
- **Guardrail plugins (extension).** A run observer plugin
  may pause a run before a model call; a human resumes it, recorded as `observer_override`, and
  such a run counts as facilitated, so the primary analysis leaves it out by default.
- **Model substitution.** Provider fallbacks are never enabled. If a provider reports a
  model other than the pinned one, the run fails (`on_model_mismatch: fail`) or is flagged.
- **Sampling.** Temperature and seed are sent only where the provider accepts them, and the
  applied values (or `unsupported`) are stored on every reply.

## Pilot acceptance criteria (operational)

| Criterion | How to check |
|---|---|
| Run 20 tasks under all configured conditions | `parley plan` then `parley work`; the console's run matrix |
| Attribute every message to provider, model, version | each `model_reply` stores pinned and reported model ids, response id |
| Reproduce saved prompt envelopes | each `context_snapshot` stores the exact system prompt and messages with a hash |
| At least one blinded evaluation | the Judge page; programmatic scoring is blind by construction |
| Recover safely from interrupted runs | `tests/test_resume_idempotency.py`; stale runs are requeued and resume |
| Export a complete audit bundle | `parley export` and `parley verify-bundle` |

Meeting these is not evidence that multi-agent reasoning is better. A scientific success
criterion must be written down separately, before the confirmatory run.
