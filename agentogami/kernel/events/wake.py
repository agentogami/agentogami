"""The in-process wake-up of the cursor stream (work item 02.21; state-events.md section 5 row 02.21: "wake-up
in-process after commit, with a 1 s poll fallback"; design section 7.8 L756).

A stream that has caught up waits on its `Wake` handle for up to its poll interval, then reads again. The
outbox notifies the run IDs of a unit of work's events from an `after_commit` hook, so only a commit that
landed wakes anyone (a rollback runs no hook), and a stream in this process sees it at once. A commit made
by another process wakes no one here: the poll finds it. So this module holds nothing durable and
correctness never depends on it; a restart loses nothing.

- `subscribe(run_id)` makes a handle on the running loop and registers it; the stream calls it once,
  before its first read, and `unsubscribe` in its `finally`.
- `Wake.clear()` before each read, then `await Wake.wait(timeout)`: True when notified since the clear,
  False on the timeout. A notify that lands after the clear sets it, so a commit after the read's snapshot
  wakes the next wait; one before the clear is in the read.
- `notify(run_ids)` never blocks and never raises: it sets each handle through its own loop's
  `call_soon_threadsafe`, so it may run on any thread, and a handle whose loop has closed is skipped (the
  tests run a fresh loop per step).

Pattern from hermes-agent@0a374d167 gateway/platforms/api_server.py:_SessionEventQueue (L1148-1179): the
consumer's loop is captured where it subscribes (L1153), a producer hops onto it with
`loop.call_soon_threadsafe`, and a closed loop's `RuntimeError` is suppressed (`enqueue`, L1167-1179); with
changes: the handle carries no event, only "read again" (the events are in the outbox). The coalescing
flag and the per-run registry, emptied when its last subscriber leaves, are
opencode@aec0b9a packages/core/src/event.ts:subscribeDurable (L565-583: a `PubSub.sliding(1)` wake per
subscriber, deleted with the aggregate's set when empty) and its publish after the durable commit
(L354-360).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterable

__all__ = ["CLAIMABLE", "Wake", "notify", "subscribe", "subscribers", "unsubscribe"]

# The name a worker's claim loop subscribes to in place of a run's ID (a run's ID starts with `run_`): the outbox notifies
# it when a commit left a run to claim, whichever run it is.
CLAIMABLE = "claimable"


class Wake:
    """One stream's handle on a run's wake-ups, bound to the loop it was made on."""

    __slots__ = ("run_id", "_event", "_loop")

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self._loop = asyncio.get_running_loop()  # a handle is made on its stream's loop
        self._event = asyncio.Event()

    def clear(self) -> None:
        """Forget the wake-ups so far: the next `wait` waits for a new one."""
        self._event.clear()

    async def wait(self, timeout: float) -> bool:
        """Wait until notified, for up to `timeout` seconds: True if notified, False on the timeout."""
        try:
            await asyncio.wait_for(self._event.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        return True

    def _set(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._event.set)
        except RuntimeError:  # the handle's loop has closed: nobody waits on it any more
            pass


_lock = threading.Lock()  # `notify` may run on another thread than the loops that subscribe
_subscribers: dict[str, set[Wake]] = {}


def subscribe(run_id: str) -> Wake:
    """A new handle for `run_id` on the running loop, registered until `unsubscribe`."""
    handle = Wake(run_id)
    with _lock:
        _subscribers.setdefault(run_id, set()).add(handle)
    return handle


def unsubscribe(handle: Wake) -> None:
    """Remove `handle`; the run's entry goes with its last handle. Unsubscribing twice is harmless."""
    with _lock:
        handles = _subscribers.get(handle.run_id)
        if handles is not None:
            handles.discard(handle)
            if not handles:
                del _subscribers[handle.run_id]


def notify(run_ids: Iterable[str]) -> None:
    """Wake every handle of `run_ids` in this process. Never blocks and never raises."""
    with _lock:
        handles = [handle for run_id in set(run_ids) for handle in _subscribers.get(run_id, ())]
    for handle in handles:
        handle._set()


def subscribers(run_id: str) -> int:
    """How many handles `run_id` has in this process (a stream that ended leaves none)."""
    with _lock:
        return len(_subscribers.get(run_id, ()))
