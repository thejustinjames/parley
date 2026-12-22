# Parley

A lab for one question: can distinct language models, talking through explicit messages
and a versioned shared memory, get better over repeated sessions without any change to
their weights? And if they do, how much of that is debate, how much is memory, and how
much is simply more samples and more tokens?

[`docs/protocol-v0.1.md`](docs/protocol-v0.1.md) sets out the protocol, how the code
implements it, and the decisions the implementation had to make.

> Preserve what was said. Attribute what was inferred. Test what improved.
> Never manufacture what was felt.

This is a research release. It is published so that the evidence a study produces with it can
be checked against the code that produced it. There is no support promised; issues and pull
requests are read when there is time.

Parley is a sub-product of private research tooling first built in November 2026. This
repository is the public version: the same lab engine, without the private study's task banks,
answer keys, source material, lab deployment or integrations. It is kept as a separate
repository and is updated from the private tooling from time to time.

## What is here

- **Event-sourced runs.** Every context a model saw, every reply, every retry and every
  human intervention is an append-only event whose payload is stored by SHA-256.
- **Seven arms, any number of populations.** Solo, solo with memory, independent ensemble,
  debate, debate with memory, ensemble with memory and an optional swarm, run against any
  group of models you define (for example a frontier group of hosted models and a local
  group of open-weight models behind OpenAI-compatible servers).
- **The dialogue protocol.** Blind initial answers behind a barrier, anonymised critique
  and revision rounds with randomised speaker order, a rotating synthesiser, a kept
  disagreement register, blind evaluation, then a gated memory write.
- **Blind scoring.** Programmatic scorers, family-excluded model judges, and a human
  judging queue that never shows arm, population or model. Each human judge can have a
  token of their own that reaches the judging page and nothing else.
- **An operator console** for watching, judging, annotating and facilitating.
- **A swarm arm and a swarm tool** (both optional): arm G splits a task into parts worked in
  parallel; `PARLEY_SWARM_TOOL=1` lets an agent swarm consult the lab over HTTP or MCP
  (`parley swarm-mcp`). See [docs/swarm.md](docs/swarm.md).
- **Run observer plugins** (optional): an installed package can watch every run and hold one
  for a human before a model call, for guardrails or monitoring. See
  [docs/plugins.md](docs/plugins.md).
- **Audit bundles** that another engineer can verify file by file.

## The console

`parley serve` serves it at `http://127.0.0.1:8600/`. It works on a phone.

| Page | What you can do |
|---|---|
| Overview | live activity across every run, judging backlog, worker state |
| Experiments | the run matrix (task × arm × population, coloured by outcome, ringed where debate fixed or broke an answer), results with a forest plot of the estimands, tasks with their sealed answer keys, the resolved configuration |
| Run | the conversation as a phase grid (agents across, phases down) or as a thread; click any message to see the exact context that model received, its raw reply, tokens, cost, sampling actually applied and hashes |
| Facilitate | pause, resume, cancel, step through rounds, send a note to the participants, approve or reject a memory write |
| Judge | blind scoring with keyboard shortcuts, flags for invented quotes and similar, a reconcile view for two-judge disagreement |
| Source record | the imported source, verbatim, with margin annotations that never alter the text |
| Memory | every scope's versions with lineage back to events, pending approvals, resets |
| Audit | every operator action, bundle export, privacy deletion |
| Live map | every server and model the lab can reach, animated: calls in flight, recent traffic, errors, peer answers being relayed |
| Performance | latency percentiles, tokens per second, errors by kind, parse failures, tokens and cost per model, server and arm; throughput over time |
| Settings | API keys (write-only), harnesses (exact configuration of each route and everything it adds), model registries and experiment designs (validated, versioned, never overwritten), the server environment |
| Help | `/help`: a user guide and a developer guide with architecture, code map, run lifecycle, data model, CLI and API reference |

Provenance has a fixed visual grammar: verbatim source is parchment and serif, agent
speech has a coloured stripe, derived material is dashed, anything a human did is ember,
and private evaluation material is hatched.

Facilitated runs are flagged and left out of the primary analysis unless you include them.

## Quick start (offline demo, no keys)

```bash
uv venv --python 3.12 && uv pip install -e ".[all]" pytest pytest-asyncio
.venv/bin/parley demo          # mock agents, synthetic fixture, a few hundred runs, under a minute
PARLEY_DATABASE_URL=sqlite:///var/demo/parley.db PARLEY_OBJECT_ROOT=var/demo/objects \
PARLEY_MODELS=config/models.demo.yaml PARLEY_DEV_NO_AUTH=1 .venv/bin/parley serve
```

The demo's "Facilitated session" experiment is queued in step-through mode: press
**Run queued** on its page, open the paused run, and drive it.

Mock agents label every answer as mock, so nothing from the demo can pass for real output.

## Models: APIs, your own servers, sessions and MCP

Agents can reach models five ways: the Anthropic, OpenAI and Google APIs (keys entered in
Settings), any OpenAI-compatible server you run (llama.cpp, vLLM, LiteLLM, Ollama and so on),
a logged-in Claude Code or Codex session on the worker's machine, or a model-serving tool on
an MCP server, including a job queue in front of coding agents. Sessions and MCP wrap the
model in a harness, which is a different experimental condition: every reply records its
harness and gateway, and the live map draws the route through to the vendor.

Session and harness routes use your own accounts. Check that their terms allow the automated
use you make of them before you run a study through one.

## Running a study

1. **Freeze evidence.** Import the source record and any handover files:
   `parley import-source path/to/record.md --kind transcript`. Decide what may leave your
   machines; for hosted models import a redacted copy with `--kind shareable_redacted
   --derived-from <original sha>`.
2. **Write and freeze tasks.** `tasks/example-v1` is an example bank of 21 tasks across five
   categories, so the pipeline runs end to end. It is public, so models may have seen it:
   **never use it for a result that counts.** Write your own bank, keep its answer key
   private, review the rubric, then `parley freeze-tasks tasks/my-bank-v1 --by <your name>`.
   A frozen bank is never edited; copy it to a new directory to change it.
3. **Pin models.** Copy `config/models.example.yaml` to `config/models.yaml`; fill in exact
   model ids, pricing and, for local models, endpoints, quantisation and runtime.
4. **Configure.** Copy `config/experiment.example.yaml` to `config/experiment.yaml`; paste
   the source hash and the bank hash from `freeze.json`. Write down the primary metric
   before running anything.
5. **Run.** `python scripts/run_pilot.py config/experiment.yaml`, or plan it and press
   **Run queued** in the console.
6. **Judge, report, export.** Clear the judging queue, read the results page, then
   `python scripts/export_audit_bundle.py <experiment> out.tar.gz`.

```bash
parley --models config/models.yaml preflight --population local
```

Preflight asks every endpoint what it is serving now and refuses to start a worker if a
pinned model is missing. The harness keeps under each gateway's concurrency cap, honours
Retry-After, waits out a server's memory-guard refusals, stops the worker after repeated
outages rather than failing the whole queue, flags slow replies, records what each server was
serving when a run began, and never falls back to another model.

## Deployment

`docker compose up` starts PostgreSQL 17 and the API, each bound to 127.0.0.1; MinIO is
optional (`--profile minio`). Copy `.env.example` to `.env` first. The schema is applied by
the database owner; the API connects as `parley_service`, which can insert and read evidence
but cannot update or delete it. Privacy deletion uses a separate admin login. Put a reverse
proxy with TLS in front of it before anyone reaches it over a network. See
[`docs/operations.md`](docs/operations.md) and [`docs/threat-model.md`](docs/threat-model.md).

## Tests

```bash
.venv/bin/python -m pytest -q
# Against PostgreSQL as well (creates roles: use a throwaway server)
PARLEY_TEST_PG_DSN=postgresql://postgres:pw@127.0.0.1:55432/parley .venv/bin/python -m pytest -q
```

The suite covers append-only enforcement (triggers, grants, write-once objects, tamper
detection), blind initial answers, gold-answer isolation, prompt-injection quarantine, role
rotation, crash-and-resume without repeated calls, parse-failure handling, model
substitution, budget stops, blind judging, memory gating and scoping, facilitation, audit
bundles and the estimands.

## Layout

```text
src/parley/
  api.py              control plane and console endpoints
  orchestrator.py     planning and the per-task dialogue protocol
  context_builder.py  exactly what each model sees
  prompts.py          versioned prompts, untrusted-content quarantine
  models.py           typed envelopes and the output contract
  adapters/           openai, anthropic, gemini, local, harness (Claude Code, Codex, MCP), mock
  observers.py        run observer plugins
  consult.py          the swarm tool's consultations; swarm_mcp.py serves them over MCP
  limits.py           concurrency caps per endpoint and model
  preflight.py        is every pinned model being served now
  harnesses.py        what each harness route is configured with and adds
  metrics.py, live.py performance figures and the live map, from events
  settings.py         versioned configs, never overwritten
  secrets.py          write-only key store
  lab.py, cli.py      wiring from the environment; the parley command
  events.py           append-only event log
  memory.py           handover packets and gated memory writes
  evaluator.py        blind scoring, judge eligibility
  analysis.py         per-arm reports and estimands
  exports.py          audit bundles
  sources.py          canonical record import
  tasks.py            task bank loading and freezing
  storage/            PostgreSQL / SQLite and MinIO / filesystem
  web/                the console (no build step, no third-party code)
migrations/           PostgreSQL schema, SQLite equivalent
config/               model registry and experiment examples
tasks/example-v1/     an example bank (public: never use for a result that counts)
scripts/              import, run, export
deploy/               PostgreSQL roles
docs/                 see docs/README.md
```

## What this does not show

Subjective experience, personal identity across sessions, or any change to model weights.
Improvements measured here are behavioural and may come from retrieval, prompt
conditioning, interaction, selection or orchestration. A null or negative result is a
valid result.

## Licence

Apache License 2.0. See [LICENSE](LICENSE).
