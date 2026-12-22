# Reference

The command line, the HTTP API, the environment and the configuration files. The
authoritative definitions are `src/parley/cli.py`, `src/parley/api.py` and
`src/parley/config.py`. `/api/docs` on a running server is the interactive version of the
API section.

## Command line

`parley [--models FILE] <command>`. `--models` goes before the command and chooses a
model registry; without it the registry is `$PARLEY_MODELS`, or `config/models.yaml`.

| Command | Does |
|---|---|
| `parley migrate` | Create the schema, or confirm it is already applied. |
| `parley import-source PATH --kind transcript\|handover\|attachment\|shareable_redacted [--source-uri URI] [--normalise-line-endings] [--derived-from SHA] [--manifest-out FILE]` | Hash and store a source file; write `source_manifest.json`. A redacted copy names its original with `--derived-from`. |
| `parley freeze-tasks DIR --by NAME` | Freeze a task bank: hash every file into `freeze.json`. A frozen bank is never edited; copy it to a new version. |
| `parley validate FILE [--kind experiment\|registry]` | Check an experiment config or a model registry, with warnings (shared weight families, for example). |
| `parley preflight [--population P] [--no-probe]` | Check that every pinned model is being served now. `--no-probe` skips the one-token call per model; MCP gateway health and vendor key checks still run, as they generate nothing. |
| `parley plan CONFIG [--tasks ID …]` | Create the experiment and queue its runs. |
| `parley work CONFIG [--max-runs N] [--worker-id ID] [--skip-preflight]` | Execute queued runs. Refuses to start if preflight fails. |
| `parley runs EXPERIMENT [--status S]` | List runs and their state. |
| `parley metrics [EXPERIMENT] [--json]` | Latency, tokens per second, errors and cost per model. |
| `parley harnesses [--capture claude-cli\|codex-cli --model M] [--show SHA]` | How each harness route is configured; record a fresh harness context with one small call; print a recorded one. |
| `parley report EXPERIMENT [--metric M] [--include-facilitated]` | Arms and estimands as JSON. Facilitated runs are left out unless asked for. |
| `parley export EXPERIMENT OUT [--include-private]` | Write an audit bundle (`.tar.gz`). |
| `parley verify-bundle FILE` | Check a bundle against its manifest. |
| `parley serve [--host H] [--port P]` | Run the API and the console (default `127.0.0.1:8600`). |
| `parley demo` | Set up the offline demo under `var/demo` with mock agents. |

`scripts/` holds thin wrappers: `import_source.py`, `run_pilot.py`
(plan and work in one) and `export_audit_bundle.py`.

## HTTP API

Every endpoint under `/api` needs `Authorization: Bearer <token>`, and takes
`X-Operator: <name>` to attribute the action. `PARLEY_API_TOKEN` is the operator token;
`PARLEY_ADMIN_TOKEN` is also accepted everywhere and is required where the table says
*admin*. `/api/health`, `/`, `/static/*` and `/help` need no token; `/api/health` also returns the running
build (`build.version`, `build.commit`, `build.committed_at`, `build.dirty`) and `build_label`. With `PARLEY_DEV_NO_AUTH=1` and no
`PARLEY_API_TOKEN` set, every caller is an admin; never use that outside a laptop.

| Area | Method and path | Token |
|---|---|---|
| Status | `GET /api/whoami` · `/api/overview` · `/api/preflight` · `/api/chat` (the chat log: agent messages and run milestones after `?after=<cursor>`, optionally `?experiment=`, with who is mid-call; never evaluation-private events) · `/api/status` (what the models pill shows: preflight with no generating call, cached 25 s; `?refresh=true` checks now) · `/api/logins` (each MCP queue gateway's worker logins) · `/api/live` · `/api/metrics` | operator |
| Harnesses | `GET /api/harnesses` · `GET /api/harnesses/context/{sha}` | operator |
| | `POST /api/harnesses/capture` (makes one model call) | admin |
| Experiments | `GET /api/experiments` · `POST /api/experiments` (plan from a config path or an inline config) · `GET /api/experiments/{ref}` · `/report` · `/tasks` | operator |
| | `POST /api/experiments/{ref}/worker` (start the in-process worker) | operator |
| Runs | `GET /api/runs` · `GET /api/runs/{id}` · `GET /api/events` | operator |
| | `POST /api/runs/{id}/pause` · `/resume` · `/cancel` · `/requeue` · `/facilitate` · `/continue` · `/approve-memory` · `/verify` | operator |
| Judging | `GET /api/judging/queue` · `POST /api/judging/{submission_id}` (also with a judge token; once judge tokens are set, only with one) · `GET /api/judging/reconcile` (operators only) | operator or judge |
| Sources and notes | `GET /api/sources` · `GET /api/sources/{sha}` · `GET`/`POST /api/annotations` | operator |
| Memory | `GET /api/experiments/{ref}/memory` · `POST /api/experiments/{ref}/memory/reset` | operator |
| Settings | `GET /api/settings` · `/file` · `/template` · `POST /api/settings/validate` | operator |
| | `POST /api/settings/save` · `POST /api/settings/registry/activate` · `POST /api/settings/keys` · `DELETE /api/settings/keys/{name}` | admin |
| Audit | `GET /api/exports/{ref}` (with `?include_private=true`: admin) · `GET /api/actions` | operator |
| | `POST /api/admin/privacy-delete` | admin |

Every write is recorded in `operator_actions` under the `X-Operator` name.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `PARLEY_DATABASE_URL` | `sqlite:///./var/parley.db` | `postgresql://…` or `sqlite:///…`. In Postgres, the `parley_service` login. |
| `PARLEY_ADMIN_DATABASE_URL` | unset | The `parley_admin_login` connection, used only for privacy deletion. |
| `PARLEY_MIGRATIONS_DIR` | `migrations/` in the checkout | Where the schema files are. |
| `PARLEY_OBJECT_STORE` | `file` | `file` or `minio`. |
| `PARLEY_OBJECT_ROOT` | `./var/objects` | The filesystem object store. |
| `MINIO_ENDPOINT`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_BUCKET` (`parley`), `MINIO_SECURE` (`false`), `MINIO_OBJECT_LOCK` (`true`) | | The MinIO object store. |
| `PARLEY_MODELS` | `config/models.yaml` | The model registry, unless one has been activated in Settings. |
| `PARLEY_CONFIG_DIR` | `config` | Where Settings reads configs and saves new versions (`experiments/`, `registry/`). |
| `PARLEY_TASKS_DIR` | `tasks` | Task banks offered in Settings. |
| `PARLEY_SETTINGS_STATE` | `var/settings.json` | Which registry is active. |
| `PARLEY_SECRETS_FILE` | `var/secrets.env` | Keys entered in the console (mode 600). The process environment wins over it. |
| `PARLEY_API_TOKEN`, `PARLEY_ADMIN_TOKEN` | unset | The console's bearer tokens. |
| `PARLEY_JUDGE_TOKENS` | unset | `name:token,…`: one token per human judge (24+ characters). A judge token reaches the Judge page only and names the judge; once any is set, judgments need one. |
| `PARLEY_DEV_NO_AUTH` | unset | `1` turns off auth when no API token is set. Laptop only. |
| `PARLEY_BLIND_SALT` | none | Salts blind submission ids. Required: a run fails without it, because the development salt is public and would let anyone recompute blind ids from run ids. Set a random one and keep it for the life of an experiment. Tests and the demo use the development salt (`PARLEY_ALLOW_DEV_SALT=1`, or `PARLEY_DEV_NO_AUTH=1`). |
| `PARLEY_MOCK_DELAY_S` | `0` | Seconds each mock call takes; useful for watching the live map. |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | unset | Vendor keys, or enter them in Settings → Keys. |
| `LOCAL_INFERENCE_API_KEY` (or any name) | unset | Keys for your own gateways, named by `api_key_env` in the registry. |
| `PARLEY_SWARM_TOOL` | unset | `1` turns on the consultation routes (`/api/swarm/*`). See [swarm.md](swarm.md). |
| `PARLEY_SWARM_TOKEN` | unset | A bearer token that reaches the swarm routes and nothing else. |
| `PARLEY_SWARM_POPULATION`, `PARLEY_SWARM_POPULATIONS` | unset | The default population for consultations, and the ones a caller may name. |
| `PARLEY_SWARM_MAX_USD` | `2.0` | Cost cap per consultation, set here and never by the caller. |
| `PARLEY_SWARM_MAX_CONCURRENT`, `PARLEY_SWARM_MAX_WAITING` | `2`, `8` | Consultations running at once, and waiting; past both the answer is 429. |
| `PARLEY_CONSULT_DIR` | `var/consultations` | Where consultations' one-task banks are written and frozen. |
| `PARLEY_URL` | `http://127.0.0.1:8600` | For `parley swarm-mcp`: the Parley server it calls. |
| `PARLEY_OBSERVERS` | unset | Which installed run observer plugins load: unset loads every one installed, `name,name` only those, `none` none. See [plugins.md](plugins.md). |

## Model registry (`config/models*.yaml`)

```yaml
endpoints:            # optional: shared servers, referenced by agents
  gpu-01:
    base_url: http://gpu-01.internal:4000/v1
    kind: litellm     # litellm | vllm | llama-server | ollama | openai-compatible | vendor-api | claude-cli | codex-cli | mcp
    host: gpu-01
    api_key_env: LOCAL_INFERENCE_API_KEY
    max_concurrency: 2
    single_model: true
populations:
  local:
    - agent_id: l-qwen
      provider: local  # openai | anthropic | gemini | local | mock | claude-cli | codex-cli | mcp
      endpoint: gpu-01
      model_id: qwen3-32b
      family: qwen
      pricing: {input_per_mtok_usd: 0, output_per_mtok_usd: 0}
judges: []
```

Endpoint fields: `base_url`, `kind`, `host`, `api_key_env`, `ca_bundle` (a PEM that pins a
self-signed gateway), `insecure_skip_verify` (never for real runs), `max_concurrency` (2),
`max_concurrency_per_model`, `connect_timeout_s` (10), `retry_max_wait_s` (600),
`topology_url`, `single_model`, `command` (for the CLI routes), `mcp` (for MCP: `transport`
`stdio` or `http`, `command`, `args`, `env_passthrough`, `url`, `headers_env`, `tool`,
`arguments` with `{model}` and `{prompt}` placeholders, `result_text_field`,
`result_model_field`; for a job queue, `mode: queue` with `status_tool`, `result_tool`,
`cancel_tool`, `health_tool`, `job_id_field` (`job_id`), `poll_interval_s` (3),
`max_prompt_chars`, `include_system_in_prompt`, `reject_models` (aliases never pinnable),
`gateway` (the machine's name on the map); `url_env` names a variable that replaces `url`;
`fallback_model` in `arguments` is refused), `notes`.

Agent fields: `agent_id`, `provider`, `model_id`, `family` (used to exclude same-family
judges and to warn about populations without diversity), `snapshot`, `context_length` (the
model's context window in tokens), `max_output_tokens` (the most one reply may have),
`limits_source` (where those two figures came from),
`endpoint` or `base_url`, `api_key_env`, `quantization`, `runtime`, `hardware`,
`temperature` (unset: not sent), `effort`, `structured_output` (true), `pricing`,
`on_model_mismatch` (`fail` or `flag`), `request_timeout_s` (600), `min_tokens_per_s`,
`mock_script`, `mcp_arguments` (merged into the endpoint's MCP arguments, such as
`{agent: codex}`), `harness` and `vendor` (how the live map labels the route; derived when unset).

Before each call the prompt's size is estimated (characters divided by four) and, with the
reply's allowance, checked against `context_length`; a prompt that does not fit fails the run
(`bad_request`) and is never cut. On an MCP queue route the gateway's own per-project limit
applies as well: read from its health tool (`answer_projects`, or the older
`answer_prompt_limits`) at most once a minute, falling back to the endpoint's
`max_prompt_chars` and `max_prompt_bytes`. Each reply records the limit it was checked against
(`sampling_applied.prompt_limit`).

The registries in the repository: `models.example.yaml` (frontier, frontier sessions and
local, as a template) and `models.demo.yaml` (mock agents).

## Experiment configuration (`config/experiment*.yaml`)

| Section | Fields (defaults) |
|---|---|
| top level | `experiment_id`, `title`, `source`, `source_sha256`, `task_bank`, `task_bank_sha256`, `arms` (`solo`, `solo_memory`, `ensemble`, `debate`, `debate_memory`, `ensemble_memory`, `swarm`), `populations`, `replicates` (3), `rounds_max` (3), `solo_agent` (population → agent id), `synthesis_agent_rotation` (true) |
| `sampling` | `temperature` (0.2), `seed` (42) |
| `budgets` | `max_output_tokens_per_agent_round` (1500), `max_total_tokens_per_run` (18000, output tokens), `max_input_tokens_per_run` (600000), `max_usd_per_run` (2.00), `max_wall_seconds_per_run` (1800), `transport_backoff_s` (2). The three token budgets may be `null`: no cap, recorded as such, the same for every arm. With no per-round budget each call allows the agent's own `max_output_tokens`, and planning is refused if an API agent has none. Usage a route does not report (some queue workers) is estimated from the text, marked `usage_estimated` on the reply, and counts against the budgets; reports give `calls_with_estimated_tokens`. |
| `memory` | `handover` (`full`, `summary` or `none`), `max_context_tokens` (4000), `write_after_score` (true), `provenance_required` (true), `include_score_feedback` (false: turning it on is a separate condition), `require_human_approval` (false) |
| `facilitation` | `allow_facilitator_messages` (true), `pause_after_each_round` (false: step-through mode), `agent_visible_annotations` (false) |
| `rules` | `no_tool_actions_without_human_approval`, `do_not_modify_source`, `preserve_disagreement`, `blind_initial_answers` (all true) |
| `parsing` | `max_parse_retries` (1), `max_transport_retries` (6), `max_consecutive_failed_runs` (3) |
| `evaluation` | `allow_code_execution` (false), `code_timeout_s` (10), `judge_ids` |

The arms map to the protocol's letters: A solo, B solo with memory, C ensemble, D debate,
E debate with memory, F ensemble with memory (the memory-only control).

## Task banks (`tasks/<bank>/`)

`tasks.jsonl` (what agents may see), `answer_key.jsonl` (evaluation-private; the loader
refuses answer material in the visible file), `rubric.md`, `materials/`, and after freezing,
`freeze.json` with every file's hash and who froze it.

A task's `materials` are files (`path`) or inline `text`, each with a `label` the agent sees. A
material with `"reveal": "after_initial"` is left out of the blind first answers and shown from
the critique round on, labelled as such; such tasks can only be planned in a debate arm (D or E).
Categories: technical, calibration, error_correction, context_fidelity, transfer, inquiry.
