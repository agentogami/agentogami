"""T02.23: exporters (work item 02.23; state-events.md section 4 L41, the port `Exporter.export(batch)`, and
section 5 row 02.23; section 6 T02.23 and the A4 exporter row; design section 4.3 L319, section 7.8 L751-759 and I12).

The outbox relay (`agentogami.kernel.events.relay.OutboxRelay`) is one pass of three steps, with one advisory lock
held across them and no transaction open across the export:

1. read: one short unit of work under `Scope.system(client_id)` selects up to `batch_size` committed rows with
   `exported_at IS NULL`, by (`run_id`, `seq`), and commits;
2. export: `exporter.export(batch)` under `asyncio.wait_for`, with no unit of work open;
3. mark: one short unit of work sets `exported_at` on the batch's rows.

An exporter that raises or times out marks nothing and the relay backs off; a failure between export and mark
leaves the rows unmarked, so the batch is sent again: at least once, in seq order per run, never dropped and never
skipped. An exporter being down changes no emit (I12): the producer is the outbox insert itself.

The fault exporter (`agentogami.testing.fakes.exporter.FaultExporter`) is the scripted exporter these tests drive.
A secret-shaped test value is built in pieces, so the source holds no literal key.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from agentogami.contracts import Event, EventDraft, EventType, Exporter, Scope
from agentogami.kernel.events.exporters import LogExporter
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.events.relay import (
    BATCH_SIZE,
    EXPORT_TIMEOUT_S,
    IDLE_S,
    MAX_BACKOFF_S,
    OutboxLag,
    OutboxRelay,
    backoff_s,
    lock_name,
    outbox_lag,
)
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine
from agentogami.kernel.state.advisory import advisory_lock
from agentogami.kernel.state.engine import ISOLATION_LEVEL
from agentogami.testing.fakes.exporter import ExporterDown, FaultExporter

ANTHROPIC_KEY = "sk-ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)


def draft(run_id: str, payload: dict[str, Any] | None = None) -> EventDraft:
    return EventDraft(type=EventType.PROGRESS_NOTICE, run_id=run_id, segment_id=None, op_id=None, attempt_id=None, payload=payload or {})


def make_event(run_id: str, seq: int) -> Event:
    return Event(
        schema_version=1, event_id=f"{run_id}-{seq}", seq=seq, ts=NOW, type=EventType.PROGRESS_NOTICE, client_id="c1",
        session_id="s1", run_id=run_id, segment_id=None, root_run_id=run_id, parent_run_id=None, op_id=None,
        attempt_id=None, payload={},
    )


async def emit_units(engine: AsyncEngine, scope: Scope, plan: Sequence[Sequence[str]], extra: dict[str, Any] | None = None) -> None:
    """One committed control unit per entry of `plan`, emitting one event per run id in it (`n` counts them)."""
    units = SqlUnitOfWorkFactory(engine)
    n = 0
    for run_ids in plan:
        async with units(scope) as uow:
            for run_id in run_ids:
                n += 1
                emit(uow, draft(run_id, {"n": n, **(extra or {})}))


def run_bounded(events_db: Any, go: Callable[[AsyncEngine], Any], bound: float = 30.0) -> Any:
    """`events_db.run(go)` with a deadline, so a relay that waits on an exporter forever fails the test instead of
    hanging the suite."""
    return events_db.run(lambda engine: asyncio.wait_for(go(engine), timeout=bound))


def heap_order_engine(events_db: Any) -> AsyncEngine:
    """An engine whose sessions may not use an index, so a query with no ORDER BY returns rows in heap (insert)
    order: the order a relay gets is then the one it asked for, never the one a plan happens to give."""
    url = events_db.schema.url
    options = f"{url.query['options']} -cenable_indexscan=off -cenable_bitmapscan=off -cenable_indexonlyscan=off"
    return create_async_engine(url.update_query_dict({"options": options}), poolclass=NullPool, isolation_level=ISOLATION_LEVEL)


async def until(predicate: Callable[[], bool], what: str, bound: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + bound
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


async def stop_task(task: asyncio.Future[Any]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def scalar(engine: AsyncEngine, sql: str, **params: Any) -> Any:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def unexported(engine: AsyncEngine, client_id: str) -> int:
    return int(await scalar(engine, "SELECT count(*) FROM outbox_events WHERE client_id = :c AND exported_at IS NULL", c=client_id))


async def outbox_ids(engine: AsyncEngine, client_id: str) -> list[tuple[str, str, int]]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text("SELECT event_id, run_id, seq FROM outbox_events WHERE client_id = :c ORDER BY run_id, seq"), {"c": client_id}
        )
        return [(event_id, run_id, seq) for event_id, run_id, seq in found]


@asynccontextmanager
async def mark_refused(engine: AsyncEngine, client_id: str) -> AsyncIterator[None]:
    """While open, an UPDATE of this client's outbox rows fails in the database: the relay's mark step breaks
    after its export succeeded ("kill between export and mark"). The trigger is dropped on exit."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE OR REPLACE FUNCTION refuse_outbox_mark() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'the test refuses this mark'; END $$"
            )
        )
        await conn.execute(
            text(
                "CREATE TRIGGER trg_refuse_outbox_mark BEFORE UPDATE ON outbox_events FOR EACH ROW "
                f"WHEN (OLD.client_id = '{client_id}') EXECUTE FUNCTION refuse_outbox_mark()"
            )
        )
    try:
        yield
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER IF EXISTS trg_refuse_outbox_mark ON outbox_events"))


class ProbingExporter(FaultExporter):
    """A fault exporter that also asks the database, during each call, how many of the batch's rows are already
    marked exported: the answer must always be 0, because a row is marked only after its export succeeded."""

    def __init__(self, engine: AsyncEngine, *script: Any) -> None:
        super().__init__(*script)
        self._engine = engine
        self.marked_during_call: list[int] = []

    async def export(self, batch: Sequence[Event]) -> None:
        marked = await scalar(
            self._engine,
            "SELECT count(*) FROM outbox_events WHERE event_id = ANY(CAST(:ids AS text[])) AND exported_at IS NOT NULL",
            ids=[event.event_id for event in batch],
        )
        self.marked_during_call.append(int(marked))
        await super().export(batch)


# ---------------------------------------------------------------------------------------------
# The fault exporter
# ---------------------------------------------------------------------------------------------


def test_fault_exporter_follows_its_script_repeats_the_last_mode_and_recovers() -> None:
    """The scripted exporter of the A4 case: `("raise", "hang")` is down, raising and then hanging; the last mode
    repeats; `recover()` makes every later call deliver. It records every attempt, and only a delivered batch is
    `received`."""

    async def scenario() -> None:
        exporter = FaultExporter("raise", "hang")
        first, second = (make_event("r1", 1),), (make_event("r1", 1), make_event("r1", 2))

        with pytest.raises(ExporterDown):
            await exporter.export(first)
        hung = asyncio.ensure_future(exporter.export(second))
        await until(lambda: exporter.hanging, "the second call to hang")
        assert not hung.done()
        hung.cancel()  # what the relay's timeout does
        with pytest.raises(asyncio.CancelledError):
            await hung
        assert not exporter.hanging
        assert exporter.received == []  # nothing was delivered while it was down

        third = asyncio.ensure_future(exporter.export(first))  # the last mode repeats: hangs again
        await until(lambda: exporter.hanging, "the third call to hang")
        third.cancel()
        with pytest.raises(asyncio.CancelledError):
            await third

        exporter.recover()
        await exporter.export(second)
        assert exporter.received == [second]
        assert [(mode, [e.seq for e in batch]) for mode, batch in exporter.attempts] == [
            ("raise", [1]), ("hang", [1, 2]), ("hang", [1]), ("ok", [1, 2]),
        ]
        assert [e.seq for e in exporter.delivered] == [1, 2]

    asyncio.run(scenario())


def test_fault_exporter_with_no_script_delivers_and_refuses_an_unknown_mode() -> None:
    async def scenario() -> None:
        exporter = FaultExporter()
        await exporter.export([make_event("r1", 1)])
        assert [e.seq for e in exporter.delivered_for("r1")] == [1]
        assert isinstance(exporter, Exporter)  # the contracts port: `async export(batch)`
        with pytest.raises(ValueError, match="mode"):
            FaultExporter("explode")  # type: ignore[arg-type]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------------------------
# The relay's arguments and backoff
# ---------------------------------------------------------------------------------------------


def test_relay_constants_are_the_cited_values() -> None:
    """Hermes `_DRAIN_BATCH` 256 (agent/monitoring/emitter.py L21); reference `storage_timeout_seconds` 60.0
    (stored_content_service.py L815); the stream's 1 s poll (spec 02.21); the backoff cap is ours."""
    assert (BATCH_SIZE, EXPORT_TIMEOUT_S, IDLE_S, MAX_BACKOFF_S) == (256, 60.0, 1.0, 60.0)


def test_backoff_doubles_from_the_base_to_the_cap_and_the_exponent_stops_at_11() -> None:
    """`min(max, base * 2**min(failures, 11))`."""
    assert [backoff_s(n, 0.5, 60.0) for n in range(9)] == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
    assert backoff_s(11, 1.0, 10**9) == 2048.0
    assert backoff_s(12, 1.0, 10**9) == 2048.0  # the exponent stops at 11
    assert backoff_s(10_000, 1.0, 10**9) == 2048.0


def test_relay_refuses_bad_arguments() -> None:
    engine = make_engine("postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test", pooled=False)
    units, exporter = SqlUnitOfWorkFactory(engine), FaultExporter()
    OutboxRelay(units, exporter, "c1")  # the defaults are valid
    for options in ({"batch_size": 0}, {"export_timeout_s": 0}, {"idle_s": -1.0}, {"base_backoff_s": -1.0}, {"max_backoff_s": 0}):
        with pytest.raises(ValueError):
            OutboxRelay(units, exporter, "c1", **options)
    for options in ({"batch_size": True}, {"batch_size": 2.5}, {"export_timeout_s": "60"}):
        with pytest.raises(TypeError):
            OutboxRelay(units, exporter, "c1", **options)
    with pytest.raises(ValueError):
        OutboxRelay(units, exporter, "")
    with pytest.raises(TypeError):
        OutboxRelay(units, object(), "c1")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        OutboxRelay(object(), exporter, "c1")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------------------------
# T02.23
# ---------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_exporter_at_least_once_in_seq_order(events_db: Any) -> None:
    """Two runs, events interleaved over four control units. The exporter raises on the first pass and hangs
    (times out) on the second, then recovers; a mark that breaks after a good export makes the batch go again.
    Every event is delivered, in seq order per run, and none was marked before its successful export."""
    client = events_db.new_id("client")
    r1, r2 = events_db.add_run(client_id=client)["run_id"], events_db.add_run(client_id=client)["run_id"]
    scope = Scope(client_id=client, tenant_id="t1")

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        exporter = ProbingExporter(engine, "raise", "hang")
        relay_engine = heap_order_engine(events_db)  # the relay's order must come from its ORDER BY, not from a plan
        relay = OutboxRelay(SqlUnitOfWorkFactory(relay_engine), exporter, client, batch_size=4, export_timeout_s=0.3)
        await emit_units(engine, scope, [[r1, r2, r1], [r2, r2], [r1], [r2, r1, r1]])  # r1: 5 events, r2: 4
        seen: dict[str, Any] = {"ids": await outbox_ids(engine, client)}

        seen["down"] = [await relay.run_once(), await relay.run_once()]  # raises; hangs until the timeout
        seen["failures"] = relay.failures
        seen["unexported_while_down"] = await unexported(engine, client)
        seen["hanging_after_timeout"] = exporter.hanging

        exporter.recover()
        async with mark_refused(engine, client):  # the export is delivered, then the mark breaks
            with pytest.raises(DBAPIError):
                await relay.run_once()
        seen["unexported_after_broken_mark"] = await unexported(engine, client)

        seen["exported"] = []
        while count := await relay.run_once():  # the same batch goes again, then the rest
            seen["exported"].append(count)
        seen["unexported_at_end"] = await unexported(engine, client)
        seen["failures_at_end"] = relay.failures
        seen["exporter"] = exporter
        await relay_engine.dispose()
        return seen

    seen = run_bounded(events_db, go)
    exporter: ProbingExporter = seen["exporter"]
    everything = seen["ids"]
    assert len(everything) == 9

    # Down: nothing marked, and the same rows go again in the same order.
    assert seen["down"] == [0, 0] and seen["failures"] == 2
    assert seen["unexported_while_down"] == 9 and seen["hanging_after_timeout"] is False
    modes = [mode for mode, _ in exporter.attempts]
    assert modes == ["raise", "hang", "ok", "ok", "ok", "ok"]
    first, again = exporter.attempts[0][1], exporter.attempts[1][1]
    assert first == again and len(first) == 4

    # A broken mark leaves every row unmarked; the batch is delivered again, never lost.
    assert seen["unexported_after_broken_mark"] == 9
    assert exporter.received[0] == exporter.received[1] == first
    assert seen["exported"] == [4, 4, 1]
    assert seen["unexported_at_end"] == 0 and seen["failures_at_end"] == 0

    # Never before the export succeeded, in any call.
    assert exporter.marked_during_call == [0] * len(exporter.attempts)

    # Every event arrived, and per run the events first arrive in seq order with no gap.
    delivered_ids = {event.event_id for event in exporter.delivered}
    assert delivered_ids == {event_id for event_id, _, _ in everything}
    for run_id in (r1, r2):
        firsts: list[int] = []
        for event in exporter.delivered_for(run_id):
            if event.seq not in firsts:
                firsts.append(event.seq)
        assert firsts == list(range(1, len(firsts) + 1)) and len(firsts) == (5 if run_id == r1 else 4)
    for batch in exporter.received:  # each batch is by (run_id, seq)
        assert [(e.run_id, e.seq) for e in batch] == sorted((e.run_id, e.seq) for e in batch)
    assert len(exporter.delivered) == 9 + 4  # the resent batch is the only repeat


@pytest.mark.postgres
def test_relay_holds_no_control_transaction(events_db: Any) -> None:
    """The exporter blocks forever. While `run_once` waits in export, a control unit for the same run emits a
    new event (it takes the run's sequence lock) and commits within a short bound, and the relay's database
    session is `idle`: no transaction, so nothing is `idle in transaction`."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]
    scope = Scope(client_id=client, tenant_id="t1")
    app = f"relay-{client}"

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        relay_engine = create_async_engine(
            events_db.schema.url, poolclass=NullPool, isolation_level=ISOLATION_LEVEL, connect_args={"application_name": app}
        )
        exporter = FaultExporter("hang")
        relay = OutboxRelay(SqlUnitOfWorkFactory(relay_engine), exporter, client, export_timeout_s=60.0)
        await emit_units(engine, scope, [[run_id]])
        task = asyncio.ensure_future(relay.run_once())
        seen: dict[str, Any] = {}
        try:
            await until(lambda: exporter.hanging, "the exporter to be called")
            started = time.monotonic()
            await asyncio.wait_for(emit_units(engine, scope, [[run_id]]), timeout=5)  # needs the run's sequence lock
            seen["emit_took_s"] = time.monotonic() - started
            async with engine.connect() as conn:
                found = await conn.execute(
                    text("SELECT state, xact_start FROM pg_stat_activity WHERE application_name = :app"), {"app": app}
                )
                seen["sessions"] = [tuple(row) for row in found]
            seen["task_done"] = task.done()
        finally:
            await stop_task(task)
            await relay_engine.dispose()
        seen["unexported"] = await unexported(engine, client)
        return seen

    seen = run_bounded(events_db, go)
    assert seen["task_done"] is False  # still waiting in export
    assert seen["emit_took_s"] < 5
    assert seen["sessions"] == [("idle", None)]  # the advisory lock's connection, and no other, no transaction
    assert events_db.seqs(run_id) == [1, 2]  # the emit committed behind the relay's pass
    assert seen["unexported"] == 2


@pytest.mark.postgres
def test_exporter_down_never_delays_emit(events_db: Any) -> None:
    """The events-level A4 case: with the exporter raising and then hanging, a sequence of emits commits with the
    same rows and seqs as with a healthy exporter, and none of them waits on it (I12)."""
    down, healthy = events_db.new_id("client-down"), events_db.new_id("client-ok")
    runs = {client: events_db.add_run(client_id=client)["run_id"] for client in (down, healthy)}
    emits = 12

    async def sequence(engine: AsyncEngine, client: str, indices: range) -> list[float]:
        """One committed control unit per index, each bounded: an emit that waited on an exporter would time out."""
        scope, durations = Scope(client_id=client, tenant_id="t1"), []
        for i in indices:
            started = time.monotonic()
            await asyncio.wait_for(emit_units(engine, scope, [[runs[client]]], {"i": i}), timeout=10)
            durations.append(time.monotonic() - started)
        return durations

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)
        down_exporter, ok_exporter = FaultExporter("raise", "hang"), FaultExporter()
        relays = [
            OutboxRelay(units, down_exporter, down, export_timeout_s=60.0, idle_s=0.01, base_backoff_s=0.01, max_backoff_s=0.05),
            OutboxRelay(units, ok_exporter, healthy, idle_s=0.01),
        ]
        stop = asyncio.Event()
        tasks = [asyncio.ensure_future(relay.run_relay(stop)) for relay in relays]
        seen: dict[str, Any] = {}
        try:
            for client in (down, healthy):  # one event each, so both relays have something to export
                await sequence(engine, client, range(0, 1))
            await until(lambda: down_exporter.hanging, "the down exporter to hang")
            seen["down_durations"] = await sequence(engine, down, range(1, emits))  # while it hangs
            seen["ok_durations"] = await sequence(engine, healthy, range(1, emits))
            await until(lambda: len(ok_exporter.delivered) == emits, "the healthy exporter to receive every event")
            for _ in range(500):  # its last mark commits a moment after the last export
                if await unexported(engine, healthy) == 0:
                    break
                await asyncio.sleep(0.01)
            seen["still_hanging"] = down_exporter.hanging
        finally:
            for task in tasks:
                await stop_task(task)
        seen["down_exporter"], seen["ok_exporter"] = down_exporter, ok_exporter
        seen["down_unexported"] = await unexported(engine, down)
        seen["ok_unexported"] = await unexported(engine, healthy)
        return seen

    seen = run_bounded(events_db, go)

    def shape(run_id: str) -> list[tuple[int, str, int]]:
        return [(row["seq"], row["type"], row["payload"]["i"]) for row in events_db.rows(run_id)]

    assert shape(runs[down]) == shape(runs[healthy]) == [(i + 1, "progress.notice", i) for i in range(emits)]
    assert seen["still_hanging"] is True
    assert [mode for mode, _ in seen["down_exporter"].attempts][:2] == ["raise", "hang"]
    assert seen["down_exporter"].received == [] and seen["down_unexported"] == emits
    assert seen["ok_unexported"] == 0 and len(seen["ok_exporter"].delivered) == emits
    assert max(seen["down_durations"]) < 5 and max(seen["ok_durations"]) < 5  # a bound on "never waited"


@pytest.mark.postgres
def test_second_relay_does_nothing_while_first_holds_the_lock(events_db: Any) -> None:
    """One relay per client: while the first is in its pass (exporting), a second pass for the same client takes
    no lock, exports nothing and returns 0; another client's relay is unaffected; the lock goes with the first."""
    one, other = events_db.new_id("client"), events_db.new_id("client")
    runs = {client: events_db.add_run(client_id=client)["run_id"] for client in (one, other)}

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)
        await emit_units(engine, Scope(client_id=one, tenant_id="t1"), [[runs[one]], [runs[one]]])
        await emit_units(engine, Scope(client_id=other, tenant_id="t1"), [[runs[other]]])
        first_exporter, second_exporter, other_exporter = FaultExporter("hang"), FaultExporter(), FaultExporter()
        first = OutboxRelay(units, first_exporter, one, export_timeout_s=60.0)
        second = OutboxRelay(units, second_exporter, one)
        elsewhere = OutboxRelay(units, other_exporter, other)
        task = asyncio.ensure_future(first.run_once())
        seen: dict[str, Any] = {}
        try:
            await until(lambda: first_exporter.hanging, "the first relay to be exporting")
            seen["second_while_locked"] = await second.run_once()
            seen["other_client"] = await elsewhere.run_once()
        finally:
            await stop_task(task)
        seen["unexported_after_cancel"] = await unexported(engine, one)
        seen["second_after"] = await second.run_once()  # the cancelled pass released the lock
        seen["unexported_at_end"] = await unexported(engine, one)
        seen["first_attempts"] = len(first_exporter.attempts)
        seen["second_attempts"] = [len(batch) for _, batch in second_exporter.attempts]
        seen["other_delivered"] = len(other_exporter.delivered)
        return seen

    seen = run_bounded(events_db, go)
    assert seen["second_while_locked"] == 0
    assert seen["other_client"] == 1 and seen["other_delivered"] == 1
    assert seen["unexported_after_cancel"] == 2
    assert seen["second_after"] == 2 and seen["unexported_at_end"] == 0
    assert seen["first_attempts"] == 1
    assert seen["second_attempts"] == [2]  # nothing at all while the first held the lock; then one batch of two


@pytest.mark.postgres
def test_relay_reads_every_tenant_of_its_client_only(events_db: Any) -> None:
    """Two tenants of client A are both exported, in one pass; client B's rows are untouched."""
    a, b = events_db.new_id("client-a"), events_db.new_id("client-b")
    run_a1 = events_db.add_run(client_id=a, tenant_id="t1")["run_id"]
    run_a2 = events_db.add_run(client_id=a, tenant_id="t2")["run_id"]
    run_b = events_db.add_run(client_id=b, tenant_id="t1")["run_id"]

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        await emit_units(engine, Scope(client_id=a, tenant_id="t1"), [[run_a1, run_a1]])
        await emit_units(engine, Scope(client_id=a, tenant_id="t2"), [[run_a2, run_a2, run_a2]])
        await emit_units(engine, Scope(client_id=b, tenant_id="t1"), [[run_b, run_b]])
        exporter = FaultExporter()
        relay = OutboxRelay(SqlUnitOfWorkFactory(engine), exporter, a)
        seen: dict[str, Any] = {"exported": await relay.run_once(), "exporter": exporter}
        seen["a_unexported"], seen["b_unexported"] = await unexported(engine, a), await unexported(engine, b)
        seen["again"] = await relay.run_once()
        return seen

    seen = run_bounded(events_db, go)
    exporter: FaultExporter = seen["exporter"]
    assert seen["exported"] == 5 and seen["again"] == 0
    assert sorted(event.run_id for event in exporter.delivered) == sorted([run_a1] * 2 + [run_a2] * 3)
    assert {event.client_id for event in exporter.delivered} == {a}
    assert seen["a_unexported"] == 0 and seen["b_unexported"] == 2
    assert [row["exported_at"] for row in events_db.rows(run_b)] == [None, None]


@pytest.mark.postgres
def test_outbox_lag_counts_and_ages_unexported_rows(events_db: Any, caplog: pytest.LogCaptureFixture) -> None:
    """`outbox_lag` counts the client's unexported rows and ages the oldest by its `ts`; exported rows and another
    client's rows are not counted. Each pass logs the lag as one structured line."""
    client, other = events_db.new_id("client"), events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]
    other_run = events_db.add_run(client_id=other)["run_id"]

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)
        seen: dict[str, Any] = {"empty": await outbox_lag(units, client, NOW)}
        await emit_units(engine, Scope(client_id=client, tenant_id="t1"), [[run_id], [run_id], [run_id], [run_id]])
        await emit_units(engine, Scope(client_id=other, tenant_id="t1"), [[other_run]])
        ages = {1: 7200, 2: 30, 3: 20, 4: 5}  # seq -> seconds before NOW; seq 1 is exported, so it is not counted
        async with engine.begin() as conn:
            for seq, age in ages.items():
                await conn.execute(
                    text("UPDATE outbox_events SET ts = :ts WHERE run_id = :r AND seq = :s"),
                    {"ts": NOW - timedelta(seconds=age), "r": run_id, "s": seq},
                )
            await conn.execute(text("UPDATE outbox_events SET exported_at = now() WHERE run_id = :r AND seq = 1"), {"r": run_id})
            await conn.execute(
                text("UPDATE outbox_events SET ts = :ts WHERE run_id = :r"), {"ts": NOW - timedelta(days=3), "r": other_run}
            )
        seen["lag"] = await outbox_lag(units, client, NOW)
        seen["other_lag"] = await outbox_lag(units, other, NOW)
        with caplog.at_level(logging.INFO, logger="agentogami.kernel.events.relay"):
            caplog.clear()
            relay = OutboxRelay(units, FaultExporter("raise"), client)
            seen["pass"] = await relay.run_once()
            seen["lines"] = [record.getMessage() for record in caplog.records if record.getMessage().startswith("outbox_lag")]
        with pytest.raises(ValueError):
            await outbox_lag(units, client, datetime(2030, 1, 1, 12, 0))  # a naive "now" has no age
        return seen

    seen = run_bounded(events_db, go)
    assert seen["empty"] == OutboxLag(unexported=0, oldest_age_s=None)
    assert seen["lag"] == OutboxLag(unexported=3, oldest_age_s=30.0)
    assert seen["other_lag"] == OutboxLag(unexported=1, oldest_age_s=3 * 86400.0)
    assert seen["pass"] == 0
    assert len(seen["lines"]) == 1 and f"client_id={client}" in seen["lines"][0] and "unexported=3" in seen["lines"][0]
    assert "oldest_age_s=" in seen["lines"][0]


@pytest.mark.postgres
def test_idle_relay_logs_no_lag_line_at_info_and_a_backlog_logs_one(events_db: Any, caplog: pytest.LogCaptureFixture) -> None:
    """A healthy, idle relay passes once a second (`IDLE_S`): its lag line is DEBUG while nothing waits (about 86,000
    INFO lines a day otherwise) and INFO as soon as a row is unexported."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)
        relay = OutboxRelay(units, FaultExporter("raise"), client)  # a row it cannot export stays unexported
        seen: dict[str, Any] = {}
        with caplog.at_level(logging.INFO, logger="agentogami.kernel.events.relay"):
            caplog.clear()
            seen["idle_pass"] = await relay.run_once()
            seen["idle_at_info"] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("outbox_lag")]
        with caplog.at_level(logging.DEBUG, logger="agentogami.kernel.events.relay"):
            caplog.clear()
            await relay.run_once()
            seen["idle_at_debug"] = [(r.levelno, r.getMessage()) for r in caplog.records if r.getMessage().startswith("outbox_lag")]
        await emit_units(engine, Scope(client_id=client, tenant_id="t1"), [[run_id]])
        with caplog.at_level(logging.INFO, logger="agentogami.kernel.events.relay"):
            caplog.clear()
            seen["backlog_pass"] = await relay.run_once()
            seen["backlog_at_info"] = [(r.levelno, r.getMessage()) for r in caplog.records if r.getMessage().startswith("outbox_lag")]
        return seen

    seen = run_bounded(events_db, go)
    assert seen["idle_pass"] == 0 and seen["backlog_pass"] == 0
    assert seen["idle_at_info"] == [], "an idle relay logs nothing about its lag at INFO"
    [(level, line)] = seen["idle_at_debug"]
    assert level == logging.DEBUG and f"client_id={client}" in line and "unexported=0" in line and "oldest_age_s=none" in line
    [(level, line)] = seen["backlog_at_info"]
    assert level == logging.INFO and f"client_id={client}" in line and "unexported=1" in line


@pytest.mark.postgres
def test_failed_export_logs_one_line_without_the_payload(events_db: Any, caplog: pytest.LogCaptureFixture) -> None:
    """An exporter's failure is one warning line: the client, the batch size, the kind of failure and the count.
    Never the payload, and never the exporter's own message (which may quote it)."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]
    needle = "needle-payload-value"

    class Quoting(FaultExporter):
        async def export(self, batch: Sequence[Event]) -> None:
            raise RuntimeError(f"cannot send {batch[0].payload}")

    async def go(engine: AsyncEngine) -> list[int]:
        await emit_units(engine, Scope(client_id=client, tenant_id="t1"), [[run_id, run_id]], {"note": needle})
        relay = OutboxRelay(SqlUnitOfWorkFactory(engine), Quoting(), client, export_timeout_s=0.2)
        with caplog.at_level(logging.DEBUG, logger="agentogami.kernel.events.relay"):
            return [await relay.run_once(), await relay.run_once()]

    assert run_bounded(events_db, go) == [0, 0]
    failures = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(failures) == 2  # one line per failed pass
    text_ = "\n".join(record.getMessage() for record in caplog.records)
    assert needle not in text_ and "cannot send" not in text_ and run_id not in text_
    assert all("RuntimeError" in record.getMessage() and "batch=2" in record.getMessage() for record in failures)
    assert [("failures=1" in r.getMessage(), "failures=2" in r.getMessage()) for r in failures] == [(True, False), (False, True)]


@pytest.mark.postgres
def test_export_timeout_is_one_failure_not_a_hang(events_db: Any, caplog: pytest.LogCaptureFixture) -> None:
    """An exporter that never answers is ended by the export timeout, like a raise: nothing marked, one line."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        await emit_units(engine, Scope(client_id=client, tenant_id="t1"), [[run_id]])
        exporter = FaultExporter("hang")
        relay = OutboxRelay(SqlUnitOfWorkFactory(engine), exporter, client, export_timeout_s=0.2)
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="agentogami.kernel.events.relay"):
            seen: dict[str, Any] = {"exported": await asyncio.wait_for(relay.run_once(), timeout=10)}
        seen["took_s"] = time.monotonic() - started
        seen["hanging"], seen["unexported"], seen["failures"] = exporter.hanging, await unexported(engine, client), relay.failures
        return seen

    seen = run_bounded(events_db, go)
    assert seen["exported"] == 0 and seen["unexported"] == 1 and seen["failures"] == 1 and seen["hanging"] is False
    assert 0.15 <= seen["took_s"] < 5
    assert len([r for r in caplog.records if "TimeoutError" in r.getMessage()]) == 1


@pytest.mark.postgres
def test_lock_released_after_a_failed_pass(events_db: Any) -> None:
    """After a pass fails any way it can (the exporter raises, the exporter times out, the mark breaks, the
    pass is cancelled) the client's relay lock is free again, on a pooled engine where a connection that kept the
    session lock would stay alive and keep it."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]
    scope = Scope(client_id=client, tenant_id="t1")

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        pooled = make_engine(events_db.schema.url, pooled=True)
        probe = SqlUnitOfWorkFactory(engine)

        async def lock_is_free() -> bool:
            async with advisory_lock(probe, lock_name(client)) as held:
                return held

        seen: dict[str, Any] = {"free": []}
        try:
            await emit_units(engine, scope, [[run_id], [run_id]])
            exporter = FaultExporter("raise", "hang", "ok")
            relay = OutboxRelay(SqlUnitOfWorkFactory(pooled), exporter, client, export_timeout_s=0.2)

            seen["raise"] = await relay.run_once()
            seen["free"].append(await lock_is_free())
            seen["timeout"] = await relay.run_once()
            seen["free"].append(await lock_is_free())

            async with mark_refused(engine, client):
                with pytest.raises(DBAPIError):
                    await relay.run_once()  # exports, then the mark breaks
            seen["free"].append(await lock_is_free())
            assert seen["free"] == [True, True, True], "the lock must be free after each failed pass"

            hanging = OutboxRelay(SqlUnitOfWorkFactory(pooled), FaultExporter("hang"), client, export_timeout_s=60.0)
            hanging_exporter = hanging._exporter  # type: ignore[attr-defined]
            task = asyncio.ensure_future(hanging.run_once())
            await until(lambda: hanging_exporter.hanging, "the pass to be exporting")
            seen["held_while_exporting"] = not await lock_is_free()
            await stop_task(task)
            seen["free"].append(await lock_is_free())

            seen["last"] = await relay.run_once()  # the lock was free: this pass exports both rows
        finally:
            await pooled.dispose()
        return seen

    seen = run_bounded(events_db, go)
    assert (seen["raise"], seen["timeout"]) == (0, 0)
    assert seen["held_while_exporting"] is True  # the probe itself works: the lock is held during a pass
    assert seen["free"] == [True, True, True, True]
    assert seen["last"] == 2


@pytest.mark.postgres
def test_relay_loop_backs_off_after_failures_stops_on_request_and_resumes(events_db: Any) -> None:
    """`run_relay(stop)` repeats passes: after a failure it waits `base * 2**failures` (never less), after a good
    pass it is back to the poll, and `stop` ends it even while it waits."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]

    class Timed(FaultExporter):
        def __init__(self, *script: Any) -> None:
            super().__init__(*script)
            self.at: list[float] = []

        async def export(self, batch: Sequence[Event]) -> None:
            self.at.append(time.monotonic())
            await super().export(batch)

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        await emit_units(engine, Scope(client_id=client, tenant_id="t1"), [[run_id]])
        exporter = Timed("raise", "raise", "ok")
        relay = OutboxRelay(
            SqlUnitOfWorkFactory(engine), exporter, client, idle_s=30.0, base_backoff_s=0.2, max_backoff_s=5.0
        )
        stop = asyncio.Event()
        task = asyncio.ensure_future(relay.run_relay(stop))
        seen: dict[str, Any] = {}
        try:
            await until(lambda: len(exporter.received) == 1, "the third attempt to be delivered", bound=20)
            await until(lambda: relay.failures == 0, "the failures to reset")
            await asyncio.sleep(0.1)  # now idle for 30 s: stop must not wait for it
            stop.set()
            await asyncio.wait_for(task, timeout=5)
            seen["ended"] = task.done() and not task.cancelled()
        finally:
            await stop_task(task)
        seen["exporter"], seen["unexported"] = exporter, await unexported(engine, client)
        return seen

    seen = run_bounded(events_db, go)
    exporter: Timed = seen["exporter"]
    assert seen["ended"] is True and seen["unexported"] == 0
    assert [mode for mode, _ in exporter.attempts] == ["raise", "raise", "ok"]
    gaps = [later - earlier for earlier, later in zip(exporter.at, exporter.at[1:])]
    assert gaps[0] >= backoff_s(1, 0.2, 5.0) - 0.05  # 0.4 s after the first failure
    assert gaps[1] >= backoff_s(2, 0.2, 5.0) - 0.05  # 0.8 s after the second


async def _stopped_mid_pass(engine: AsyncEngine, client: str, exporter: Any, at: str, grace: float) -> dict[str, Any]:
    """The host's stop (`hosts/wiring._stop_relay`) sent while a pass is at `at`: its COMMIT of the mark, or its export."""
    from agentogami.hosts import wiring

    relay = OutboxRelay(SqlUnitOfWorkFactory(engine), exporter, client, idle_s=30.0)
    reached, mark = asyncio.Event(), relay._mark

    async def marking(batch: tuple[Event, ...]) -> None:
        reached.set()
        await asyncio.sleep(0)  # the stop is sent here
        await mark(batch)

    if at == "mark":
        relay._mark = marking  # type: ignore[method-assign]
    stop, before = asyncio.Event(), wiring._RELAY_STOP_S
    task = asyncio.ensure_future(relay.run_relay(stop))
    if at == "mark":
        await asyncio.wait_for(reached.wait(), 10)
    else:
        await until(lambda: exporter.hanging, "the exporter to hang")
    wiring._RELAY_STOP_S = grace
    try:
        await asyncio.wait_for(wiring._stop_relay(stop, task), 10)
    finally:
        wiring._RELAY_STOP_S = before
    return {"cancelled": task.cancelled(), "left": await unexported(engine, client)}


def test_a_stopped_relay_finishes_the_pass_in_flight_so_its_batch_is_exported_once(events_db: Any) -> None:
    """Every question of a self-test closes a kernel of its own, and with it a relay. The stop cancelled the pass at once, inside the
    COMMIT of its mark: the batch had been exported, and the next relay exported it again."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]

    async def go(engine: AsyncEngine) -> tuple[dict[str, Any], FaultExporter]:
        await emit_units(engine, Scope(client_id=client, tenant_id="t1"), [[run_id], [run_id]])
        exporter = FaultExporter()
        seen = await _stopped_mid_pass(engine, client, exporter, "mark", 5.0)
        await OutboxRelay(SqlUnitOfWorkFactory(engine), exporter, client).run_once()
        return seen, exporter

    seen, exporter = run_bounded(events_db, go)
    assert seen == {"cancelled": False, "left": 0}
    assert len(exporter.received) == 1 and len(exporter.delivered) == 2


@pytest.mark.parametrize("script, at", [(("ok",), "mark"), (("hang", "ok"), "export")])
def test_a_pass_cut_by_the_stop_loses_no_event(events_db: Any, script: Any, at: str) -> None:
    """Past the time it is given, the pass is cancelled (an exporter that hangs does not hold the exit). Whatever was cut, the mark did
    not land, so the next relay exports the batch: at least once, never lost. Nobody else acts on that COMMIT's outcome."""
    client = events_db.new_id("client")
    run_id = events_db.add_run(client_id=client)["run_id"]

    async def go(engine: AsyncEngine) -> tuple[dict[str, Any], int, FaultExporter]:
        await emit_units(engine, Scope(client_id=client, tenant_id="t1"), [[run_id], [run_id]])
        exporter = FaultExporter(*script)
        seen = await _stopped_mid_pass(engine, client, exporter, at, 0.0)
        await OutboxRelay(SqlUnitOfWorkFactory(engine), exporter, client).run_once()
        return seen, await unexported(engine, client), exporter

    seen, left, exporter = run_bounded(events_db, go)
    assert seen == {"cancelled": True, "left": 2}
    assert left == 0
    assert [event.seq for event in exporter.received[-1]] == [event.seq for event in exporter.received[0]] and len(exporter.received[-1]) == 2


# ---------------------------------------------------------------------------------------------
# LogExporter
# ---------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_log_exporter_writes_one_redacted_line_per_event(events_db: Any) -> None:
    """Events with secrets in their payloads go through the outbox, the relay and the `LogExporter`: one compact
    JSON line per event, the envelope with its (already redacted) payload, and no secret anywhere in the log."""
    client = events_db.new_id("client")
    r1, r2 = events_db.add_run(client_id=client)["run_id"], events_db.add_run(client_id=client)["run_id"]
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    logger = logging.getLogger(f"test.log_exporter.{client}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = Capture()
    logger.addHandler(handler)

    async def go(engine: AsyncEngine) -> int:
        scope = Scope(client_id=client, tenant_id="t1")
        await emit_units(engine, scope, [[r1, r2], [r1]], {"key": ANTHROPIC_KEY, "note": f"aws {AWS_KEY_ID} used"})
        relay = OutboxRelay(SqlUnitOfWorkFactory(engine), LogExporter(logger), client)
        return await relay.run_once()

    try:
        exported = run_bounded(events_db, go)
    finally:
        logger.removeHandler(handler)
    assert exported == 3 and len(lines) == 3
    joined = "\n".join(lines)
    assert ANTHROPIC_KEY not in joined and AWS_KEY_ID not in joined
    stored = {(row["run_id"], row["seq"]): row for run in (r1, r2) for row in events_db.rows(run)}
    for line in lines:
        assert "\n" not in line
        parsed = json.loads(line)
        assert set(parsed) == set(Event.model_fields)  # the envelope, nothing added
        assert line == json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)  # compact
        row = stored[(parsed["run_id"], parsed["seq"])]
        assert parsed["event_id"] == row["event_id"] and parsed["payload"] == row["payload"]
        assert parsed["payload"]["key"] == "[REDACTED]" and "[REDACTED]" in parsed["payload"]["note"]
        assert parsed["type"] == "progress.notice" and parsed["client_id"] == client
    # by run and seq: the batch was in order
    assert [(json.loads(line)["run_id"], json.loads(line)["seq"]) for line in lines] == sorted(
        (json.loads(line)["run_id"], json.loads(line)["seq"]) for line in lines
    )


def test_log_exporter_does_not_swallow_its_own_errors() -> None:
    """A failing exporter is the relay's problem (it retries the batch): the `LogExporter` lets the error out."""

    class Broken(logging.Logger):
        def handle(self, record: logging.LogRecord) -> None:
            raise OSError("the log sink is full")

    async def scenario() -> None:
        with pytest.raises(OSError, match="log sink is full"):
            await LogExporter(Broken("test.broken")).export([make_event("r1", 1)])
        quiet = logging.getLogger("test.log_exporter.empty")
        await LogExporter(quiet).export([])  # an empty batch writes nothing and does not fail

    asyncio.run(scenario())
