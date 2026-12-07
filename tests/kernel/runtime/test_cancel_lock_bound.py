"""reference run 9 (2026-10-21): a stop that can never be answered, and a lost run whose task never ends.

- The driver's cancel (`Runtime.cancel`, backend 618003) waited with no bound for the run-tree lock, held by the run's
  own cancel cleanup (618004), which waited for the `runs` row locked by a unit stuck in a lock cycle. The HTTP cancel
  never answered. Now each lock wait of the cancel unit is bounded ('s 2 s) and a busy tree is
  `StateUnavailable(commit_unknown=False)`: nothing was written, the route answers 503 and the caller may try again.
- The worker's lease-lost handler cancelled the run's task, whose cleanup (`_cancelled` -> `_end_once`, 618004) then
  waited with no bound for that row: the task never ended. Now that cleanup's lock waits are bounded; its refusal is
  logged as "its cancel was not written" (as any failure there), the task ends, and the scanner ends the run.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from execute_harness import Rig
from runtime_harness import GATE_TIMEOUT_S, Ports, RuntimeDb, make_runtime, new_id, principal
from sqlalchemy import select, text

from agentogami.contracts import Scope, StateUnavailable
from agentogami.kernel.runtime.children import lock_tree
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

pytestmark = pytest.mark.postgres


async def _holding(engine, scope, hold, until):
    """A unit that runs `hold(uow)`, then keeps its locks until `until` is set."""
    held = asyncio.Event()

    async def holder():
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            await hold(uow)
            held.set()
            await asyncio.wait_for(until.wait(), GATE_TIMEOUT_S * 3)

    task = asyncio.create_task(holder())
    await asyncio.wait_for(held.wait(), GATE_TIMEOUT_S)
    return task


@pytest.mark.parametrize("held", ["tree", "row"])
def test_cancel_behind_a_held_tree_or_run_row_answers_busy_within_the_bound(runtime_db: RuntimeDb, held: str) -> None:
    """618003's wait: another unit holds the run-tree lock (or the run's row). The cancel answers
    `StateUnavailable(commit_unknown=False)` within the bound and writes nothing. Plant: no lock_timeout in the cancel
    unit (it waits until the holder ends)."""
    session_id = new_id("s-cancel-bound")
    run_id = runtime_db.seed_run(session_id, "running")
    who = principal()
    scope = Scope(client_id="c1", tenant_id="t1")

    async def hold(uow):
        if held == "tree":
            await lock_tree(uow, run_id)
        else:
            await uow.session.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.run_id == run_id).with_for_update())

    async def go(engine):
        until = asyncio.Event()
        holder = await _holding(engine, scope, hold, until)
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            await asyncio.wait_for(make_runtime(engine, Ports()).cancel(run_id, who), GATE_TIMEOUT_S)
        except asyncio.TimeoutError:
            outcome = "still waiting"
        except Exception as error:  # noqa: BLE001 - the test reads it
            outcome = error
        else:
            outcome = None
        waited = loop.time() - started
        until.set()
        await asyncio.gather(holder, return_exceptions=True)
        return outcome, waited

    outcome, waited = runtime_db.run(go)
    assert isinstance(outcome, StateUnavailable) and outcome.commit_unknown is False, outcome
    assert 1.5 <= waited < 6, waited
    row = runtime_db.run_row(run_id)
    assert (row["status"], row["cancel_requested"]) == ("running", False)
    assert runtime_db.events(run_id) == []


def test_lease_lost_task_blocked_on_its_run_row_in_cleanup_still_ends_within_the_bound(
        runtime_db: RuntimeDb, caplog: pytest.LogCaptureFixture) -> None:
    """618004: the lost run's task is cancelled (the worker's `lost`), and its cancel cleanup's fence waits for the
    run's row, held by a unit that never ends. The task still ends, cancelled, within the bound, writes nothing, and
    says why. Plant: no bound on the cleanup unit's lock waits (the task waits as long as the row is held)."""
    rig = Rig(runtime_db, turns=[])

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            await runtime.start(rig.principal(), rig.session_id, "hello", new_id("key"))
            [lease] = await runtime.claim("worker-a", 1)
            entered = asyncio.Event()

            async def body(deps):   # the run is inside a tool call when its lease is lost
                entered.set()
                await asyncio.Event().wait()

            task = asyncio.create_task(runtime.run_body(lease, body))
            await asyncio.wait_for(entered.wait(), GATE_TIMEOUT_S)
            until = asyncio.Event()

            async def hold(uow):   # reference run 9's 617936: the note check's fence, stuck behind the policy lock
                await uow.session.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.run_id == lease.run_id).with_for_update())

            holder = await _holding(engine, lease.scope, hold, until)
            loop = asyncio.get_running_loop()
            started = loop.time()
            task.cancel()   # hosts/worker.py `_run.lost`
            done, _ = await asyncio.wait({task}, timeout=GATE_TIMEOUT_S)
            waited = loop.time() - started
            until.set()
            if not done:
                task.cancel()
            await asyncio.gather(task, holder, return_exceptions=True)
            return bool(done) and task.cancelled(), waited, lease.run_id

    with caplog.at_level(logging.WARNING, logger="agentogami.kernel.runtime.lifecycle"):
        ended, waited, run_id = runtime_db.run(go)
    assert ended, "the lost run's task never ended (reference run 9)"
    assert waited < 6, waited
    assert any("its cancel was not written" in record.getMessage() for record in caplog.records)
    row = runtime_db.run_row(run_id)
    assert row["status"] == "running"   # nothing written: the scanner recovers it (interrupted, or cancelled)
