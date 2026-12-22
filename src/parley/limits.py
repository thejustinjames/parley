"""Per-endpoint and per-model concurrency limits, shared by every adapter in the process.

A gateway key has a cap on requests in flight (some refuse the excess with 429 rather
than queueing), and a llama-server model has one slot. Holding the harness under those
caps is cheaper and more honest than retrying into them.
"""

from __future__ import annotations

import asyncio
import weakref
from contextlib import asynccontextmanager

# Keyed by event loop (an asyncio.Semaphore must not be shared across loops), and each entry keeps
# a weak reference to its loop so entries for finished loops are dropped. Every `asyncio.run` (the
# CLI worker, tests) makes a new loop; without pruning the table only grew.
_SEMAPHORES: dict[tuple[int, str], tuple["weakref.ref[asyncio.AbstractEventLoop]", asyncio.Semaphore]] = {}


def _prune() -> None:
    for k, (ref, _) in list(_SEMAPHORES.items()):
        lp = ref()
        if lp is None or lp.is_closed():
            del _SEMAPHORES[k]


def _sem(key: str, size: int) -> asyncio.Semaphore:
    lp = asyncio.get_running_loop()
    k = (id(lp), key)
    entry = _SEMAPHORES.get(k)
    if entry is None or entry[0]() is not lp:  # a new loop can reuse a dead one's id
        _prune()
        entry = (weakref.ref(lp), asyncio.Semaphore(max(1, size)))
        _SEMAPHORES[k] = entry
    return entry[1]


@asynccontextmanager
async def endpoint_slot(endpoint: str, endpoint_limit: int, model_id: str, model_limit: int | None):
    async with _sem(f"endpoint:{endpoint}", endpoint_limit):
        if model_limit:
            async with _sem(f"model:{endpoint}:{model_id}", model_limit):
                yield
        else:
            yield
