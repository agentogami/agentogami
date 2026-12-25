"""T02.31, the renewal loop (runtime-hosts.md section 4 "Defaults": a 30 s lease renewed every 10 s; section 6
T02.31; design section 7.1 "Lease" L561; a stop cancels the run's task).

A `LeaseKeeper` renews one claimed run's lease every `renew_every` seconds, each renewal bounded by the time
the lease has left. A renewal that fails (another generation holds the run, the call outlives the lease, the store
is gone with too little lease left to try again) is a lost lease: one WARNING, the worker's `on_lost` once (it
cancels the run's task), and no renewal after it. A store that is gone while most of the lease is left is a missed
tick, and the next tick renews (H1-05; `test_a_dropped_connection_with_lease_left_is_a_missed_tick`, and the
no-database cases of `test_lease_keeper_missed_tick.py`). A keeper stopped at the end of a segment never reports a
loss, not even for a renewal that was in flight when it stopped and failed after.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from runtime_harness import (
    GATE_TIMEOUT_S,
    NOW,
    Clock,
    Ports,
    RuntimeDb,
    make_runtime,
    principal,
    recover_by_hand,
    wait_until_one_waits_on_a_lock,
)
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import StaleGeneration
from agentogami.kernel.runtime import LeaseKeeper, RunLease, Runtime
from agentogami.kernel.state import tables

pytestmark = pytest.mark.postgres

LEASE_S = 30.0
RENEW_EVERY_S = 0.02  # the tests' renewal period; the host's is 10 s


class CountingRenew:
    """`Runtime.renew` with a record of each call's outcome (`renewed`, or the error's class), set on the
    runtime in its place; `changed` is set after each call."""

    def __init__(self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
        self.inner = runtime.renew
        self.outcomes: list[str] = []
        self.renewed: list[RunLease] = []
        self.changed = asyncio.Event()
        monkeypatch.setattr(runtime, "renew", self)

    async def __call__(self, lease: RunLease) -> RunLease:
        try:
            renewed = await self.inner(lease)
        except BaseException as error:
            self.outcomes.append(type(error).__name__)
            raise
        finally:
            self.changed.set()
        self.outcomes.append("renewed")
        self.renewed.append(renewed)
        return renewed

    async def until(self, done: Callable[[], bool]) -> None:
        while not done():
            self.changed.clear()
            await asyncio.wait_for(self.changed.wait(), timeout=GATE_TIMEOUT_S)


class Worker:
    """The worker's side of a keeper: the run's task (a real task that waits forever) and `on_lost`, which
    records the reason and cancels that task, as the host's worker does."""

    def __init__(self) -> None:
        self.task: asyncio.Task[Any] = asyncio.get_running_loop().create_task(asyncio.Event().wait())
        self.lost: list[str] = []
        self.lost_event = asyncio.Event()

    def on_lost(self, reason: str) -> None:
        self.lost.append(reason)
        self.task.cancel()
        self.lost_event.set()

    async def cancelled(self) -> bool:
        try:
            await asyncio.wait_for(self.task, timeout=GATE_TIMEOUT_S)
        except asyncio.CancelledError:
            pass
        return self.task.cancelled()


def a_claimed_run(db: RuntimeDb) -> str:
    """A run of a client of its own, started and not yet claimed; the client."""
    client = db.new_id("client")
    db.start(principal(client_id=client), db.new_id("session"), "the secret plan", "k-1")
    return client


async def hold_the_row(conn: Any, run_id: str) -> None:
    """Lock the run's row `FOR UPDATE` in `conn`'s open transaction, as another writer would."""
    runs = tables.runs
    await conn.execute(select(runs.c.run_id).where(runs.c.run_id == run_id).with_for_update())


@pytest.mark.parametrize("failure", ["dropped connection", "stale generation", "hang past expiry", "lease ran out"])
def test_renew_failure_stops_worker(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """A renewal that fails is a lost lease: its connection dropped when the lease has too little left to try again
    (`StateUnavailable`; the backend is ended while it waits; with more left it is a missed tick, below), another
    generation claimed the run (`StaleGeneration`), or it hangs
    past the lease's expiry (a timeout: the call is bounded by the time the lease has left). A lease that had
    already run out when the renewal came due is lost as `StaleGeneration`, which is what `renew` would answer,
    and no renewal is attempted (the row is locked here, so one would hang). `on_lost` is called once with
    the error's class, the run's task is cancelled, one WARNING names the run, its generation and the error
    class (never the input), and no renewal is attempted after it."""
    client = a_claimed_run(runtime_db)
    tag = runtime_db.new_id("t0231")
    clock = Clock()
    expected = {"dropped connection": "StateUnavailable", "stale generation": "StaleGeneration",
                "hang past expiry": "TimeoutError", "lease ran out": "StaleGeneration"}[failure]

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        [lease] = await runtime.claim("worker-a", 1)
        counter = CountingRenew(runtime, monkeypatch)
        worker = Worker()
        keeper = LeaseKeeper(runtime, lease, worker.on_lost, renew_every=RENEW_EVERY_S)
        other = runtime_db.engine()
        try:
            async with other.connect() as blocker:
                if failure == "stale generation":
                    await recover_by_hand(other, lease.run_id, lease.generation)
                    other_runtime = make_runtime(other, Ports(), client_id=client, clock=clock)
                    [taken] = await other_runtime.claim("worker-b", 1)
                    assert taken.generation == lease.generation + 2
                else:
                    await hold_the_row(blocker, lease.run_id)
                if failure == "dropped connection":
                    clock.advance(LEASE_S - 1.0)  # one second left: no room for another try (H1-05)
                if failure == "hang past expiry":
                    clock.advance(LEASE_S - 0.3)  # the next renewal has 0.3 s before the lease runs out
                if failure == "lease ran out":
                    clock.advance(LEASE_S)  # the lease runs out at this instant: nothing is left to renew
                keeper.start()
                if failure == "dropped connection":
                    await wait_until_one_waits_on_a_lock(other, tag)
                    await blocker.execute(text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE application_name = :tag AND wait_event_type = 'Lock'"
                    ), {"tag": tag})
                await asyncio.wait_for(worker.lost_event.wait(), timeout=GATE_TIMEOUT_S)
                await blocker.rollback()
            # Several renewal periods later, nothing more was tried.
            await asyncio.sleep(RENEW_EVERY_S * 10)
            await asyncio.wait_for(keeper.stop(), timeout=GATE_TIMEOUT_S)
            return {"lost": worker.lost, "cancelled": await worker.cancelled(), "outcomes": counter.outcomes,
                    "run_id": lease.run_id}
        finally:
            await other.dispose()

    with caplog.at_level(logging.WARNING, logger="agentogami.kernel.runtime"):
        seen = runtime_db.run(go, application_name=tag)
    assert seen["lost"] == [expected]
    assert seen["cancelled"] is True
    assert seen["outcomes"] == {
        "hang past expiry": ["CancelledError"],  # the renewal was in flight when its time ran out
        "lease ran out": [],  # none was started
    }.get(failure, [expected])
    [warning] = [record for record in caplog.records if record.name.startswith("agentogami.kernel.runtime")]
    message = warning.getMessage()
    assert warning.levelno == logging.WARNING
    assert seen["run_id"] in message and "generation 1" in message and expected in message
    assert "the secret plan" not in message


def test_a_dropped_connection_with_lease_left_is_a_missed_tick(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1-05, on a real database: the renewal's backend is ended while it waits on a row lock (`StateUnavailable`)
    and ~30 s of the lease are left. The keeper does not call `on_lost` and the run's task lives; the next tick
    renews again, and this time goes through once the other writer lets go (the lease is extended on the row)."""
    client = a_claimed_run(runtime_db)
    tag = runtime_db.new_id("t0231")
    clock = Clock()

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        [lease] = await runtime.claim("worker-a", 1)
        counter = CountingRenew(runtime, monkeypatch)
        worker = Worker()
        keeper = LeaseKeeper(runtime, lease, worker.on_lost, renew_every=RENEW_EVERY_S)
        other = runtime_db.engine()
        try:
            async with other.connect() as blocker:
                await hold_the_row(blocker, lease.run_id)
                clock.advance(5)  # the lease now runs to 30 s from the claim, 25 s from here
                keeper.start()
                await wait_until_one_waits_on_a_lock(other, tag)
                await blocker.execute(text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE application_name = :tag AND wait_event_type = 'Lock'"
                ), {"tag": tag})
                await counter.until(lambda: counter.outcomes[:1] == ["StateUnavailable"])
                await blocker.rollback()  # the other writer lets go: the next tick's renewal goes through
                await counter.until(lambda: "renewed" in counter.outcomes)
            await asyncio.wait_for(keeper.stop(), timeout=GATE_TIMEOUT_S)
            return {"lost": worker.lost, "alive": not worker.task.done(), "outcomes": counter.outcomes,
                    "latest": keeper.latest}
        finally:
            await other.dispose()
            worker.task.cancel()

    seen = runtime_db.run(go, application_name=tag)
    assert seen["outcomes"][:2] == ["StateUnavailable", "renewed"]
    assert seen["lost"] == [] and seen["alive"] is True
    assert seen["latest"].lease_expires_at == NOW + timedelta(seconds=5 + LEASE_S)


def test_an_on_lost_that_raises_is_logged_not_leaked(
    runtime_db: RuntimeDb, caplog: pytest.LogCaptureFixture
) -> None:
    """`on_lost` is the worker's code. When it raises, the keeper does not end on that exception, which nobody
    would read (Hermes `_interrupt_turn` L126-129 catches the failure of its interrupt): it logs it and ends.
    Here the lease has run out and `on_lost` raises `RuntimeError`: it was called once, the keeper's task is
    done with no exception left on it (`stop` returns instead of raising), and an ERROR with the traceback
    names the run and its generation, after the WARNING of the loss."""
    client = a_claimed_run(runtime_db)
    clock = Clock()

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        [lease] = await runtime.claim("worker-a", 1)
        reasons: list[str] = []
        called = asyncio.Event()

        def on_lost(reason: str) -> None:
            reasons.append(reason)
            called.set()
            raise RuntimeError("the worker could not stop the run")

        keeper = LeaseKeeper(runtime, lease, on_lost, renew_every=RENEW_EVERY_S)
        clock.advance(LEASE_S)
        keeper.start()
        await asyncio.wait_for(called.wait(), timeout=GATE_TIMEOUT_S)
        await asyncio.wait_for(keeper.stop(), timeout=GATE_TIMEOUT_S)  # raises if the task ended on the error
        task = keeper._task  # the test looks at the task itself: an unread exception is logged when it is collected
        assert task is not None
        return {"reasons": reasons, "done": task.done(), "exception": task.exception(), "run_id": lease.run_id}

    with caplog.at_level(logging.WARNING, logger="agentogami.kernel.runtime"):
        seen = runtime_db.run(go)
    assert seen["reasons"] == ["StaleGeneration"]
    assert seen["done"] is True and seen["exception"] is None
    warning, error = [record for record in caplog.records if record.name.startswith("agentogami.kernel.runtime")]
    assert (warning.levelno, error.levelno) == (logging.WARNING, logging.ERROR)
    message = error.getMessage()
    assert seen["run_id"] in message and "generation 1" in message
    assert error.exc_info is not None and error.exc_info[0] is RuntimeError


def test_lease_keeper_renews_until_stopped(runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """While the worker holds the run, the keeper renews every period: `latest` is the last renewed lease,
    on runtime's clock, with the run's `cancel_requested` as of that renewal (02.34's worker reads it there).
    Stopped, it renews no more and never calls `on_lost`."""
    client = a_claimed_run(runtime_db)
    clock = Clock()

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        [lease] = await runtime.claim("worker-a", 1)
        counter = CountingRenew(runtime, monkeypatch)
        worker = Worker()
        keeper = LeaseKeeper(runtime, lease, worker.on_lost, renew_every=RENEW_EVERY_S)
        assert keeper.latest == lease
        clock.advance(5)
        keeper.start()
        await counter.until(lambda: len(counter.renewed) >= 2)
        runs = tables.runs
        async with engine.begin() as conn:
            await conn.execute(update(runs).where(runs.c.run_id == lease.run_id).values(cancel_requested=True))
        await counter.until(lambda: counter.renewed[-1].cancel_requested)
        await asyncio.wait_for(keeper.stop(), timeout=GATE_TIMEOUT_S)
        calls = len(counter.outcomes)
        await asyncio.sleep(RENEW_EVERY_S * 10)
        worker.task.cancel()
        return {"latest": keeper.latest, "last": counter.renewed[-1], "calls": calls, "after": len(counter.outcomes),
                "outcomes": set(counter.outcomes), "lost": worker.lost, "lease": lease}

    seen = runtime_db.run(go)
    assert seen["latest"] == seen["last"]
    assert seen["latest"] == replace(
        seen["lease"], lease_expires_at=NOW + timedelta(seconds=5 + LEASE_S), cancel_requested=True
    )
    assert seen["calls"] == seen["after"] and seen["outcomes"] == {"renewed"}
    assert seen["lost"] == []


def test_stopped_lease_keeper_never_reports_a_loss(runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A keeper stopped at the end of a segment does not report a loss, even when the renewal in flight as it
    stopped then fails (Hermes `DurableTurnLease.refresh_tick`: "a miss observed after stop is not a loss").
    Here the renewal waits on another writer's row lock; the keeper is stopped; the writer then commits a new
    generation, and the renewal misses (`StaleGeneration`) after the stop: `on_lost` is never called."""
    client = a_claimed_run(runtime_db)
    tag = runtime_db.new_id("t0231")
    clock = Clock()

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        [lease] = await runtime.claim("worker-a", 1)
        counter = CountingRenew(runtime, monkeypatch)
        worker = Worker()
        keeper = LeaseKeeper(runtime, lease, worker.on_lost, renew_every=RENEW_EVERY_S)
        other = runtime_db.engine()
        runs = tables.runs
        try:
            async with other.connect() as mover:
                await mover.execute(update(runs).where(runs.c.run_id == lease.run_id).values(
                    status="interrupted", generation=runs.c.generation + 1, resume_requested=True,
                ))
                keeper.start()
                await wait_until_one_waits_on_a_lock(other, tag)  # the renewal waits on the mover's row
                stopping = asyncio.get_running_loop().create_task(keeper.stop())
                await asyncio.sleep(0)  # `stop` runs to its first wait: the keeper is stopped
                await mover.commit()  # the renewal goes on, and misses
                await asyncio.wait_for(stopping, timeout=GATE_TIMEOUT_S)
        finally:
            await other.dispose()
        worker.task.cancel()
        return {"outcomes": counter.outcomes, "lost": worker.lost}

    seen = runtime_db.run(go, application_name=tag)
    assert seen["outcomes"] == ["StaleGeneration"]
    assert seen["lost"] == []


def test_the_end_of_a_run_by_its_own_task_is_not_a_lost_lease(runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run's task commits the end of its run (status, `lease_owner` cleared, the generation unchanged) while a renewal waits
    for the same row. The renewal then matches nothing, but nobody took the run: `on_lost` is not called, so the task goes on
    with what it does after the end (a self-test's host reads the finished answer there; cancelled, the question lost its
    result). The keeper renews no more. A new generation is still a loss (the attack: the test below)."""
    seen = _ended_while_renewing(runtime_db, monkeypatch, closes_segment=True, status="completed", lease_owner=None,
                                 lease_expires_at=None)
    assert seen["outcomes"] == ["SegmentEnded"] and seen["lost"] == [] and seen["alive"] is True


@pytest.mark.parametrize("values", [
    pytest.param({"status": "interrupted", "generation": tables.runs.c.generation + 1}, id="taken by the scanner"),
    pytest.param({"lease_owner": "worker-b"}, id="held by another worker"),
    pytest.param({"status": "cancelled", "lease_owner": None, "lease_expires_at": None}, id="ended by somebody else"),
])
def test_a_run_that_its_own_task_did_not_end_is_still_a_lost_lease(
        runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, values: dict[str, Any]) -> None:
    """The same wait, but the run was taken, or was ended at the same generation by a writer that is not its segment: the
    task is stopped, as before. In the last case the fence that every model and tool admission takes first refuses it too."""
    seen = _ended_while_renewing(runtime_db, monkeypatch, **values)
    assert seen["outcomes"] == ["StaleGeneration"] and seen["lost"] == ["StaleGeneration"] and seen["alive"] is False
    if "status" in values:
        assert seen["fence"] == "StaleGeneration", "nothing more is admitted for this run"


def _ended_while_renewing(runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, *, closes_segment: bool = False,
                          **values: Any) -> dict[str, Any]:
    """A keeper whose renewal waits on the run's row while another transaction writes `values` to it and commits."""
    client = a_claimed_run(runtime_db)
    tag = runtime_db.new_id("ended")

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=Clock())
        [lease] = await runtime.claim("worker-a", 1)
        counter, worker = CountingRenew(runtime, monkeypatch), Worker()
        keeper = LeaseKeeper(runtime, lease, worker.on_lost, renew_every=RENEW_EVERY_S)
        other = runtime_db.engine()
        try:
            async with other.connect() as ender:
                await ender.execute(update(tables.runs).where(tables.runs.c.run_id == lease.run_id).values(**values))
                if closes_segment:   # as the run's own end does, in the same unit
                    await ender.execute(update(tables.run_segments).where(
                        tables.run_segments.c.segment_id == lease.segment_id).values(
                        ended_at=NOW, end_reason=values["status"]))
                keeper.start()
                await wait_until_one_waits_on_a_lock(other, tag)
                await ender.commit()
            assert keeper._task is not None
            await asyncio.wait_for(asyncio.shield(keeper._task), timeout=GATE_TIMEOUT_S)  # it renews no more
            await asyncio.sleep(0)
            alive = not worker.task.done() and not worker.task.cancelling() if hasattr(
                worker.task, "cancelling") else not worker.task.done()
            try:
                async with runtime._units(lease.scope) as uow:
                    await runtime.fence(uow, lease.fence)
                fence = "held"
            except StaleGeneration as refused:
                fence = type(refused).__name__
        finally:
            await keeper.stop()
            await other.dispose()
            worker.task.cancel()
        return {"outcomes": counter.outcomes, "lost": worker.lost, "alive": alive, "fence": fence}

    return runtime_db.run(go, application_name=tag)
