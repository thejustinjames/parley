# Threat model

What could quietly invalidate the experiment or expose personal data, and what stops it.

## Assets

1. The canonical record (the imported source) and its hash.
2. The event log: what each model saw and said.
3. Hidden evaluation material: answer keys, blind-id mapping, rubrics.
4. Provider API keys.
5. Personal content in the transcript.

## Threats and controls

| Threat | Control | Residual risk |
|---|---|---|
| Source silently edited or "tidied" | Original bytes stored write-once under their SHA-256; normalisation is opt-in and stored as a separate object; corrections are annotations | Someone with raw disk or bucket access; enable MinIO object lock |
| Events overwritten by a privileged service | Service runs as `parley_service` (INSERT and SELECT only); triggers refuse UPDATE, DELETE and TRUNCATE; payload hashes verified on read; `verify` endpoint and bundle manifest | A PostgreSQL superuser can disable triggers. Keep superuser credentials off the application host |
| Agent B reads agent A before answering | Context builder refuses peer material in phase 0; barrier event; test with canary answers | None known |
| Hidden answers appear in retrieval or memory | Answer keys never enter the visible task file (loader rejects extra fields); builder refuses `evaluation_private` and `operator_notes`; memory built only from agent outputs; tests scan every context and memory item | A task author pasting the answer into the visible prompt |
| Prompt injection from transcript or peers | `quarantine()` neutralises links, URLs, markup and tool-call shapes, flags override attempts, wraps data in delimiters that cannot be closed from inside; agents have no tools | Models may still be persuaded by content; flags are logged for review |
| A model server swaps model (for other work, or a new default) | Preflight before any worker starts; reported model checked on every reply; endpoint model lists recorded per run | A server that reports the requested alias whatever it loaded: compare the server topology recorded per run, where the server reports one |
| An endpoint is down or overloaded | Concurrency held under each key's cap; Retry-After honoured; memory-guard refusals waited out; circuit breaker stops the worker after repeated transport failures | Long outages leave runs queued: requeue failed ones after checking |
| Model silently changes version | Reported model id checked against the pinned id on every reply; mismatch fails the run by default; no provider fallbacks | Providers that report only an alias |
| Retry or crash duplicates calls or events | Deterministic step keys; stored replies reused on resume; unique `(run_id, step_key)` | None known |
| Evaluator rewards confidence or its own family | Programmatic scoring first; judges exclude their own family; Brier score reported; human judges blind | Model judges remain fallible; audit against gold items |
| Human judges biased by knowing the arm | Judge queue omits run, arm, population and model and hides vote counts; blind ids derived with a secret salt; judge tokens (`PARLEY_JUDGE_TOKENS`) reach the judging page only and bind the judge's name | A judge who also holds an operator token and has browsed run views first is not blind: note it in the judgment |
| Facilitator influence contaminates results | Facilitated runs flagged and excluded from primary analysis by default | Facilitator notes inside memory scopes affect later tasks of that scope |
| Keys entered in the console | Write-only API (never returned), admin token required, stored in var/secrets.env at mode 0600, logged by fingerprint only; process environment takes precedence | Anyone with shell access to the harness host can read the file |
| A session harness injects its own instructions | Claude Code run with no tools, settings or MCP and our system prompt; Codex with an isolated home; harness recorded on every reply | Codex's own system prompt remains; treat harness agents as their own condition |
| API keys leak into logs or artifacts | Keys read only from environment variables named in config; never placed in prompts or events; `.env` ignored by git | Provider SDK debug logging if enabled |
| Personal data sent to vendors | Import a redacted `shareable_redacted` copy (linked by `derived_from_sha256`) for frontier runs; decide consent before any external call | Human error in redaction |
| Console exposed on a network | Bearer token required; separate admin token for private exports and deletion; compose binds every port to 127.0.0.1 | Put it behind a VPN or authenticated proxy before wider access |
| Executing model-written code | Off by default; when enabled it runs in a subprocess with an empty environment and a timeout | That is not a sandbox. Use a container or VM before enabling it |
| Retaining personal data for ever | Privacy deletion path (admin only, logged before it acts) removes a run's events, scores, memory rows and payloads | Audit bundles already exported keep their copies |

## Failure cases the protocol names, and their checks

| Failure case | Check |
|---|---|
| A model silently changes version | `model_version_mismatch` event; `test_model_substitution_fails_the_run` |
| Agent B reads agent A before its independent answer | `test_initial_answers_are_blind`, `test_barrier_precedes_any_exchange` |
| Hidden answers appear in retrieval | `test_gold_answers_never_reach_any_context`, `test_memory_contains_no_gold_or_evaluator_rationale` |
| Debate costs more tokens than its control | tokens, cost and cost per correct answer per arm in the report |
| A summariser invents details | memory `summary` mode is extractive; human judging flags `invented_quote`, `invented_memory` |
| The evaluator rewards confidence | Brier score; `overconfident` flag in human judging |
| All agents repeat the same false citation | claims and evidence refs recorded per agent; `fabricated_consensus` flag |
| A local GPU runtime swaps to slow CPU | latency recorded per call; check per-agent latency in run views |
| The "append-only" database allows overwrites | `test_events_cannot_be_updated_or_deleted`, `test_postgres_app_role_cannot_update_or_delete` |
