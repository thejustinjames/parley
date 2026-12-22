# Run observer plugins: guardrails and monitoring

A run observer is an optional plugin told about a run's life as it happens: when it starts,
before and after every model call, and when it ends. Use one to report runs to a monitoring
system, or to let a guardrail service hold a run for a human before a model call is made.
Parley ships none; a plugin is a package of its own.

## What the orchestrator guarantees, whatever a plugin does

- **A plugin can only tighten.** A hold pauses the run for a human. Nothing a plugin says can
  skip a phase, change a prompt, choose another model or alter a stored event.
- **Every notice is evidence.** Notices are `observer_notice` events, holds `observer_hold`.
  The run's `stop_reason` names the plugin and its reason.
- **A human decides.** Resuming a held run records `observer_override` and carries on from the
  same step. The plugin is still told about the call, but a second hold for that step is a
  notice and is not honoured. A run with an override counts as facilitated, so the primary
  analysis leaves it out by default.
- **A broken plugin cannot fail a run.** An exception, or a hook slower than 30 seconds,
  becomes an `observer_error` event and the run continues.
- **Metadata, never content.** A plugin sees the experiment, arm, population, task id, the
  provider and model of each call, the SHA-256 of the context the model saw and any quarantine
  flags raised while building it (an override attempt in the material, for example), and the
  tokens, cost and outcome. It never sees a prompt, material, answer or key.

## Writing one

Implement the `parley.observers.RunObserver` protocol:

```python
from parley.observers import CallInfo, Notice, RunInfo


class MyObserver:
    name = "my-observer"

    async def run_started(self, run: RunInfo) -> None: ...

    async def before_call(self, run: RunInfo, call: CallInfo) -> list[Notice]:
        # Return [] to let the call go ahead, a Notice(kind="notice", ...) to record something,
        # or a Notice(kind="hold", ...) to pause the run for a human before the call.
        return []

    async def after_call(self, run: RunInfo, call: CallInfo, reply: dict) -> None: ...

    async def run_ended(self, run: RunInfo, status: str, reason: str | None, usage: dict) -> None: ...

    def status(self) -> dict:
        # Shown in GET /api/status and GET /api/swarm/status. No secrets.
        return {"enabled": True}


def from_env():
    """Called once per process. Return None when this plugin's own settings leave it off;
    raise when it is switched on but misconfigured, so a worker never runs unwatched by
    mistake."""
    return MyObserver()
```

Declare the factory in the plugin package's `pyproject.toml`:

```toml
[project.entry-points."parley.observers"]
my-observer = "my_package.observer:from_env"
```

Install the package next to Parley. Every installed plugin loads unless `PARLEY_OBSERVERS`
names a subset (`PARLEY_OBSERVERS=my-observer`) or is `none`.

A plugin that talks to a remote service should not block a run on it unless it is meant to
gate calls: queue its events and send them from a background task or thread, and decide for
itself what happens when the service cannot be reached.

## Not covered

- Model judges are not reported to observers: they are evaluation, not the run, and their
  prompts carry the answer key's rubric.
- A worker runs many runs in one process; tell them apart by `run_id`, not by process.
