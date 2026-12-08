"""T02.21: the cursor stream (work item 02.21; state-events.md section 4 L41, the port `stream(scope, run_id,
after_seq)`; section 6 T02.21; section 9 "SSE resume"; design section 7.8 L751-759; row 3).

`EventStream.stream` replays a run's committed events from the outbox after a cursor, then follows new ones:
each read is a short unit of work of its own (the run's status first, then its last seq, then a page), a
commit in this process wakes it at once (`wake`, notified by the outbox after the commit lands), and a 1 s
poll finds a commit no one here was told about. It ends after the run's terminal event, unless the run
still has an open operation (spec 03's seam, `open_operations`).

Events are produced by the real `emit` in `SqlUnitOfWorkFactory` units; a terminal status is set in the same
unit as its terminal event, as runtime will. Each scenario runs in one `run_async` step (producer and
consumer on one loop), bounded as a whole by `wait_for`; an event that must NOT come yet is watched through a
pending task or a counter, never `wait_for(anext(...))`, whose timeout would close the generator.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable
from typing import Any, TypeVar

import pytest
from event_golden_writer import PINNED_PAYLOADS
from sqlalchemy import exc as sa_exc
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    Event,
    EventDraft,
    EventType,
    NotFound,
    RunStatus,
    Scope,
    StateUnavailable,
    UnitOfWork,
    UnitOfWorkFactory,
)
from agentogami.kernel.events import wake
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.events.sse import KEEPALIVE, RETRY_MS, parse_cursor, sse_frames
from agentogami.kernel.events.stream import EventStream
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine, tables

pytestmark = pytest.mark.postgres

T = TypeVar("T")

SCOPE = Scope(client_id="c1", tenant_id="t1")
PROGRESS = EventType.PROGRESS_NOTICE
WITHIN = 20.0  # every scenario's bound: a test fails, never hangs


class _RolledBack(Exception):
    """Raised inside a unit of work to roll it back on purpose."""


def bounded(events_db: Any, scenario: Callable[[AsyncEngine], Coroutine[Any, Any, T]]) -> T:
    """`scenario(engine)` in one `run_async` step, failing after `WITHIN` seconds."""
    return events_db.run(lambda engine: asyncio.wait_for(scenario(engine), WITHIN))


def draft(run_id: str, type_: EventType = PROGRESS) -> EventDraft:
    """A draft of `type_` with an empty payload, or the payload its owner pinned (`run.completed`, 02.32), which
    `emit` validates."""
    payload = dict(PINNED_PAYLOADS.get(type_, {}))
    return EventDraft(type=type_, run_id=run_id, segment_id=None, op_id=None, attempt_id=None, payload=payload)


async def commit(units: UnitOfWorkFactory, run_id: str, *types: EventType, status: RunStatus | None = None) -> None:
    """One unit of work that emits `types` in order; with `status`, it also sets the run's status in the same
    transaction, as runtime writes a terminal status with its terminal event."""
    async with units(SCOPE) as uow:
        if status is not None:
            runs = tables.runs
            await uow.session.execute(update(runs).where(runs.c.run_id == run_id).values(status=status.value))  # type: ignore[attr-defined]
        for type_ in types:
            emit(uow, draft(run_id, type_))  # type: ignore[arg-type]


def committed(events_db: Any, run_id: str, *types: EventType, status: RunStatus | None = None) -> None:
    """`commit` in a step of its own (another loop and engine than the stream's)."""

    async def go(engine: AsyncEngine) -> None:
        await commit(SqlUnitOfWorkFactory(engine), run_id, *types, status=status)

    events_db.run(go)


def seqs(events: list[Event]) -> list[int]:
    return [event.seq for event in events]


async def drain(events: AsyncIterator[Event]) -> list[Event]:
    return [event async for event in events]


async def until(condition: Callable[[], bool], within: float = 5.0) -> None:
    """Poll `condition` every 5 ms; fail after `within` seconds."""
    deadline = time.monotonic() + within
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"not reached within {within}s")
        await asyncio.sleep(0.005)


class Consumer:
    """Reads a stream in a task of its own, as a host's response does, and keeps what it got."""

    def __init__(self, events: AsyncIterator[Event]) -> None:
        self.got: list[Event] = []
        self.task = asyncio.ensure_future(self._read(events))

    async def _read(self, events: AsyncIterator[Event]) -> None:
        async for event in events:
            self.got.append(event)

    async def received(self, count: int, within: float = 5.0) -> None:
        await until(lambda: len(self.got) >= count or self.task.done(), within)
        if len(self.got) < count:
            self.task.result()  # the stream's error, if it raised
            raise AssertionError(f"the stream ended after {seqs(self.got)}")

    async def ended(self, within: float = 5.0) -> None:
        await asyncio.wait({self.task}, timeout=within)
        assert self.task.done(), f"the stream is still open after {seqs(self.got)}"
        self.task.result()

    async def stop(self) -> None:
        self.task.cancel()
        await asyncio.wait({self.task})


class Probe:
    """The stream's unit-of-work factory, wrapped: it counts the reads that have closed (their connection is
    back), runs `before_status_read` once, just before a read's status read, and `after_read` once, in the
    read's unit after its page and before it closes, so a commit lands between two statements of one read,
    or after a read's snapshot, deterministically. An error raised by `after_read` is the unit's, as if it
    were raised in its body: the unit rolls back and the error propagates."""

    def __init__(self, units: UnitOfWorkFactory) -> None:
        self.units = units
        self.closed = 0
        self.before_status_read: Callable[[], Awaitable[None]] | None = None
        self.after_read: Callable[[], Awaitable[None]] | None = None

    def __call__(self, scope: Scope) -> _ProbedUnit:
        return _ProbedUnit(self, self.units(scope))


class _ProbedUnit:
    def __init__(self, probe: Probe, inner: Any) -> None:
        self._probe, self._inner = probe, inner

    async def __aenter__(self) -> _ProbedUnit:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> bool | None:
        hook, self._probe.after_read = self._probe.after_read, None
        raised: BaseException | None = None
        if hook is not None and exc[0] is None:
            try:
                await hook()
            except BaseException as error:  # as if raised in the unit's body (also a cancellation)
                raised, exc = error, (type(error), error, error.__traceback__)
        try:
            handled = await self._inner.__aexit__(*exc)
        finally:
            self._probe.closed += 1
        if raised is not None:
            raise raised
        return handled

    @property
    def scope(self) -> Scope:
        return self._inner.scope

    @property
    def session(self) -> Any:
        return self._inner.session

    @property
    def runs(self) -> _ProbedRuns:
        return _ProbedRuns(self._probe, self._inner.runs)

    def before_commit(self, fn: Callable[[], Awaitable[None]]) -> None:
        self._inner.before_commit(fn)

    def after_commit(self, fn: Callable[[], Awaitable[None]]) -> None:
        self._inner.after_commit(fn)


class _ProbedRuns:
    def __init__(self, probe: Probe, inner: Any) -> None:
        self._probe, self._inner = probe, inner

    async def get(self, run_id: str) -> Any:
        hook, self._probe.before_status_read = self._probe.before_status_read, None
        if hook is not None:
            await hook()
        return await self._inner.get(run_id)


def parse_sse(chunks: list[bytes]) -> list[dict[str, str]]:
    """The blocks of an event stream as a client reads them: each block's fields (`id`, `event`, `data`,
    `retry`), or its comment. Pattern from langgraph@49cce0c libs/sdk-py/langgraph_sdk/sse.py:SSEDecoder.decode
    (L91-139): a line that starts with ':' is a comment, and one space after a field's ':' is dropped."""
    blocks = []
    for block in b"".join(chunks).decode("ascii").split("\n\n"):
        if not block:
            continue
        fields: dict[str, str] = {}
        for line in block.split("\n"):
            name, _, value = line.partition(":")
            fields[name or "comment"] = value[1:] if value.startswith(" ") else value
        blocks.append(fields)
    return blocks


def count_wakes(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """Wraps `wake.notify` for the test: each call's run IDs are appended to the list returned, and the real
    `notify` still runs."""
    calls: list[set[str]] = []
    real = wake.notify

    def counting(run_ids: Iterable[str]) -> None:
        run_ids = set(run_ids)
        calls.append(run_ids)
        real(run_ids)

    monkeypatch.setattr(wake, "notify", counting)
    return calls


# --- T02.21 (state-events.md section 6) ---


def test_stream_replays_from_any_cursor(events_db: Any) -> None:
    """From cursor 0, k and the last seq, the stream yields exactly the events with `seq > cursor`, in order,
    with no duplicate and no gap, also across full pages (page 3, 7 events), then ends: the run is finished.
    Each event is the row's envelope."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS, PROGRESS, PROGRESS)
    committed(events_db, run_id, PROGRESS, PROGRESS, PROGRESS)
    committed(events_db, run_id, EventType.RUN_COMPLETED, status=RunStatus.COMPLETED)
    event_ids = {row["seq"]: row["event_id"] for row in events_db.rows(run_id)}
    assert sorted(event_ids) == list(range(1, 8))

    async def scenario(engine: AsyncEngine) -> dict[int, list[Event]]:
        stream = EventStream(SqlUnitOfWorkFactory(engine), poll_s=30.0, page=3)  # it ends without waiting
        return {cursor: await drain(stream.stream(SCOPE, run_id, cursor)) for cursor in (0, 1, 3, 6, 7)}

    replays = bounded(events_db, scenario)
    for cursor, events in replays.items():
        assert seqs(events) == list(range(cursor + 1, 8)), cursor
        assert [event.event_id for event in events] == [event_ids[seq] for seq in range(cursor + 1, 8)]
        assert {(event.run_id, event.client_id) for event in events} <= {(run_id, "c1")}
    assert replays[0][-1].type is EventType.RUN_COMPLETED


def test_sse_reconnect_last_event_id_across_host_restart(events_db: Any) -> None:
    """Host A (its own engine and stream) serves the SSE body; the client keeps the last `id:` it read. Host A
    goes away with its engine; two more events and the terminal one commit meanwhile. Host B (a new engine, a
    new stream, a new loop) resumes from `parse_cursor(<that id>)`: the client gets every event once, in
    order, through the terminal event, and the body ends with `: stream closed`."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS, PROGRESS, PROGRESS)

    async def host_a(engine: AsyncEngine) -> list[bytes]:
        stream = EventStream(SqlUnitOfWorkFactory(engine), poll_s=0.2)
        frames = sse_frames(stream.stream(SCOPE, run_id, parse_cursor(None)), keepalive_s=5.0)
        chunks = [await anext(frames) for _ in range(4)]  # the head, then three frames
        await frames.aclose()  # the client goes away; the step's end disposes of host A's engine
        return chunks

    blocks_a = parse_sse(bounded(events_db, host_a))
    assert blocks_a[:2] == [{"comment": "open"}, {"retry": str(RETRY_MS)}]
    last_event_id = [block["id"] for block in blocks_a if "id" in block][-1]
    assert wake.subscribers(run_id) == 0
    committed(events_db, run_id, PROGRESS, PROGRESS)
    committed(events_db, run_id, EventType.RUN_COMPLETED, status=RunStatus.COMPLETED)

    async def host_b(engine: AsyncEngine) -> list[bytes]:
        stream = EventStream(SqlUnitOfWorkFactory(engine), poll_s=0.2)
        return [chunk async for chunk in sse_frames(stream.stream(SCOPE, run_id, parse_cursor(last_event_id)), keepalive_s=5.0)]

    blocks_b = parse_sse(bounded(events_db, host_b))
    assert blocks_b[-1] == {"comment": "stream closed"}
    frames = [block for block in blocks_a + blocks_b if "id" in block]
    assert [block["id"] for block in frames] == [str(seq) for seq in range(1, 7)]
    events = [Event.model_validate_json(block["data"]) for block in frames]
    assert [block["event"] for block in frames] == [event.type.value for event in events]
    assert events[-1].type is EventType.RUN_COMPLETED
    rows = events_db.rows(run_id)
    assert [(event.seq, event.event_id) for event in events] == [(row["seq"], row["event_id"]) for row in rows]


def test_malformed_last_event_id_replays_from_start(events_db: Any) -> None:
    """A malformed `Last-Event-ID` (letters, negative, empty, fractional, non-ASCII digits) and a cursor ahead
    of the run's last seq both replay the run from seq 1, never an error (row 3; Hermes refuses an
    ahead cursor, hosted_rooms.py:read_events L1153-1154). An ahead cursor on a run with no event yet is
    reset too, so its first event, committed later, is delivered."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS, PROGRESS)
    committed(events_db, run_id, EventType.RUN_COMPLETED, status=RunStatus.COMPLETED)
    raws = ("abc", "-5", "", "1.5", "١٢", "4", "99")  # the last two are ahead of seq 3

    async def scenario(engine: AsyncEngine) -> dict[str, list[int]]:
        stream = EventStream(SqlUnitOfWorkFactory(engine), poll_s=30.0)
        return {raw: seqs(await drain(stream.stream(SCOPE, run_id, parse_cursor(raw)))) for raw in raws}

    assert bounded(events_db, scenario) == dict.fromkeys(raws, [1, 2, 3])

    fresh = events_db.add_run()["run_id"]

    async def ahead_of_an_empty_run(engine: AsyncEngine) -> list[int]:
        units = SqlUnitOfWorkFactory(engine)
        probe = Probe(units)
        consumer = Consumer(EventStream(probe, poll_s=30.0).stream(SCOPE, fresh, 5))
        await until(lambda: probe.closed >= 1)  # its first read found no event
        await commit(units, fresh, PROGRESS)
        await consumer.received(1)
        await consumer.stop()
        return seqs(consumer.got)

    assert bounded(events_db, ahead_of_an_empty_run) == [1]


def test_stream_closes_after_terminal_event(events_db: Any) -> None:
    """The terminal status and `run.completed` commit in one transaction; the stream yields every event, the
    terminal one last, then ends, without waiting for its poll. A reconnect with the last seq ends at once."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS, PROGRESS)

    async def scenario(engine: AsyncEngine) -> tuple[list[Event], list[Event], list[Event]]:
        units = SqlUnitOfWorkFactory(engine)
        stream = EventStream(units, poll_s=30.0)
        consumer = Consumer(stream.stream(SCOPE, run_id, 0))
        await consumer.received(2)
        assert not consumer.task.done()  # running: the stream follows the run
        await commit(units, run_id, EventType.RUN_COMPLETED, status=RunStatus.COMPLETED)
        await consumer.ended()
        reconnect = await drain(stream.stream(SCOPE, run_id, consumer.got[-1].seq))
        replay = await drain(stream.stream(SCOPE, run_id, 0))
        return consumer.got, reconnect, replay

    live, reconnect, replay = bounded(events_db, scenario)
    assert [(event.seq, event.type) for event in live] == [(1, PROGRESS), (2, PROGRESS), (3, EventType.RUN_COMPLETED)]
    assert reconnect == []
    assert replay == live


def test_stream_stays_open_for_late_outcome_after_cancel(events_db: Any) -> None:
    """While `open_operations` says the run still has an admitted or unknown operation, a cancelled run's
    stream stays open after `run.cancelled` and delivers a later `operation.outcome` (a late receipt, an
    operator's resolution). Once no operation is open, the stream ends."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(engine: AsyncEngine) -> list[Event]:
        units = SqlUnitOfWorkFactory(engine)
        state = {"open": True, "calls": 0}

        async def open_operations(uow: UnitOfWork, asked: str) -> bool:
            assert asked == run_id and isinstance(uow, UnitOfWork)
            state["calls"] += 1
            return bool(state["open"])

        consumer = Consumer(EventStream(units, poll_s=0.05, open_operations=open_operations).stream(SCOPE, run_id, 0))
        await consumer.received(1)
        await commit(units, run_id, EventType.RUN_CANCELLED, status=RunStatus.CANCELLED)
        await consumer.received(2)
        calls = state["calls"]
        await until(lambda: state["calls"] >= calls + 3 or consumer.task.done())  # three more reads
        assert not consumer.task.done(), "the stream closed while an operation was open"
        await commit(units, run_id, EventType.OPERATION_OUTCOME)
        await consumer.received(3)
        assert not consumer.task.done()
        state["open"] = False
        await consumer.ended()
        return consumer.got

    events = bounded(events_db, scenario)
    assert [(event.seq, event.type) for event in events] == [
        (1, PROGRESS),
        (2, EventType.RUN_CANCELLED),
        (3, EventType.OPERATION_OUTCOME),
    ]


# --- the order of a read's statements ---


def test_status_is_read_before_the_page_so_a_racing_terminal_event_is_sent(events_db: Any) -> None:
    """The terminal status and its event commit between two statements of one read. The status is read
    first, so a terminal status means its event is in this page or an earlier one: the stream sends it, then
    ends. Read after the page, the status would close the stream before the terminal event was sent."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS, PROGRESS)

    async def scenario(engine: AsyncEngine) -> list[Event]:
        units = SqlUnitOfWorkFactory(engine)
        probe = Probe(units)

        async def finish() -> None:
            await commit(units, run_id, EventType.RUN_COMPLETED, status=RunStatus.COMPLETED)

        probe.before_status_read = finish  # lands in the first read, just before its status read
        return await drain(EventStream(probe, poll_s=30.0).stream(SCOPE, run_id, 0))

    events = bounded(events_db, scenario)
    assert [(event.seq, event.type) for event in events] == [(1, PROGRESS), (2, PROGRESS), (3, EventType.RUN_COMPLETED)]


def test_open_operations_is_read_before_the_page_so_a_racing_outcome_is_sent(events_db: Any) -> None:
    """An operation resolves, committing its `operation.outcome`, just as the stream asks `open_operations`.
    The question comes before the page, so "no open operation" means the outcome is in this page or an
    earlier one: the stream sends it, then ends. Asked after the page, it would end the stream first."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)
    committed(events_db, run_id, EventType.RUN_CANCELLED, status=RunStatus.CANCELLED)

    async def scenario(engine: AsyncEngine) -> list[Event]:
        units = SqlUnitOfWorkFactory(engine)
        calls = 0

        async def open_operations(uow: UnitOfWork, asked: str) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                return True  # an operation is still open
            await commit(units, run_id, EventType.OPERATION_OUTCOME)  # it resolves as this check reads
            return False

        return await drain(EventStream(units, poll_s=0.05, open_operations=open_operations).stream(SCOPE, run_id, 0))

    events = bounded(events_db, scenario)
    assert [(event.seq, event.type) for event in events] == [
        (1, PROGRESS),
        (2, EventType.RUN_CANCELLED),
        (3, EventType.OPERATION_OUTCOME),
    ]


# --- scope, wake-up, poll, connections, cleanup ---


def test_stream_of_another_tenants_run_is_not_found_before_any_event(events_db: Any) -> None:
    """Another tenant's or client's scope on this run, and an unknown run, are `NotFound` at the first read,
    before any event, exactly like an id that does not exist; nothing stays subscribed."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(engine: AsyncEngine) -> list[list[Event]]:
        stream = EventStream(SqlUnitOfWorkFactory(engine), poll_s=30.0)
        outcomes = []
        for scope, asked in (
            (Scope(client_id="c1", tenant_id="t2"), run_id),
            (Scope(client_id="c2", tenant_id="t1"), run_id),
            (SCOPE, "run-that-does-not-exist"),
        ):
            got: list[Event] = []
            with pytest.raises(NotFound):
                async for event in stream.stream(scope, asked, 0):
                    got.append(event)
            outcomes.append(got)
        return outcomes

    assert bounded(events_db, scenario) == [[], [], []]
    assert wake.subscribers(run_id) == 0


def test_commit_in_this_process_wakes_the_stream_at_once(events_db: Any) -> None:
    """A commit through `emit` in this process wakes a waiting stream after the commit lands: with a 30 s poll,
    the event arrives long before the poll (`received` fails after 5 s; the bound below is the same)."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(engine: AsyncEngine) -> float:
        units = SqlUnitOfWorkFactory(engine)
        consumer = Consumer(EventStream(units, poll_s=30.0).stream(SCOPE, run_id, 0))
        await consumer.received(1)
        start = time.monotonic()
        await commit(units, run_id, PROGRESS)
        await consumer.received(2)
        elapsed = time.monotonic() - start
        await consumer.stop()
        return elapsed

    assert bounded(events_db, scenario) < 5.0


def test_commit_from_another_host_arrives_by_the_poll(events_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A commit from another host (its own engine; its wake-ups reach only its own process, so none reaches
    this stream) is found by the poll (`poll_s` 0.2 s): `received` fails after 5 s, and so does the bound."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(engine: AsyncEngine) -> float:
        consumer = Consumer(EventStream(SqlUnitOfWorkFactory(engine), poll_s=0.2).stream(SCOPE, run_id, 0))
        await consumer.received(1)
        other = events_db.schema.engine()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(wake, "notify", lambda run_ids: None)  # the other host's process
                start = time.monotonic()
                await commit(SqlUnitOfWorkFactory(other), run_id, PROGRESS)
            await consumer.received(2)
            elapsed = time.monotonic() - start
        finally:
            await other.dispose()
        await consumer.stop()
        return elapsed

    assert bounded(events_db, scenario) < 5.0


def test_rolled_back_unit_wakes_no_one(events_db: Any) -> None:
    """The wake-up is an `after_commit` hook, so a unit rolled back in its body, or after its flush, wakes no
    stream; a committed one does."""
    run_id = events_db.add_run()["run_id"]

    async def scenario(engine: AsyncEngine) -> tuple[bool, bool, bool]:
        units = SqlUnitOfWorkFactory(engine)
        handle = wake.subscribe(run_id)
        try:
            handle.clear()
            with pytest.raises(_RolledBack):
                async with units(SCOPE) as uow:
                    emit(uow, draft(run_id))  # type: ignore[arg-type]
                    raise _RolledBack("in the body")
            in_the_body = await handle.wait(0.3)

            async def fail() -> None:
                raise _RolledBack("after the flush")

            with pytest.raises(_RolledBack):
                async with units(SCOPE) as uow:
                    emit(uow, draft(run_id))  # type: ignore[arg-type]
                    uow.before_commit(fail)  # registered after the first emit, so it runs after the flush
            after_the_flush = await handle.wait(0.3)
            await commit(units, run_id, PROGRESS)
            on_commit = await handle.wait(5.0)
            return in_the_body, after_the_flush, on_commit
        finally:
            wake.unsubscribe(handle)

    assert bounded(events_db, scenario) == (False, False, True)
    assert events_db.seqs(run_id) == [1]


def test_one_wake_per_unit_however_many_events_it_emits(events_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The wake-up is registered once per unit of work, by its first `emit` (like the flush): two emits in one
    unit call `notify` once, with the run's ID, after the commit; the stream sees both events."""
    run_id = events_db.add_run()["run_id"]
    calls = count_wakes(monkeypatch)

    async def scenario(engine: AsyncEngine) -> tuple[bool, int]:
        units = SqlUnitOfWorkFactory(engine)
        handle = wake.subscribe(run_id)
        try:
            handle.clear()
            async with units(SCOPE) as uow:
                emit(uow, draft(run_id))  # type: ignore[arg-type]
                emit(uow, draft(run_id))  # type: ignore[arg-type]
                assert calls == []  # nothing before the commit
            return await handle.wait(5.0), len(calls)
        finally:
            wake.unsubscribe(handle)

    assert bounded(events_db, scenario) == (True, 1)
    assert calls == [{run_id}]
    assert events_db.seqs(run_id) == [1, 2]


def test_emit_from_a_before_commit_hook_wakes_after_commit(events_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The emitter rule (outbox docstring): the first `emit` inside a `before_commit` hook registered before
    it opens the flush and the wake-up while the unit is still open. The wake runs once, after the commit."""
    run_id = events_db.add_run()["run_id"]
    calls = count_wakes(monkeypatch)

    async def scenario(engine: AsyncEngine) -> bool:
        units = SqlUnitOfWorkFactory(engine)
        handle = wake.subscribe(run_id)
        try:
            handle.clear()
            async with units(SCOPE) as uow:

                async def emitter() -> None:
                    emit(uow, draft(run_id))  # type: ignore[arg-type]
                    emit(uow, draft(run_id))  # type: ignore[arg-type]

                uow.before_commit(emitter)
            return await handle.wait(5.0)
        finally:
            wake.unsubscribe(handle)

    assert bounded(events_db, scenario) is True
    assert calls == [{run_id}]
    assert events_db.seqs(run_id) == [1, 2]


def test_failing_wake_is_logged_and_the_commit_stands(
    events_db: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The wake-up is an `after_commit` hook, so a `notify` that raises is logged and never undoes the commit
    (I7: the caller must not retry work that landed): the unit does not raise and the event is stored."""
    run_id = events_db.add_run()["run_id"]

    def boom(run_ids: Iterable[str]) -> None:
        raise RuntimeError("loop closed")

    monkeypatch.setattr(wake, "notify", boom)

    async def scenario(engine: AsyncEngine) -> None:
        await commit(SqlUnitOfWorkFactory(engine), run_id, PROGRESS)

    with caplog.at_level(logging.ERROR):
        bounded(events_db, scenario)
    assert events_db.seqs(run_id) == [1]
    assert any("after_commit hook failed" in record.getMessage() for record in caplog.records)


def test_parked_consumer_holds_no_connection(events_db: Any) -> None:
    """On a pooled engine, as a host's: while the consumer holds the stream at a yield, and while the stream
    waits for a wake-up or its poll, no connection is checked out. Each read's unit of work is closed before
    anything is yielded or awaited."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(_: AsyncEngine) -> dict[str, int]:
        engine = make_engine(events_db.schema.url)
        try:
            units = SqlUnitOfWorkFactory(engine)
            probe = Probe(units)
            stream = EventStream(probe, poll_s=30.0).stream(SCOPE, run_id, 0)
            seen: dict[str, int] = {}
            await anext(stream)
            seen["at a yield"] = engine.pool.checkedout()
            waiting = asyncio.ensure_future(anext(stream))
            await asyncio.sleep(0)  # its first step runs it from the yield into its wait, with no I/O between
            samples = []
            for _ in range(30):
                samples.append(engine.pool.checkedout())
                await asyncio.sleep(0.01)
            seen["while waiting"] = max(samples)
            assert not waiting.done() and probe.closed == 1  # no read ran meanwhile: it was waiting
            await commit(units, run_id, PROGRESS)
            assert (await waiting).seq == 2
            seen["at the next yield"] = engine.pool.checkedout()
            await stream.aclose()
            return seen
        finally:
            await engine.dispose()

    assert bounded(events_db, scenario) == {"at a yield": 0, "while waiting": 0, "at the next yield": 0}


def test_store_error_is_state_unavailable_and_ends_the_stream(events_db: Any) -> None:
    """A read that loses the store ends the stream with `StateUnavailable` (I12: the client reconnects from its
    cursor): the events it delivered stand, no later read is tried, and nothing stays subscribed."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(engine: AsyncEngine) -> tuple[list[int], int, int, StateUnavailable]:
        probe = Probe(SqlUnitOfWorkFactory(engine))
        reads = 0

        async def lost() -> None:
            nonlocal reads
            reads += 1
            raise sa_exc.OperationalError("SELECT 1", {}, Exception("server closed the connection"))

        consumer = Consumer(EventStream(probe, poll_s=0.05).stream(SCOPE, run_id, 0))
        await consumer.received(1)
        probe.before_status_read = lost  # the next read, found by the poll, loses the store
        await asyncio.wait({consumer.task}, timeout=5.0)
        assert consumer.task.done(), "the stream is still open after a store error"
        with pytest.raises(StateUnavailable) as caught:
            consumer.task.result()
        return seqs(consumer.got), reads, wake.subscribers(run_id), caught.value

    got, reads, subscribers, error = bounded(events_db, scenario)
    assert (got, reads, subscribers, error.commit_unknown) == ([1], 1, 0, False)


def test_sse_aclose_while_a_read_is_in_flight_returns_the_connection(events_db: Any) -> None:
    """`aclose()` of the SSE body while the inner stream is inside a read, its unit open and its connection
    checked out: the pending step is cancelled, the unit rolls back, the connection goes back to the pool and
    nothing stays subscribed."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(_: AsyncEngine) -> tuple[int, int, int]:
        engine = make_engine(events_db.schema.url)
        try:
            units = SqlUnitOfWorkFactory(engine)
            probe = Probe(units)
            entered = asyncio.Event()

            async def stall() -> None:
                entered.set()
                await asyncio.sleep(30)  # inside the read's unit, after its page

            frames = sse_frames(EventStream(probe, poll_s=30.0).stream(SCOPE, run_id, 0), keepalive_s=0.05)
            assert (await anext(frames)).startswith(b": open")
            first = await anext(frames)
            while first == KEEPALIVE:  # keep-alives may come while the first read connects
                first = await anext(frames)
            assert first.startswith(b"id: 1\n")
            probe.after_read = stall
            await commit(units, run_id, PROGRESS)  # wakes the stream: its next read stalls after its page
            pump = asyncio.ensure_future(anext(frames))
            await asyncio.wait_for(entered.wait(), 5)
            during = engine.pool.checkedout()
            pump.cancel()  # the host's response task ends with the client
            await asyncio.wait({pump})
            await frames.aclose()
            return during, engine.pool.checkedout(), wake.subscribers(run_id)
        finally:
            await engine.dispose()

    assert bounded(events_db, scenario) == (1, 0, 0)  # (checked out in the read, after the close, subscribers)


def test_closing_a_waiting_stream_leaves_no_subscriber(events_db: Any) -> None:
    """`aclose()` at a yield (GeneratorExit), a cancelled consumer while the stream waits (CancelledError), and
    `aclose()` of the SSE body while the stream waits (it cancels the pending step) each unsubscribe: nothing
    is left behind."""
    run_id = events_db.add_run()["run_id"]
    committed(events_db, run_id, PROGRESS)

    async def scenario(engine: AsyncEngine) -> dict[str, int]:
        units = SqlUnitOfWorkFactory(engine)
        counts: dict[str, int] = {}

        events = EventStream(units, poll_s=30.0).stream(SCOPE, run_id, 0)
        await anext(events)
        counts["while open"] = wake.subscribers(run_id)
        await events.aclose()
        counts["aclose at a yield"] = wake.subscribers(run_id)

        consumer = Consumer(EventStream(units, poll_s=30.0).stream(SCOPE, run_id, 0))
        await consumer.received(1)  # the step that delivered it went on into the wait: no I/O between
        await consumer.stop()
        counts["consumer cancelled while waiting"] = wake.subscribers(run_id)

        frames = sse_frames(EventStream(units, poll_s=30.0).stream(SCOPE, run_id, 0), keepalive_s=0.05)
        chunks = [await anext(frames)]
        while not chunks[-1].startswith(b"id: "):  # keep-alives may come while the first read connects
            chunks.append(await anext(frames))
        assert chunks[0].startswith(b": open") and chunks[-1].startswith(b"id: 1\n")
        assert await anext(frames) == KEEPALIVE  # the stream waits
        await frames.aclose()
        counts["sse aclose while waiting"] = wake.subscribers(run_id)
        return counts

    assert bounded(events_db, scenario) == {
        "while open": 1,
        "aclose at a yield": 0,
        "consumer cancelled while waiting": 0,
        "sse aclose while waiting": 0,
    }


def test_stream_refuses_a_bad_cursor_and_bad_settings(events_db: Any) -> None:
    """The stream takes an int cursor of 0 or more (parsing a header is `parse_cursor`'s job), a poll above 0
    and a page of at least 1."""
    run_id = events_db.add_run()["run_id"]

    async def scenario(engine: AsyncEngine) -> None:
        stream = EventStream(SqlUnitOfWorkFactory(engine))
        for cursor, error in ((-1, ValueError), ("3", TypeError), (True, TypeError), (1.0, TypeError)):
            with pytest.raises(error):
                await anext(stream.stream(SCOPE, run_id, cursor))  # type: ignore[arg-type]
        assert wake.subscribers(run_id) == 0

    bounded(events_db, scenario)
    for settings in ({"poll_s": 0}, {"poll_s": float("inf")}, {"page": 0}, {"page": True}):
        with pytest.raises((ValueError, TypeError)):
            EventStream(object(), **settings)  # type: ignore[arg-type]
