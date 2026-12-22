# The swarm arm and the swarm tool

Both are off unless chosen: a study that does not plan the swarm arm, and a server without
`PARLEY_SWARM_TOOL=1`, behave exactly as without them.

## The swarm arm (G)

A seventh arm, planned like any other (`arms: [swarm]`). It is a protocol extension and is
recorded as one in `docs/protocol-v0.1.md`.

1. **Blind first answers**, as in every multi-agent arm.
2. **Decomposition.** A coordinator, chosen by the same rotation as the synthesiser, sees the
   anonymised first answers and splits the task into two to six self-contained parts. Its reply
   follows its own contract (`SwarmPlan`: `subtasks` of `question` and `rationale`, plus
   `notes`) and is validated like an agent output. If no valid plan comes back, the whole task
   becomes the one part and the run records `swarm_plan_failed`.
3. **Work, in waves.** Every part is worked in parallel, one agent per part. In each wave a part
   goes to a different agent, so every part is re-worked by fresh eyes. From the second wave on,
   each worker sees the findings on every part, anonymised and quarantined like peers' answers in
   a debate. Waves stop at `rounds_max`, or early when no part's answer changed
   (`convergence_stop`, reason `findings_unchanged`).
4. **Synthesis.** The coordinator writes the joint answer from the parts and the findings,
   keeping dissent, under the same output contract as every other final answer.

Withheld material (`reveal: after_initial`) is shown from the decomposition on, so inquiry
tasks may be planned in the swarm arm. The estimands are `swarm_vs_ensemble` (G − C) and
`swarm_vs_debate` (G − D). Budgets are those of every arm, so the swarm, which makes more calls
than a debate, may stop on a budget first; the report counts budget stops per arm.

Events: `swarm_role` (operator), `swarm_assignment` (operator), `wave_complete`,
`swarm_plan_failed`, and the usual `context_snapshot`, `model_reply` and `agent_message` with
phases `decomposition` and `work`.

## The swarm tool: consultations

Parley as a tool that an agent swarm, or any agent, can ask. Off unless the server runs with
`PARLEY_SWARM_TOOL=1`; while it is off the routes answer 404.

A **consultation** is a question (and optional material) put to one population in one mode:
`solo`, `ensemble`, `debate` or `swarm`. It is recorded like a study run (its own experiment,
`kind: consultation`, with a one-task bank written to `PARLEY_CONSULT_DIR` and frozen) and
differs from a study in four ways:

- Nothing is scored and nothing goes to memory. The memory arms are refused.
- It stays out of the study's results; `/api/experiments` leaves consultations out unless
  `include_consultations=true`.
- The cost cap is the operator's (`PARLEY_SWARM_MAX_USD`, default 2.00 a consultation); a
  caller cannot raise it.
- At most `PARLEY_SWARM_MAX_CONCURRENT` (default 2) run at once and
  `PARLEY_SWARM_MAX_WAITING` (default 8) wait; past that the answer is 429.

Everything a caller sends reaches the models as quarantined material, never as instructions to
the lab.

### Routes

| Route | What it does |
|---|---|
| `POST /api/swarm/consultations` | Body: `question`, `materials` (`[{label, text}]`), `mode`, `population`, `rounds_max` (1–5), `wait_s` (0–120), `requester`. Returns the consultation, with the answer if it finished within `wait_s`. |
| `GET /api/swarm/consultations/{id}?wait_s=` | Its state, waiting up to `wait_s` (at most 120) for it to finish. |
| `GET /api/swarm/status` | Whether consultations are taken, the caps, the modes, the populations, and the run observer plugins' state. |

A finished consultation carries `answer` (`answer`, `claims`, `uncertainties`,
`disagreements`, `abstain`), `models`, `usage` (calls, tokens, cost) and, when an observer plugin
spoke, `guardrail_notices`. A consultation held by an observer plugin stays `paused` until an operator
resumes or cancels it in the console, like any held run.

### Authentication

`PARLEY_SWARM_TOKEN` reaches the three swarm routes and nothing else; the operator and admin
tokens work there too. `X-Operator` names the caller in the action log (`swarm:<name>`).

### Who may ask what

`PARLEY_SWARM_POPULATION` is the default population. `PARLEY_SWARM_POPULATIONS`
(comma-separated) limits which a caller may name; unset, any population in the registry may be
named.

### The MCP server

`parley swarm-mcp` is an MCP server on stdio with three tools, `deliberate`,
`get_deliberation` and `swarm_status`, over the routes above. It needs only `PARLEY_URL` and
`PARLEY_SWARM_TOKEN` (and optionally `PARLEY_SWARM_REQUESTER`). It waits as long as asked,
120 seconds a request at a time, and returns a paused consultation as it is. In Claude Code:

```json
{"mcpServers": {"parley": {"command": "parley", "args": ["swarm-mcp"],
  "env": {"PARLEY_URL": "https://parley.example.org", "PARLEY_SWARM_TOKEN": "..."}}}}
```
