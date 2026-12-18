"""Share one in-flight lookup between every caller asking for the same document.

The TTL cache only helps once a document has arrived. Until then, N concurrent requests
about the same release - or N runtime questions on a cold cache, which all need the same
official release index - would each open their own connection to the same URL. That is
N times the load on a registry for one answer, and the quickest way to earn a 429.

:class:`SingleFlight` runs the first caller's fetch as a task and lets later callers with
the same key await that task instead. Two properties are load-bearing:

* **One caller giving up does not cancel the others.** Each caller awaits the shared task
  through :func:`asyncio.shield`, so a request whose budget expires (or whose client
  disconnects) withdraws only itself. The fetch keeps running for whoever is still
  waiting, and whatever it stores in the cache still benefits the next request.
* **Nothing outlives its event loop.** An entry is dropped as soon as its task finishes,
  and a task that belongs to another loop is never awaited, so a service reused across
  :func:`asyncio.run` calls (as the test suite does) starts each loop clean.
"""

import asyncio
from collections.abc import Awaitable, Callable, Hashable

__all__ = ["SingleFlight"]


class SingleFlight[K: Hashable, V]:
    """Coalesce concurrent calls that share a key into one execution."""

    __slots__ = ("_inflight",)

    def __init__(self) -> None:
        self._inflight: dict[K, asyncio.Task[V]] = {}

    async def run(self, key: K, work: Callable[[], Awaitable[V]]) -> V:
        """Return ``work()``'s result, sharing it with every concurrent caller of ``key``.

        ``work`` is a factory, so a caller that joins an existing flight never builds a
        request of its own.
        """
        loop = asyncio.get_running_loop()
        task = self._inflight.get(key)
        if task is None or task.done() or task.get_loop() is not loop:
            task = loop.create_task(_awaited(work))
            self._inflight[key] = task
            task.add_done_callback(lambda finished: self._settle(key, finished))
        return await asyncio.shield(task)

    def _settle(self, key: K, task: asyncio.Task[V]) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]
        if not task.cancelled():
            # Mark any exception as retrieved: if every caller withdrew before the task
            # failed, nobody else will read it, and asyncio would log it as unhandled.
            task.exception()

    def __len__(self) -> int:
        """Flights currently in progress."""
        return len(self._inflight)


async def _awaited[V](work: Callable[[], Awaitable[V]]) -> V:
    return await work()
