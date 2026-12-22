"""One event loop on a thread of its own, for work the console starts in-process.

A run is mostly waiting on models, but not only: database calls are synchronous, code tests run
a subprocess and object writes touch the disk. On the console's own event loop each of those
stalls every request until it returns. Runs started from the console (the in-process worker
and consultations) run here instead; the console waits on them without blocking.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None


def loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _lock:
        if _loop is None or _loop.is_closed():
            new = asyncio.new_event_loop()
            ready = threading.Event()

            def serve() -> None:
                asyncio.set_event_loop(new)
                new.call_soon(ready.set)
                new.run_forever()

            threading.Thread(target=serve, name="parley-background", daemon=True).start()
            ready.wait()
            _loop = new
        return _loop


def submit(coro) -> concurrent.futures.Future:
    """Run a coroutine on the background loop; the returned future may be awaited from any loop
    with `asyncio.wrap_future`."""
    return asyncio.run_coroutine_threadsafe(coro, loop())
