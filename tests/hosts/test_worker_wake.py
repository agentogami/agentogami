"""A run saved in the worker's own process is claimed at once: its commit wakes the claim loop, and the look every
`claim_every_s` stays as the fallback (`agentogami/hosts/worker.py`, `agentogami/kernel/events/wake.py`).

The wake-up only shortens the wait. A run is still taken by the one claim (its row lock and lease), so a wake-up that finds
nothing, or none at all, changes timing only.

The first tests run on a loop whose clock is the test's: when nothing is ready it jumps to the next timer, so a time below is
exact and no test sleeps. The last ones use the real runtime on Postgres.
"""

from __future__ import annotations

import asyncio
import selectors
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from test_worker_scanner import (  # noqa: F401 - its import also puts the runtime harness on the path
    Rig,
    RuntimeDb,
    Turn,
    deployment,
    start_run,
    status_is,
    until,
    worker,
    worker_db,
)

from agentogami.contracts import RunStatus
from agentogami.hosts.worker import Worker
from agentogami.kernel.events import wake


class _JumpingSelector(selectors.SelectSelector):
    """Never waits: it moves its loop's clock on by the time it was asked to wait."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def select(self, timeout: float | None = None) -> list[Any]:
        assert timeout is not None, "nothing is scheduled: the loop would wait for ever"
        ready = super().select(0)
        if not ready:
            self.now += max(0.0, timeout)
        return ready


def on_test_clock(scenario: Callable[[], Awaitable[Any]]) -> Any:
    selector = _JumpingSelector()
    loop = asyncio.SelectorEventLoop(selector)
    loop.time = lambda: selector.now  # type: ignore[method-assign]
    try:
        return loop.run_until_complete(scenario())
    finally:
        loop.close()


class Store:
    """The runs that wait for a worker, as the runtime's claim sees them, and when each look and each pick-up happened."""

    def __init__(self, *, claim_takes: float = 0.0, run_takes: float = 0.0) -> None:
        self.waiting: list[str] = []
        self.looks: list[float] = []
        self.picked: dict[str, float] = {}
        self._claim_takes, self._run_takes = claim_takes, run_takes

    async def _claim_for_worker(self, worker_id: str, n: int) -> list[Any]:
        self.looks.append(round(asyncio.get_running_loop().time(), 3))
        taken, self.waiting = self.waiting[:n], self.waiting[n:]
        if self._claim_takes:
            await asyncio.sleep(self._claim_takes)
        return [SimpleNamespace(run_id=run_id, generation=1, segment_id="seg") for run_id in taken]

    async def execute(self, lease: Any) -> None:
        self.picked[lease.run_id] = round(asyncio.get_running_loop().time(), 3)
        if self._run_takes:
            await asyncio.sleep(self._run_takes)

    def save(self, *run_ids: str, here: bool = True) -> None:
        """Committed runs; `here` is False for a commit of another process, which wakes nobody in this one."""
        self.waiting.extend(run_ids)
        if here:
            for _ in run_ids:
                wake.notify([wake.CLAIMABLE])


def claiming(store: Store, **overrides: Any) -> Worker:
    runtime: Any = store
    return Worker(runtime, **{"claim_every_s": 1.0, "renew_every_s": 1000.0, "drain_s": 60.0, **overrides})


def test_a_run_saved_in_this_process_is_picked_up_without_waiting_for_the_next_look() -> None:
    store = Store()

    async def go() -> None:
        looking = claiming(store)
        looking.start()
        await asyncio.sleep(0.3)  # the first look found nothing; the next one is due at 1.0
        store.save("run-a")
        await asyncio.sleep(2)
        await looking.stop()

    on_test_clock(go)
    assert store.picked == {"run-a": 0.3}


def test_a_run_saved_by_another_process_is_picked_up_at_the_next_look() -> None:
    store = Store()

    async def go() -> None:
        looking = claiming(store)
        looking.start()
        await asyncio.sleep(0.3)
        store.save("run-a", here=False)
        await asyncio.sleep(2)
        await looking.stop()

    on_test_clock(go)
    assert store.picked == {"run-a": 1.0}


def test_a_wake_up_with_nothing_to_claim_is_one_look_and_no_spin() -> None:
    """Another worker took the run first: this one looks once, finds nothing and goes back to its look every second."""
    store = Store()

    async def go() -> None:
        looking = claiming(store)
        looking.start()
        await asyncio.sleep(0.3)
        wake.notify([wake.CLAIMABLE])
        await asyncio.sleep(3.2)
        await looking.stop()

    on_test_clock(go)
    assert store.looks == [0.0, 0.3, 1.3, 2.3, 3.3]
    assert store.picked == {}


def test_many_runs_saved_at_once_are_one_look_and_a_full_worker_does_not_look() -> None:
    store = Store(run_takes=10.0)

    async def go() -> None:
        looking = claiming(store, claim_limit=4)
        looking.start()
        await asyncio.sleep(0.3)
        store.save(*(f"run-{index}" for index in range(20)))
        await asyncio.sleep(0.2)
        assert len(looking.running) == 4
        store.save(*(f"late-{index}" for index in range(20)))  # every slot is taken
        await asyncio.sleep(3)
        await looking.stop()

    on_test_clock(go)
    assert store.looks == [0.0, 0.3]
    assert store.picked == {f"run-{index}": 0.3 for index in range(4)}


def test_a_run_saved_while_the_worker_looks_is_found_by_one_more_look() -> None:
    """The look had already read the store: its wake-up is kept, and however many came, it is one look."""
    store = Store(claim_takes=0.05)

    async def go() -> None:
        looking = claiming(store)
        looking.start()
        await asyncio.sleep(0.02)
        store.save("run-a", "run-b", "run-c")
        await asyncio.sleep(0.5)
        await looking.stop()

    on_test_clock(go)
    assert store.looks == [0.0, 0.05]
    assert store.picked == {"run-a": 0.1, "run-b": 0.1, "run-c": 0.1}


def test_a_stopping_worker_ignores_the_wake_up() -> None:
    """It stops at once, not at its next look, and claims nothing more; a stopped worker leaves no handle behind."""
    store = Store(run_takes=2.0)

    async def go() -> float:
        loop = asyncio.get_running_loop()
        looking = claiming(store)
        looking.start()
        await asyncio.sleep(0.3)
        store.save("run-a")
        await asyncio.sleep(0.1)
        stopping = loop.create_task(looking.stop())  # it drains run-a, which ends at 2.3
        await asyncio.sleep(0.1)
        store.save("run-b")
        await stopping
        return round(loop.time(), 3)

    assert on_test_clock(go) == 2.3
    assert store.looks == [0.0, 0.3]
    assert store.waiting == ["run-b"]
    assert wake.subscribers(wake.CLAIMABLE) == 0


def test_an_idle_worker_stops_without_waiting_for_its_next_look() -> None:
    async def go() -> float:
        looking = claiming(Store())
        looking.start()
        await asyncio.sleep(0.3)
        await looking.stop()
        return round(asyncio.get_running_loop().time(), 3)

    assert on_test_clock(go) == 0.3


# --- the real runtime ------------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_two_workers_woken_by_one_saved_run_run_it_once(worker_db: RuntimeDb) -> None:  # noqa: F811
    """Neither worker looks by itself within this test, so only the commit's wake-up can start the run; the claim gives it
    to one of them."""
    rig = Rig(worker_db, [Turn(text="done")])

    async def go(engine: AsyncEngine) -> str:
        async with deployment(rig, engine) as runtime:
            both = [worker(runtime, worker_id=name, claim_every_s=3600.0) for name in ("worker-a", "worker-b")]
            for each in both:
                each.start()
            try:
                await asyncio.sleep(0.2)  # their first look is over
                run_id = await start_run(runtime, rig, "hello")
                await until(status_is(engine, run_id, RunStatus.COMPLETED.value), "the woken worker to finish the run")
            finally:
                for each in both:
                    await each.stop()
        return run_id

    run_id = worker_db.run(go)
    assert [segment["generation"] for segment in worker_db.segments(run_id)] == [1]
    assert worker_db.run_row(run_id)["generation"] == 1
