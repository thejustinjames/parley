# Operations

Running a lab day to day: an experiment from start to finish, the human roles, deployment,
backups and what to do when something goes wrong. The commands and settings are in
[`reference.md`](reference.md).

## Where it runs

| What | Where |
|---|---|
| Console (laptop) | `parley serve`, http://127.0.0.1:8600 |
| Console (server) | `docker compose up`, behind a reverse proxy with TLS that you provide |
| Event log | PostgreSQL (`parley-postgres`, volume `parley_pgdata`), or SQLite for a single machine |
| Models | hosted APIs, your own OpenAI-compatible servers, local CLI sessions, or MCP tools |

## An experiment from start to finish

1. **Freeze the evidence.** `parley import-source <record.md> --kind transcript`. For
   hosted models, decide what may leave your machines and import a redacted copy with
   `--kind shareable_redacted --derived-from <original sha>`.
2. **Freeze the tasks.** Review `tasks/<bank>/rubric.md` and the answer key, then
   `parley freeze-tasks tasks/<bank> --by <name>`. A frozen bank is never edited.
3. **Pin the models.** Choose or write a registry (start from `config/models.example.yaml`).
   In the console, Settings → Models validates a registry, saves it as a new version and
   makes it active.
4. **Check the models are there.** `parley preflight --population <p>`, or **Check now**
   on the Overview's endpoints panel. Every pinned model must be served now, and where a
   server reports what it has loaded, the model loaded must be the one pinned.
5. **Design the experiment.** Settings → Experiments starts from a template. Fill in the
   source and bank hashes, and write down the primary metric before running anything.
   **Save as new experiment**, then **Plan it now**. Once planned, a design cannot be
   edited; a changed one gets a new `experiment_id`.
6. **Run.** **Run queued** on the experiment page starts the in-process worker, which runs
   preflight first. Or `parley work <config>` from a shell. Watch it on the Live map.
7. **Judge.** Clear the judging queue (below). Programmatic scores need no human; the queue
   holds what does, plus an audit sample.
8. **Read and export.** The experiment's results tab shows the arms and the estimands, with
   facilitated runs left out. `parley export <experiment> out.tar.gz`, then
   `parley verify-bundle out.tar.gz`, gives another engineer everything they need.

## The human roles

**Judge.** The Judge page shows one blind submission at a time with the task, the rubric
and nothing about arm, population or model. Keys: `1` correct, `5` half, `0` wrong, `j`/`k` move,
Ctrl or Cmd+Enter submits; flags mark invented quotes and similar. **Reconcile** lists submissions where two judges disagree.

**Judge tokens.** Give each judge a token of their own in `PARLEY_JUDGE_TOKENS`
(`name:token,name:token`, tokens of 24 characters or more, e.g. `openssl rand -hex 24`). A judge
token signs in to the Judge page and nothing else: no runs, chat log, results or reconciling,
which would unblind it. The judgment is recorded under the name the token belongs to, whatever
the console's name box says. Once any judge token is set, judgments need one: an operator or
admin token can no longer record a judgment, because a typed name can be anyone's. Without judge
tokens, judging works as before and each judgment records `identity: header`. A judge who also
holds an operator token is only blind while they keep away from the run views.

**Facilitator.** On a run: pause, resume, cancel, requeue; send a note to the participants
(it enters their context as quarantined human text and flags the run as facilitated); in
step-through mode (`pause_after_each_round`) press **Continue** after each round. Every
action is an event under your name.

**Enricher.** On the Source record, select text and add a margin note or a correction. The
source itself never changes. Notes stay out of agents' contexts unless the experiment sets
`agent_visible_annotations`.

**Memory gatekeeper.** With `require_human_approval`, a memory arm's write becomes a
candidate. Approve or reject it from the run or the Memory page. Memory → reset starts a
scope again; the reset is recorded and earlier versions are kept.

## Signing in and tokens

Open the console, tap the avatar at the top right, enter a name and a token. The name is
attached to everything you do. The operator token can watch, judge, annotate and
facilitate; the admin token can also save settings, enter keys, capture harnesses, export
private material and delete for privacy. The tokens are `PARLEY_API_TOKEN` and
`PARLEY_ADMIN_TOKEN` in the server's `.env`; read them on the server, never paste them into
a chat or a ticket.

**Rotating a token.** Edit the value in `.env` (generate one with `openssl rand -hex 24`),
then `docker compose up -d`. Every device signs in again.

## Keys for models

Settings → Keys takes Anthropic, OpenAI and Google keys and the keys of your own model
gateways. It shows only whether each is set and an eight-character fingerprint; keys are never
sent back. A key in the server's environment (`.env`) wins over one entered in the console.

Give the lab a gateway key of its own, limited to the models it pins. If a server swaps model,
a key made before the swap may still list the old one; see the troubleshooting table.

## Updating a deployment

Build from a clean checkout, so the commit you record is the code that runs. The console
shows its version and commit at the foot of the left-hand rail when the image carries
`src/parley/_build.json` (`{"commit": "...", "commit_date": "..."}`, git-ignored; write it
before the build), and `/api/health` returns it. The event log, the saved configs and the keys
survive a rebuild. A run in flight when the console restarts is resumed by the next worker
from its last event, without repeating a model call that had returned.

## Agent logins

The Overview's Agent logins panel, and Settings → Agent logins, show how the Claude Code and
Codex workers behind an MCP queue gateway are logged in, where the gateway reports it: the method, when the login ends, the last job each answered and the
last authentication error. The workers report every ten minutes and straight after a login
fails; **Check now** reads the latest report. A run will not start while a login is failing,
expired or logged out. Renewing is done on the gateway host by its administrator, never
through the console.

## Backups

The event log is the evidence, so back it up before anything you cannot undo.

```bash
docker exec parley-postgres pg_dump -U parley_owner --no-owner parley | gzip > parley-$(date +%Y%m%d).sql.gz
```

Back up the object store (the `parley_state` volume, or your MinIO bucket) as well. An audit
bundle holds every object an experiment refers to, so exporting each finished experiment is a
second copy of what matters.

### A new migration on an existing database

The schema is applied by the database owner when the volume is first created; the console's own
login cannot run DDL, so a database that predates a migration gets it by hand. The console says
which at start-up (`schema migration … is not applied`). After deploying, apply each one
the console names, in order:

```bash
docker exec parley-postgres psql -v ON_ERROR_STOP=1 -U parley_owner -d parley \
  -f /parley-migrations/003_privacy_annotations.sql
```

Until they are applied, a privacy delete fails at the first table it may not delete from and
removes nothing (it runs in one transaction). SQLite databases apply their migrations themselves.

## Privacy deletion

Audit → privacy delete removes one run's events, scores, submissions and memory rows, the
annotations on the run, its events and its memory items, and every object they point to (event
payloads, blind submissions, memory content).
It needs the admin token, uses the separate admin database login, and is logged before it
happens. Annotations on the source record or a task are not tied to one run and are kept. It is
for privacy or legal requests, not for tidying results.

## Troubleshooting

| What you see | What it means | What to do |
|---|---|---|
| The console keeps asking for a token | 401: no token, a wrong one, or the server's tokens were rotated | Tap the avatar and enter the current token |
| 403 on Save or Keys | The operator token cannot change settings | Use the admin token |
| Preflight: does not offer 'X' to this key | The gateway key lists other models (for example a key made before a model swap) | Set the key's models on the gateway, or retarget the agent |
| Preflight: host reports Y loaded, not X | The server is serving a different model | Pin what is served, or wait for the planned model; never mix within an experiment |
| `transport_error` kind `load_refused` | The server refused to load a model for lack of memory | The harness waits; free memory on the server if it persists |
| Worker stopped after three failed runs | The circuit breaker: an endpoint is down | Check the endpoints, then requeue the failed runs |
| `slow_inference` flags | Replies below the agent's `min_tokens_per_s` | Check for CPU fallback or a stalled GPU |
| Parse failures with `truncated: true` | Replies hit `max_tokens`; reasoning models count their reasoning | Raise the per-round budget for every arm equally |
| Run failed: model mismatch | The server answered with a different model from the pinned one | Intended: the harness never continues on a substitute |
| Claude Code or Codex session routes unavailable in a container | The image has neither CLI nor their logins | Use an MCP queue gateway, or run session populations on a machine that has them |
| Preflight: MCP gateway unreachable | The console cannot reach the gateway's URL | Check `url` (or `url_env`) in the registry and the network path |
| Preflight: a gateway project missing, or its limit too low | The gateway does not know the project, or caps its prompts below what the experiment needs | Add the project on the gateway, or raise its limit |
| Preflight: gateway is draining | A deploy is in progress on the gateway | Wait for it to finish |
| Agent logins says failing, expired or logged out | A worker's login on the gateway has lapsed | The gateway's administrator renews it on that host |
| `bad_request`: prompt over the limit | The prompt is longer than the gateway project's limit or the model's context window | Raise the limit or switch the project to stdin delivery, and requeue; or shorten the context for every arm equally. The harness never cuts a prompt |
| The console gives 502 behind your proxy | `parley-console` is down | `docker logs parley-console`, then `docker compose up -d` |
