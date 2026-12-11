"""One write at a time: a single lock for the MCP write tools and the App API.

Rapid writes on a live graph have lost blocks (see `writes.VERIFY_DELAY`), so
writes never overlap: an agent's `write_note` and a phone's journal note queue
behind each other. Reads take no lock.

Both listeners run in one event loop (`_serve_all`), so an `asyncio.Lock` is
enough. It covers this process only: an agent running its own stdio server
writes outside it, which is why a deployment with the App API points every
agent at the one Streamable HTTP server.

The lock is kept per loop: an asyncio lock is bound to the loop that first
waits on it, and tests run many loops in one process.
"""

from __future__ import annotations

import asyncio
import weakref

_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def write_lock() -> asyncio.Lock:
    """The write lock of the running event loop. Not reentrant: take it once,
    around the whole write (checks, write, read-back)."""
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock
