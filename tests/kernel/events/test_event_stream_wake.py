"""The in-process wake-up of the cursor stream (work item 02.21; state-events.md L82: "wake-up in-process after
commit, with a 1 s poll fallback"). The first two tests have no database: the outbox's hook and the stream that
waits on a handle are `test_event_stream.py`. The last one is the exception (Postgres, with that file's
helpers): it pins the order that makes the wake-up lossless, `clear()` before the read.

A handle belongs to the loop it was made on; `notify` sets it through that loop's `call_soon_threadsafe`, so it
may run on another thread, and a closed loop (the tests run a fresh loop per step) is skipped, never an error.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from test_event_stream import PROGRESS, SCOPE, Consumer, Probe, bounded, commit, committed, seqs

from agentogami.kernel.events import wake
from agentogami.kernel.events.stream import EventStream
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.db import run_async


def test_notify_sets_the_runs_handles_from_any_thread_and_clear_resets() -> None:
    """`notify` wakes every handle of the runs it names, and only those, also when called from another
    thread; `clear()` makes the next `wait` wait again, and `wait` returns False on its timeout."""

    async def scenario() -> list[bool]:
        mine, also_mine, other = wake.subscribe("run-a"), wake.subscribe("run-a"), wake.subscribe("run-b")
        try:
            seen = [await mine.wait(0.05)]  # nothing yet
            thread = threading.Thread(target=wake.notify, args=({"run-a", "run-z"},))
            thread.start()
            thread.join()
            seen += [await mine.wait(5.0), await also_mine.wait(5.0), await other.wait(0.05)]
            seen.append(await mine.wait(0.05))  # still set: a wait does not consume it
            mine.clear()
            seen.append(await mine.wait(0.05))
            return seen
        finally:
            for handle in (mine, also_mine, other):
                wake.unsubscribe(handle)

    assert run_async(asyncio.wait_for(scenario(), 10)) == [False, True, True, False, True, False]
    assert (wake.subscribers("run-a"), wake.subscribers("run-b")) == (0, 0)


def test_notify_never_raises_for_a_closed_loop_or_an_unknown_run() -> None:
    """A handle left subscribed on a loop that has since closed is skipped; a run nobody follows is a no-op;
    `unsubscribe` twice is harmless and leaves no entry behind."""

    async def leave_one() -> wake.Wake:
        return wake.subscribe("run-closed")

    stale = run_async(leave_one())  # that loop is closed now
    try:
        assert wake.subscribers("run-closed") == 1
        wake.notify(["run-closed", "run-nobody-follows"])
        wake.notify([])
    finally:
        wake.unsubscribe(stale)
        wake.unsubscribe(stale)
    assert wake.subscribers("run-closed") == 0


@pytest.mark.postgres
def test_commit_after_the_page_wakes_the_next_wait(events_db: Any) -> None:
    """A commit that lands after a read's page was taken, before the stream waits, wakes that wait: the
    stream clears its handle BEFORE the read, so the wake-up of such a commit is still set when the wait
    starts. Cleared after the read, it would erase that wake-up and the event would wait for the poll.
    `poll_s` is 30 s, so a lost wake-up shows as a 5 s timeout."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(engine: AsyncEngine) -> list[int]:
        units = SqlUnitOfWorkFactory(engine)
        probe = Probe(units)

        async def land() -> None:
            await commit(units, run_id, PROGRESS)  # in the first read's unit, after its page

        probe.after_read = land
        consumer = Consumer(EventStream(probe, poll_s=30.0).stream(SCOPE, run_id, 0))
        await consumer.received(2, within=5.0)
        await consumer.stop()
        return seqs(consumer.got)

    assert bounded(events_db, scenario) == [1, 2]
    assert wake.subscribers(run_id) == 0
