"""Run observers: optional plugins told about a run's life as it happens.

An observer is told when a run starts, before and after every model call, and when the run
ends. It may answer the "before" with notices, and a notice may ask for the run to be held.
The orchestrator, never the observer, writes every notice into the event log and does the
holding, so what a plugin said and what was done about it are evidence like everything else.

Rules the orchestrator keeps, whatever a plugin does:

- An observer can only tighten. A hold pauses the run for a human; nothing an observer says
  can skip a phase, change a prompt, pick another model or alter a stored event.
- A hold is decided by a human. Resuming a held run records an override and carries on from
  the same step; the observer is still told about the call, but a second hold for that step is
  recorded as a notice and not honoured.
- An observer that raises, hangs or is slow cannot fail a run: its errors are logged and
  recorded as an `observer_error` event, and the run continues.
- Observers see metadata, never content: hashes of what a model was shown, never the text.

Plugins are installed packages found through the `parley.observers` entry point group by
`load_observers()`; with none installed or switched on the list is empty and nothing here runs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal, Protocol

log = logging.getLogger("parley.observers")


@dataclass(frozen=True)
class RunInfo:
    run_id: str
    experiment_slug: str
    arm: str
    population: str
    task_id: str
    worker_id: str
    # provider, model_id and agent_id of each agent; no keys, no endpoints.
    agents: tuple[dict, ...] = ()
    kind: str = "study"  # "study" or "consultation"


@dataclass(frozen=True)
class CallInfo:
    step: str
    phase: str
    round: int | None
    agent_id: str
    provider: str
    model_id: str
    context_sha256: str
    # Quarantine flags raised while building the context (override attempts, links removed …).
    flags: tuple[str, ...] = ()


@dataclass
class Notice:
    observer: str
    kind: Literal["notice", "hold"]
    summary: str
    detail: dict = field(default_factory=dict)


class RunObserver(Protocol):
    name: str

    async def run_started(self, run: RunInfo) -> None: ...

    async def before_call(self, run: RunInfo, call: CallInfo) -> list[Notice]: ...

    async def after_call(self, run: RunInfo, call: CallInfo, reply: dict) -> None: ...

    async def run_ended(self, run: RunInfo, status: str, reason: str | None, usage: dict) -> None: ...

    def status(self) -> dict: ...


_loaded: list[RunObserver] | None = None


def loaded_observers() -> list[RunObserver]:
    """The process's observers, loaded once: a plugin may hold a delivery queue and a thread,
    and every orchestrator in the process shares them."""
    global _loaded
    if _loaded is None:
        _loaded = load_observers()
    return _loaded


ENTRY_POINT_GROUP = "parley.observers"


def load_observers() -> list[RunObserver]:
    """The observers this process is configured for.

    A plugin is an installed package that declares an entry point in the `parley.observers`
    group, naming a callable that takes no arguments and returns a RunObserver, or None when its
    own environment variables leave it off. `PARLEY_OBSERVERS=name,name` limits loading to the
    named entry points; `PARLEY_OBSERVERS=none` loads none.
    """
    import os
    from importlib.metadata import entry_points

    wanted = os.environ.get("PARLEY_OBSERVERS", "").strip()
    if wanted.lower() == "none":
        return []
    names = {n.strip() for n in wanted.split(",") if n.strip()} or None
    out: list[RunObserver] = []
    for ep in sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda e: e.name):
        if names is not None and ep.name not in names:
            continue
        # A plugin switched on but misconfigured raises: a worker the operator asked to be watched
        # must not quietly run unwatched.
        observer = ep.load()()
        if observer is not None:
            log.info("run observer loaded: %s", ep.name)
            out.append(observer)
    return out
