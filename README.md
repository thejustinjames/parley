<p align="center">
  <img src="docs/assets/parley-banner.svg" alt="Parley: a lab for multi-model debate and memory experiments" width="100%">
</p>

<p align="center">
  <a href="LICENSE"><img alt="Licence: Apache-2.0" src="https://img.shields.io/badge/licence-Apache--2.0-e8a04a?style=flat-square"></a>
  <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-7fa8d9?style=flat-square">
  <img alt="Protocol v0.1" src="https://img.shields.io/badge/protocol-v0.1-7fc59a?style=flat-square">
  <img alt="Status: research release" src="https://img.shields.io/badge/status-research%20release-858a96?style=flat-square">
</p>

<p align="center">
  <a href="docs/getting-started.md"><b>Getting started</b></a> ·
  <a href="#the-console">The console</a> ·
  <a href="docs/protocol-v0.1.md">Protocol</a> ·
  <a href="docs/README.md">Documentation</a> ·
  <a href="#whats-not-included">What's not included</a>
</p>

---

Parley is a lab for one question: **can distinct language models, talking through explicit
messages and a versioned shared memory, get better over repeated sessions without any change
to their weights?** And if they do, how much of that is debate, how much is memory, and how
much is simply more samples and more tokens?

It runs the same tasks under several conditions, one model alone, models answering
independently, models debating, with and without memory, and scores every answer blind. Every
context a model saw and every word it said is kept, append-only, so the result can be checked
by someone who was not there.

> Preserve what was said. Attribute what was inferred. Test what improved.
> Never manufacture what was felt.

## Contents

- [Getting started](#getting-started)
- [How a run works](#how-a-run-works)
- [What it does](#what-it-does)
- [The console](#the-console)
- [Models](#models)
- [Running a study](#running-a-study)
- [Deployment](#deployment)
- [What's not included](#whats-not-included)
- [Documentation](#documentation)
- [Tests](#tests)
- [What this does not show](#what-this-does-not-show)
- [Licence and citation](#licence-and-citation)

## Getting started

```bash
git clone https://github.com/thejustinjames/parley.git && cd parley
python3.12 -m venv .venv && .venv/bin/pip install -e ".[all]"

.venv/bin/parley demo        # mock agents, a few hundred runs, under a minute, no keys
PARLEY_DATABASE_URL=sqlite:///var/demo/parley.db PARLEY_OBJECT_ROOT=var/demo/objects \
PARLEY_MODELS=config/models.demo.yaml PARLEY_DEV_NO_AUTH=1 .venv/bin/parley serve
```

Open <http://127.0.0.1:8600/>. Mock agents label every answer as mock, so nothing from the demo
can pass for real output.

**[The getting-started guide](docs/getting-started.md)** takes you from there to a real
experiment: two local models through Ollama, a frozen task bank, a solo arm against a debate,
a report and an audit bundle, in about fifteen minutes on a laptop.

## How a run works

<p align="center">
  <img src="docs/assets/how-a-run-works.svg" alt="Blind answers, critique and revision, synthesis, blind evaluation, gated memory write, all on an append-only event log" width="100%">
</p>

Each agent answers alone behind a barrier. In the debate arms they then see each other's
answers, anonymised and in random order, and critique and revise over several rounds. A
rotating synthesiser writes the joint answer and keeps the disagreements. The answer is scored
blind. In the memory arms, what the agents learned is written to a versioned memory that the
next session reads, with an optional human approval first.

## What it does

| | |
|---|---|
| **Seven arms** | Solo, solo with memory, independent ensemble, debate, debate with memory, ensemble with memory and an optional swarm, so each effect has a control that isolates it. |
| **Populations** | Any group of models you define: hosted frontier models, open-weight models on your own servers, or both, each compared with its own controls. |
| **Event-sourced runs** | Every context, reply, retry and human action is an append-only event stored by SHA-256. A crashed run resumes without repeating a call that had returned. |
| **Blind scoring** | Programmatic scorers, model judges that never grade their own family, and a human judging queue that never shows arm, model or run. Judges can have tokens that reach the judging page and nothing else. |
| **No silent substitution** | Preflight checks every pinned model is being served before a worker starts; a reply from any other model fails the run. |
| **Equal budgets** | Output tokens, input tokens, cost and wall time are capped the same for every arm, and budget stops are reported. |
| **Quarantine** | Source material and peers' answers reach a model as quoted data, with links, markup and override attempts neutralised and flagged. |
| **Audit bundles** | One file per experiment with every event and object, and a manifest anyone can verify without your database. |
| **Swarm tool** | Optional: an agent swarm can put a question to the lab over HTTP or MCP (`parley swarm-mcp`). See [docs/swarm.md](docs/swarm.md). |
| **Observer plugins** | Optional: a package of your own can watch every run and hold one for a human before a model call. See [docs/plugins.md](docs/plugins.md). |

## The console

`parley serve` gives an operator console at <http://127.0.0.1:8600/>: plain JavaScript, no build
step, no third-party code, and it works on a phone.

<p align="center">
  <img src="docs/assets/console-run.png" alt="A debate run in the console: agents across, phases down" width="100%">
</p>

<table>
<tr>
<td width="50%"><img src="docs/assets/console-overview.png" alt="The overview: experiments, runs and live activity"></td>
<td width="50%"><img src="docs/assets/console-live.png" alt="The live map of servers and models"></td>
</tr>
</table>

| Page | What you can do |
|---|---|
| Overview | live activity across every run, the judging backlog, worker state |
| Experiments | the run matrix (task × arm × population, coloured by outcome, ringed where debate fixed or broke an answer), results with a forest plot of the estimands, tasks with their sealed answer keys, the resolved configuration |
| Run | the conversation as a phase grid or a thread; click any message for the exact context that model received, its raw reply, tokens, cost, sampling applied and hashes |
| Facilitate | pause, resume, cancel, step through rounds, send a note to the participants, approve or reject a memory write |
| Judge | blind scoring with keyboard shortcuts, flags for invented quotes and similar, a reconcile view for two-judge disagreement |
| Source record | the imported source, verbatim, with margin annotations that never alter the text |
| Memory | every scope's versions with lineage back to events, pending approvals, resets |
| Audit | every operator action, bundle export, privacy deletion |
| Live map | every server and model the lab can reach: calls in flight, recent traffic, errors, peer answers being relayed |
| Performance | latency percentiles, tokens per second, errors, parse failures, tokens and cost per model, server and arm |
| Settings | write-only API keys, harness routes, model registries and experiment designs (validated, versioned, never overwritten) |
| Help | `/help`: a user guide and a developer guide |

Provenance has a fixed visual grammar: verbatim source is parchment and serif, agent speech
has a coloured stripe, derived material is dashed, anything a human did is ember, and private
evaluation material is hatched.

## Models

Agents reach models five ways:

- **Vendor APIs**: Anthropic, OpenAI and Google, with keys entered in Settings (write-only).
- **Your own servers**: anything OpenAI-compatible, such as llama.cpp, vLLM, LiteLLM or Ollama.
- **CLI sessions**: a logged-in Claude Code or Codex on the worker's machine, run with no tools.
- **MCP**: a model-serving tool on an MCP server.
- **MCP job queues**: a queue gateway in front of coding agents.

A session or MCP route wraps the model in a harness, which is a different experimental
condition from the bare API. Every reply records its harness and gateway, and the live map
draws the route. Sessions and harnesses run on your own accounts: check that their terms
allow the automated use you make of them.

## Running a study

1. **Freeze the evidence.** `parley import-source record.md --kind transcript` stores the
   source once under its SHA-256. For hosted models, import a redacted copy with
   `--kind shareable_redacted --derived-from <original sha>`.
2. **Freeze a task bank.** `parley freeze-tasks tasks/my-bank-v1 --by <name>`. The bundled
   `tasks/example-v1` is public, so models may have seen it: use it to learn the tool, **never
   for a result that counts**. Keep your own answer keys private.
3. **Pin the models.** Start from `config/models.example.yaml`; pin exact model ids, pricing,
   quantisation and runtime. `parley preflight` checks they are being served.
4. **Design the experiment.** Start from `config/experiment.example.yaml`. Write down the
   primary metric before running anything.
5. **Run.** `parley plan` then `parley work`, or **Run queued** in the console.
6. **Judge, report, export.** Clear the judging queue, read the results, then
   `parley export <experiment> out.tar.gz` and `parley verify-bundle out.tar.gz`.

## Deployment

`docker compose up` starts PostgreSQL 17 and the console, each bound to 127.0.0.1; MinIO is
optional (`--profile minio`). Copy `.env.example` to `.env` first. The schema is applied by
the database owner; the console connects as `parley_service`, which can insert and read
evidence but cannot update or delete it. Privacy deletion uses a separate admin login. Put a
reverse proxy with TLS in front before anyone reaches it over a network. See
[docs/operations.md](docs/operations.md) and [docs/threat-model.md](docs/threat-model.md).

## What's not included

Parley is the public version of private research tooling first built in November 2026. It is
the same lab engine, published so that the evidence a study produces can be checked against
the code that produced it. It is maintained as a separate repository and updated from the
private tooling from time to time.

The private lab runs it with **specific harnesses and security protocols of its own**. These
are not part of the product and are not in this repository:

- the lab's own model harnesses and gateways, and their configuration;
- its security protocols, monitoring and guardrail integrations;
- its deployment, hosts and operational runbooks;
- the private study's task banks, answer keys and source material.

Everything Parley needs to run is here. Where the private lab plugs in its own pieces, Parley
offers a documented extension point instead: model registries and harness routes for your
own models, and [run observer plugins](docs/plugins.md) for your own guardrails and
monitoring. Nothing in this repository depends on, calls or reveals the private tooling.

## Documentation

| | |
|---|---|
| [Getting started](docs/getting-started.md) | Install, the demo, and a first real experiment on local models |
| [Operations](docs/operations.md) | An experiment from start to finish, the human roles, tokens and keys, backups, troubleshooting |
| [Reference](docs/reference.md) | Every CLI command, API route, environment variable and configuration field |
| [Architecture](docs/architecture.md) | Components, a run step by step, events and tables, harness routes, extending the lab |
| [Protocol v0.1](docs/protocol-v0.1.md) | The protocol, how it maps to the code, and the decisions it left open |
| [Evaluation rubric](docs/evaluation-rubric.md) | How answers are scored |
| [Threat model](docs/threat-model.md) | What the lab protects, from whom, and how |
| [Swarm](docs/swarm.md) | The swarm arm and the swarm tool |
| [Plugins](docs/plugins.md) | Run observer plugins for guardrails and monitoring |
| [Development](docs/development.md) | The test suite and the rules a change must keep |

## Tests

```bash
.venv/bin/pip install pytest pytest-asyncio
.venv/bin/python -m pytest -q
# Against PostgreSQL as well (creates roles: use a throwaway server)
PARLEY_TEST_PG_DSN=postgresql://postgres:pw@127.0.0.1:55432/parley .venv/bin/python -m pytest -q
```

The suite covers append-only enforcement (triggers, grants, write-once objects, tamper
detection), blind initial answers, gold-answer isolation, prompt-injection quarantine, role
rotation, crash-and-resume without repeated calls, parse failures, model substitution, budget
stops, blind judging, memory gating, facilitation, audit bundles and the estimands.

## What this does not show

Subjective experience, personal identity across sessions, or any change to model weights.
Improvements measured here are behavioural and may come from retrieval, prompt conditioning,
interaction, selection or orchestration. A null or negative result is a valid result.

## Licence and citation

Parley is licensed under the [Apache License 2.0](LICENSE). Copyright 2026 Justin James; see
[NOTICE](NOTICE).

It is a research release: there is no support promised, and issues and pull requests are read
when there is time. See [CONTRIBUTING.md](CONTRIBUTING.md) and, for anything security-related,
[SECURITY.md](SECURITY.md). If you use it in published work, [CITATION.cff](CITATION.cff) gives
the citation.
