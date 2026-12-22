# Architecture

How the lab is built, what it guarantees, and how to change it without breaking those
guarantees. The console's `/help` page carries the same material for readers in a browser;
keep the two in step when either changes.

## The shape of it

```text
 People            Harness (this repository)                                 Models
 ─────────         ──────────────────────────────────────────────            ─────────────────────
 Console ───┐      ┌──────────────┐    ┌───────────────────────────┐   ┌──► Vendor APIs
 (browser,  ├────► │ API          │──► │ Orchestrator + worker     │───┤    Anthropic · OpenAI · Google
  phone)    │      │ FastAPI      │    │ phases · budgets · retries│   ├──► Your servers
 CLI ───────┘      │ auth, live,  │    │ context · prompts ·       │   │    llama.cpp · vLLM …
 parley …         │ settings,    │    │ preflight · limits        │   ├──► Sessions on the worker host
 scripts/          │ metrics      │    └──────┬─────────────┬──────┘   │    Claude Code · Codex
                   └──────┬───────┘           │             │          ├──► MCP servers
                          │            ┌──────▼─────┐ ┌─────▼──────┐   └──► Mock (demo, tests)
                          │            │ Evaluator  │ │ Memory     │
                          │            │ blind      │ │ gated      │
                          │            └──────┬─────┘ └─────┬──────┘
                          ▼                   ▼             ▼
                   ┌────────────────────────────────────────────────┐
                   │ Event log (PostgreSQL or SQLite), append-only    │
                   │ Objects (MinIO or files), write-once, by SHA-256 │
                   └────────────────────────────────────────────────┘
```

Every model call goes out from the orchestrator through an adapter, and every result comes
back as an event. Nothing talks to a model directly, agents to each other included: peers
see each other's answers only as anonymised, quarantined text that the orchestrator relays.

The harness is one Python package. The API and the console run in one process
(`parley serve`). Workers run there too (the console's **Run queued**) or in any other
process (`parley work`). They coordinate only through the database: a worker claims a
queued run atomically, executes it and writes events. The live map and the performance
page read the same events, so they show workers in other processes as well.

## Code map

| Module | Responsibility |
|---|---|
| `models.py` | Typed envelopes: `ModelRequest`, `ModelReply`, `ModelAdapter`, the strict output contract `AgentOutput` (`extra=forbid`), arms, phases, namespaces, actors, and `AdapterError` with its kinds. |
| `config.py` | The model registry (`EndpointSpec`, `AgentSpec`, `McpSpec`, populations, judges) and the experiment configuration (budgets, memory, facilitation, parse policy, evaluation), validated with Pydantic. |
| `orchestrator.py` | Planning runs; executing the protocol (initial answers, barrier, critique and revision rounds, synthesis or aggregation, evaluation, memory write); budgets, retries, the circuit breaker; storing harness contexts. |
| `context_builder.py`, `prompts.py` | Exactly what each model sees; namespace and phase rules; quarantine of untrusted text; versioned prompts. |
| `adapters/` | `anthropic`, `openai`, `gemini`, `local` (OpenAI-compatible HTTP, with TLS bundles), `harness` (Claude Code, Codex, MCP), `mock`; `base.build_adapter` picks one. |
| `limits.py` | Concurrency caps per endpoint and per model. |
| `preflight.py` | Is every pinned model being served now: model lists, a server's reported topology, a one-token probe, vendor model lookups, CLI logins, MCP tool lists and, for a queue gateway, its health: draining, the worker enabled, the model in its list, the project's prompt limit. |
| `events.py` | The append-only event log over the database and the object store. |
| `evaluator.py`, `analysis.py` | Blind scoring and judge eligibility; per-arm reports and the estimands. |
| `memory.py` | Handover packets and gated memory writes. |
| `metrics.py`, `live.py` | Operational metrics and the live topology, both derived from events; `live.py` also derives each agent's route (harness, gateway, transport, vendor) for the map's provider column. |
| `settings.py`, `secrets.py` | Versioned configuration files; the write-only key store. |
| `harnesses.py` | What each harness route is configured with and what it adds; captures and reads harness contexts. |
| `sources.py`, `tasks.py` | Canonical record import; task bank loading and freezing. |
| `exports.py` | Audit bundles and their verification. |
| `storage/` | `LabDB` (PostgreSQL or SQLite) and the object stores (MinIO or filesystem). |
| `lab.py`, `demo.py` | Wiring from the environment; the in-process worker; the offline demo. |
| `cli.py` | The `parley` command. |
| `api.py`, `web/` | The control plane and the console: plain HTML, CSS and JavaScript, no build step, no third-party code. |

## A run, step by step

1. **Plan.** One run per population × arm × task × replicate, with a deterministic id and
   the full resolved configuration (agents, endpoints, seed) stored on the row and hashed.
2. **Claim.** A worker moves the oldest queued run to running, earliest timepoint first, so
   memory written at timepoint 1 exists before timepoint 2 starts.
3. **Start.** `run_started` records what each endpoint was serving. Memory arms receive a
   `memory_handover` built from their own scope.
4. **Phase 0.** Each agent answers blind. The context builder refuses peer material in this
   phase. `barrier_initial` follows the last answer.
5. **Rounds** (debate arms). A shuffled speaker order and fresh anonymous labels per round
   (`exchange`); critiques; revisions; `round_complete`. The debate stops early when the
   answers are unanimous or unchanged (`convergence_stop`).
6. **Synthesis or aggregation.** A rotating synthesiser writes the joint answer and keeps
   the dissent; the ensemble arms take a majority vote (`ensemble_aggregate`).
7. **Evaluation.** Initial and final answers become blind submissions and are scored
   separately. The link back to the run is written only as an `evaluation_private` event.
8. **Memory.** Memory arms write a new memory version citing its source events
   (`memory_written`), or a `memory_candidate` that waits for a human's approval.

Every step has a step key, for example `r2:critique:l-bos-qwen:a0:reply`. Before acting, a
step looks for its own event and reuses it, so an interrupted run resumes without
repeating a model call that already returned.

Each agent call writes a `context_snapshot` (the exact system prompt and messages, hashed),
a `model_reply` per attempt (raw text, usage, latency, cost, sampling applied, the model the
server reported, the harness context's hash) and an `agent_message` with the validated
output, or with `invalid: true` after the parse-retry policy. Retries, outages, slow replies
and model mismatches are events too.

## Event types

| Group | Types |
|---|---|
| Lifecycle | `run_started`, `run_stopped`, `run_failed`, `round_complete`, `convergence_stop` |
| Model calls | `context_snapshot`, `model_reply`, `agent_message`, `parse_failure`, `transport_error`, `slow_inference`, `model_version_mismatch` |
| Protocol | `barrier_initial`, `exchange`, `synthesis_role`, `ensemble_aggregate`, `final_answer`, `swarm_role`, `swarm_assignment`, `wave_complete`, `swarm_plan_failed` |
| Plugins | `observer_notice`, `observer_hold`, `observer_override`, `observer_error` (all `operator`) |
| Evaluation (model judges) | `judge_verdict` (visibility `evaluation_private`) |
| Evaluation | `evaluation_mapping` (visibility `evaluation_private`) |
| Memory | `memory_handover`, `memory_written`, `memory_candidate`, `memory_approved` |
| People | `facilitator_message`, `facilitator_continue`, `awaiting_facilitator` |

Event visibility is `experiment`, `operator` or `evaluation_private`. Audit bundles leave
out the last unless an admin asks for it.

## Data model

| Table | Holds | Mutable |
|---|---|---|
| `experiments` | slug, protocol version, source and task-bank hashes, configuration | no |
| `source_objects` | imported files: hash, URI, normalisation, manifest | no |
| `runs` | one task under one arm: configuration, status (`queued`, `running`, `paused`, `completed`, `failed`, `cancelled`), worker, heartbeat | status fields only |
| `events` | every step: type, step key, phase, round, actor, lineage, visibility, payload key and hash | no |
| `scores` | metric values per submission, evaluator, rubric version | no; a re-score is a new row |
| `submissions` | blind submissions and their payloads | no |
| `memory_items`, `memory_resets` | versioned memory per scope, with lineage; resets | no |
| `annotations` | human notes and corrections, linked to their targets | no |
| `operator_actions` | every human action | no |

Payloads live in the object store under their content hashes. Harness contexts are stored
once each, at `harness/<sha256>.json`, and each `model_reply` names the one it ran under.

## Integrity and isolation rules

These are the properties the tests defend. A change that weakens one is a protocol change
and needs recording in [`protocol-v0.1.md`](protocol-v0.1.md).

- **Append-only.** In PostgreSQL the service role has INSERT and SELECT only on evidence
  tables, and triggers refuse UPDATE, DELETE and TRUNCATE. SQLite has equivalent triggers.
  Privacy deletion needs a separate admin login and is logged before it happens.
- **Write-once objects.** Writing an existing key with different bytes fails; every read
  checks the hash.
- **Namespaces.** Answering agents can only be given `canonical_source` and `agent_memory`
  material. Answer keys are refused by the task loader in the visible file and by the
  context builder anywhere.
- **Untrusted text.** Transcript, peer and human text is quarantined: links, URLs, markup
  and tool-call shapes are neutralised, override attempts are flagged, and the data is
  wrapped in delimiters that cannot be closed from inside.
- **Harness context is evidence.** What a harness added (Codex's base instructions and
  injected messages, Claude Code's start-up configuration, the exact command line) is
  stored by hash with every reply, so "what did this model see" includes the harness.
- **No substitution.** The reported model is checked on every reply. There is no fallback
  to another model or endpoint.
- **Keys.** Configurations name environment variables. Keys are never sent back by the API
  or written into events, configs or bundles.
- **Configuration is evidence.** Configuration files are created, never overwritten
  (opened with mode `"x"`). A planned experiment cannot be edited; a changed design is a
  new experiment.

## Harness routes

| Route | How it runs | What it adds, recorded per call |
|---|---|---|
| `claude-cli` | `claude -p --output-format stream-json --verbose --tools "" --strict-mcp-config --setting-sources "" --no-session-persistence --disable-slash-commands --system-prompt <ours>` | The start-up event: tools, MCP servers, skills, plugins and agents (all empty or inert); the invocation, with the system prompt reduced to its hash. |
| `codex-cli` | `codex exec --json --skip-git-repo-check --sandbox read-only -C <tmp> -m <model> -`, with an isolated `CODEX_HOME` (only `auth.json` and our `config.toml`) and an isolated `HOME`, so the operator's own skills and `AGENTS.md` stay out | Codex's base instructions, injected developer messages (bundled skills, multi-agent role, environment), its turn context and the model it actually used, read from its session record, which is then deleted. |
| `mcp` | MCP SDK over stdio or streamable HTTP; one named tool per call | The server's tool list and the tool's schema. |
| `mcp`, queue mode | Submit an answer job, poll its status, fetch the result, cancel it if the deadline passes; our system prompt goes inside the message; prompts over `max_prompt_chars` or `max_prompt_bytes` are refused before sending, never cut | Harness `mcp-queue:<worker>`, the gateway, the job id, the worker and project, and `model_reported` (no, when the result does not name the model); `fallback_model` is never sent and Claude Code aliases are refused as pins. |

`parley harnesses` and **Settings → Harnesses** show all of this. A harness route is a
different experimental condition from the same model over its API, so the example registry
keeps sessions in their own population.

## Endpoint hardening

Each endpoint has a concurrency limit, and each agent may have its own. Errors are
classified (`rate_limited`, `load_refused`, `unavailable`, `timeout`, `auth`,
`bad_request`, `other`). Retry-After is honoured; otherwise back-off is exponential with
jitter, capped at 60 seconds, and a server's memory-guard refusal (`load_refused`) waits at least
30 seconds. After `max_consecutive_failed_runs` transport failures the worker stops rather
than failing the whole queue. Replies slower than an agent's `min_tokens_per_s` raise
`slow_inference`.

Preflight runs before a worker starts and refuses to start it if a pinned model is not
being served. `--skip-preflight` exists for tests and the demo, not for real runs.

## Extending the lab

**A new model route.** Write a class in `adapters/` with `provider` and
`async generate(request) -> ModelReply`. Raise `AdapterError` with a kind so retries
behave. Report the model the server says answered in `actual_model_id`, and what you could
and could not control in `sampling_applied`. Wrap the call in `limits.endpoint_slot`. Add it
to the provider list in `config.AgentSpec` and to `adapters/base.build_adapter`, add a probe
in `preflight.py`, and test it against a fake server as `tests/test_lab_hardening.py` does.

**A new scoring method.** Add `_m_<name>` to `Evaluator`, returning a `Verdict`. Name it in
the answer key's `method` and describe it in the bank's rubric before freezing.

**A new arm.** Add it to `models.Arm` with its properties, handle it in `_RunContext.go`,
add its estimand to `analysis.ESTIMANDS`, and give it a letter and name in `web/app.js`. A
new arm is a protocol change: record it in `docs/protocol-v0.1.md`.

**A new run observer.** Implement `observers.RunObserver` (`run_started`, `before_call`,
`after_call`, `run_ended`, `status`) in a package of its own and declare it under the
`parley.observers` entry point group; it decides from its own environment variables whether it
is on. It sees `RunInfo` and `CallInfo` (metadata and hashes, no content) and may return
`Notice`s; the orchestrator records them and does any holding. See [`plugins.md`](plugins.md).

**A new event type.** Write it through `EventLog.append` with a step key, decide its
visibility, and teach `live.py`, `metrics.py` and the run inspector about it if people
should see it.

**A new console page.** Add a route in the router at the end of `web/app.js`, a link in
`web/index.html`'s rail, and check it at 390 px wide: no page may scroll sideways, and wide
content scrolls inside its own panel.
