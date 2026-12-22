# Getting started

From nothing to your first real experiment in about fifteen minutes: install, look round the
console with the offline demo, then run two local models against each other and read the
result. Everything here runs on one machine; nothing leaves it.

## What you need

- Python 3.12 or later.
- For the real run: [Ollama](https://ollama.com) (or any other OpenAI-compatible server)
  with two small models from different families. This guide uses `qwen2.5:1.5b` and
  `deepseek-coder-v2`.
- Optional: Docker, if you would rather run PostgreSQL than SQLite.

## 1. Install

```bash
git clone https://github.com/thejustinjames/parley.git
cd parley
python3.12 -m venv .venv
.venv/bin/pip install -e ".[all]" pytest pytest-asyncio
.venv/bin/python -m pytest -q        # optional: about thirty seconds
```

Put `.venv/bin` on your path for the rest of this guide, or prefix each command with it.

## 2. Look round with the offline demo

```bash
parley demo
PARLEY_DATABASE_URL=sqlite:///var/demo/parley.db PARLEY_OBJECT_ROOT=var/demo/objects \
PARLEY_MODELS=config/models.demo.yaml PARLEY_DEV_NO_AUTH=1 parley serve
```

Open <http://127.0.0.1:8600/>. The demo has a few hundred runs by mock agents, which label
every answer as mock. Worth a look:

- **Experiments → a demo experiment → Matrix.** Every task × arm × population, coloured by
  outcome. Rings mark where debate fixed or broke an answer.
- **Any run.** The conversation as a phase grid. Click a message to see exactly what that
  model was shown, its raw reply and the hashes.
- **Judge.** The blind queue: no arm, model or run is shown.
- **Live map.** Add `PARLEY_MOCK_DELAY_S=1.5` before `parley serve`, press **Run queued** on
  the "Facilitated session" experiment, and watch calls move.

Stop the server with Ctrl+C when you have seen enough. The demo lives in `var/demo`; delete it
whenever you like.

## 3. Your first real experiment

The steps a real study follows, at small scale: pin the models, freeze the tasks, import the
source record, design the experiment, plan, run, read.

### Pin the models

Pull two models from different weight families:

```bash
ollama pull qwen2.5:1.5b
ollama pull deepseek-coder-v2
```

Write `config/models.yaml` (git ignores it):

```yaml
endpoints:
  ollama:
    base_url: http://127.0.0.1:11434/v1
    kind: ollama
    max_concurrency: 1
populations:
  local:
    - agent_id: l-qwen
      provider: local
      endpoint: ollama
      model_id: qwen2.5:1.5b
      family: qwen
      max_output_tokens: 800
      pricing: {input_per_mtok_usd: 0, output_per_mtok_usd: 0}
    - agent_id: l-deepseek
      provider: local
      endpoint: ollama
      model_id: deepseek-coder-v2:latest
      family: deepseek
      max_output_tokens: 800
      pricing: {input_per_mtok_usd: 0, output_per_mtok_usd: 0}
judges: []
```

Check it, and check the models are being served now:

```bash
parley validate config/models.yaml --kind registry
parley preflight --population local
```

Preflight lists each model as `ok`, or says what is wrong. A worker refuses to start while a
pinned model is missing; Parley never falls back to another one.

### Set the blind salt

Blind submission ids are salted so nobody can work back from a blind id to its run. Set one
and keep it for the life of the experiment:

```bash
export PARLEY_BLIND_SALT=$(openssl rand -hex 24)
```

### Freeze a task bank

Copy the example bank and freeze the copy, which hashes every file. A frozen bank is never
edited; a changed one goes in a new directory.

```bash
cp -r tasks/example-v1 tasks/my-first-bank
parley freeze-tasks tasks/my-first-bank --by <your name>
```

The example bank is public, so models may have seen it. It is fine for learning the tool and
no good for a result that counts: for that, write your own tasks and keep the answer key private.

### Import the source record

Every experiment names the record its agents work from, stored once under its SHA-256 and
never edited. Any text file will do for now:

```bash
mkdir -p notes && echo "The record the agents read before they answer." > notes/record.md
parley import-source notes/record.md --kind transcript
```

The output, also written to `source_manifest.json`, gives the `source_sha256`.

### Design the experiment

Write `config/experiment.yaml`, pasting in the two hashes: `source_sha256` from the import,
and `bank_sha256` from `tasks/my-first-bank/freeze.json`.

```yaml
experiment_id: first-run
title: "My first run"
source_sha256: "<from import-source>"
task_bank: "tasks/my-first-bank"
task_bank_sha256: "<bank_sha256 from freeze.json>"
arms: [solo, debate]
populations: [local]
replicates: 1
rounds_max: 2
solo_agent: {local: l-qwen}
budgets:
  max_output_tokens_per_agent_round: 600
  max_total_tokens_per_run: 8000
  max_usd_per_run: 0
```

Two arms: one model alone, and the two models in a debate. Everything not set takes the
default; `parley validate config/experiment.yaml --kind experiment` checks it.

### Plan and run

```bash
parley plan config/experiment.yaml --tasks tech-01 err-01 cal-02
parley work config/experiment.yaml
```

`plan` creates one run per task × arm × population × replicate (six here) and queues them;
leave out `--tasks` to plan the whole bank. `work` checks the models again, then runs the
queue. On a recent laptop these six take about a minute. A run interrupted part-way resumes
from its last event next time, without repeating a model call that had returned.

### Read the result

```bash
parley runs first-run
parley report first-run
```

The report gives each arm's initial and final accuracy, how often debate fixed or broke an
answer, tokens and cost, and the estimands where the design has the arms to compare. With
three tasks and one replicate the numbers mean nothing yet; that is a question of scale, not
of the tool.

Or start the console on the same database and look at the runs there:

```bash
PARLEY_DEV_NO_AUTH=1 parley serve
```

### Export the evidence

```bash
parley export first-run first-run.tar.gz
parley verify-bundle first-run.tar.gz
```

The bundle holds every event, context and reply the experiment produced, with a manifest of
hashes. Anyone can check it without your database.

## Where next

- **More arms and models.** Add `solo_memory`, `ensemble`, `debate_memory`,
  `ensemble_memory` or `swarm` to `arms`, a third model family to the population, hosted
  models in a second population, and more replicates. [`reference.md`](reference.md) lists
  every field.
- **Human judges.** Give each judge a token of their own (`PARLEY_JUDGE_TOKENS`) and share the
  console. See [`operations.md`](operations.md).
- **A server.** `docker compose up` runs PostgreSQL and the console; put a reverse proxy with
  TLS in front of it. See [`operations.md`](operations.md).
- **How it works.** [`architecture.md`](architecture.md) and
  [`protocol-v0.1.md`](protocol-v0.1.md).
- **Guardrails and monitoring.** [`plugins.md`](plugins.md).
- **Let an agent swarm ask the lab.** [`swarm.md`](swarm.md).

Before a run that counts: write the primary metric down before you look at any result, use
your own private task bank, pin exact model versions, and set `PARLEY_API_TOKEN` and
`PARLEY_ADMIN_TOKEN` in place of `PARLEY_DEV_NO_AUTH`.
