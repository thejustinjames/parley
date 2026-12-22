# Development

Setting up, testing, and the rules a change must keep. How the code fits together is in
[`architecture.md`](architecture.md).

## Setting up

```bash
uv venv --python 3.12 && uv pip install -e ".[all]" pytest pytest-asyncio
.venv/bin/parley demo
PARLEY_DATABASE_URL=sqlite:///var/demo/parley.db PARLEY_OBJECT_ROOT=var/demo/objects \
PARLEY_MODELS=config/models.demo.yaml PARLEY_DEV_NO_AUTH=1 PARLEY_MOCK_DELAY_S=1.5 \
  .venv/bin/parley serve
```

The extras are `postgres`, `minio`, `anthropic`, `openai`, `gemini`, `providers` (all
three vendors), `mcp`, and `all`. Everything under `var/` is local state and git-ignored.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Run them against PostgreSQL as well before changing storage, events or migrations. The
migration creates cluster-wide roles, so use a throwaway server:

```bash
docker run -d --rm --name parley-pg-test -e POSTGRES_PASSWORD=pw -p 127.0.0.1:55432:5432 postgres:17
PARLEY_TEST_PG_DSN=postgresql://postgres:pw@127.0.0.1:55432/parley .venv/bin/python -m pytest -q
docker stop parley-pg-test
```

| Test file | Defends |
|---|---|
| `test_events_append_only.py` | Triggers, grants, write-once objects, tamper detection |
| `test_context_isolation.py` | Blind initial answers, namespaces, answer-key isolation, prompt-injection quarantine |
| `test_role_rotation.py` | Speaker order, anonymous labels, the rotating synthesiser |
| `test_resume_idempotency.py` | Crash and resume without repeated model calls; parse failures; model substitution; budgets |
| `test_blinded_evaluation.py` | Blind submissions, family-excluded judges, the human queue |
| `test_memory.py` | Memory scoping, gating, approval, resets |
| `test_console_api.py` | The API: auth, step-through facilitation, pause and cancel, annotations that never edit the source, private exports |
| `test_import_export.py` | Source import and audit bundles |
| `test_lab_hardening.py` | Retries, Retry-After, memguard refusals, the circuit breaker and preflight against fake model gateways |
| `test_build.py` | The build stamp: package and `pyproject.toml` versions agree, the deploy's build file wins over git, `/api/health` reports it without a token |
| `test_mcp_queue.py` | An MCP job queue in front of coding agents: submit, poll, result, cancel on timeout, long prompts refused before sending, no fallback model, aliases refused, wrong worker refused, preflight against the gateway's health, worker logins (a failing one refused, `/api/logins`), an `auth:` failure classed auth, the live map's route |
| `test_harness_and_console.py` | Claude Code, Codex and MCP adapters; harness contexts; keys; settings; metrics; the live map |

## Checking the console

There is no build step: edit `src/parley/web/` and reload. Check a change in a browser at
desktop width and at 390 px. At phone width no page may scroll sideways; wide tables, the
phase grid and the live map scroll inside their own panels. A page that renders data from
the API must also render when that data is empty.

## Rules a change must keep

- **Evidence is append-only.** Never add an UPDATE or DELETE on an evidence table, and
  never write an object key twice with different bytes. A correction is a new row that
  points at the old one.
- **Configuration is never overwritten.** New versions get new files; a planned experiment
  is immutable.
- **No silent substitution or fallback.** If a model or endpoint is not what was pinned,
  the call fails or is flagged as configured, and an event says so.
- **Every model call goes through the orchestrator and an adapter,** and writes its
  context, reply and harness context as events.
- **Agents never see evaluation-private material,** and never see peers before the
  initial-answer barrier.
- **Keys never appear** in configs, events, logs, API responses, bundles or commits.
- **Prompts are versioned.** Changing a prompt's text means a new `PROMPT_VERSION` in
  `prompts.py`, because runs record which version they used.
- **Every commit raises the version:** the patch number (`0.2.0` → `0.2.1`) in both
  `src/parley/__init__.py` and `pyproject.toml` (a test checks they agree); the minor number
  for a new feature. The
  build (version and commit, from `src/parley/build.py`) is shown at the foot of the console's
  rail, returned by `/api/health`, and recorded in every `run_started` event and audit bundle.
- **A protocol change is recorded** in `docs/protocol-v0.1.md` with its reason.

## Writing

British English, plain register, prose by default. Documentation lives in `docs/` and in
`src/parley/web/help.html`; when one changes, change the other.
