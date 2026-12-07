"""The cursor stream: a run's committed events after a cursor, replayed from the outbox, then followed (work item
02.21; design section 7.8 L751-759: "Readers use a cursor, `events(run_id, after_seq)`, and SSE reconnects with
`Last-Event-ID`"; state-events.md section 4 L41, the port `stream(scope, run_id, after_seq) ->
AsyncIterator[Event]`, and section 9 "SSE resume"; row 3).

`EventStream(units).stream(scope, run_id, after_seq)` is an async generator of `Event` envelopes (payloads
already redacted by the outbox, 02.20). `after_seq` is a cursor: the stream yields the run's events with
`seq > after_seq`, in seq order, with no gap and no duplicate. 0 is the start (seqs start at 1). Parsing a
`Last-Event-ID` header is the SSE layer's job (`sse.parse_cursor`).

**Reads.** Each read is a short unit of work of its own, under `scope`, that only reads, and it is closed
before anything is yielded or awaited: no transaction and no pooled connection is held across a `yield` or
a wait, so a slow or parked viewer holds none. In each read, in this order:

1. the run's row, through the scope's repository (`uow.runs.get`): a run outside the scope is `NotFound`,
   like a run that does not exist, raised at the first read, before any event;
2. while the run is terminal, spec 03's `open_operations(uow, run_id)` (# Seam: spec 03 (operations));
3. on the first read only, the run's `event_sequences.last_seq`: a cursor ahead of it is treated like a
   malformed one and replays the run from 0 (row 3: a bad cursor is never an error). Later cursors
   are seqs this stream delivered, so never ahead;
4. the page: ``outbox_events WHERE client_id = :c AND tenant_id = :t AND run_id = :r AND seq > :cursor
   ORDER BY seq LIMIT :page``, with the run row's own client and tenant.

Why the status and the open operations come before the page: runtime writes a terminal status and its
terminal event in one transaction, and dispatch an operation's resolution and its `operation.outcome` in
one. At READ COMMITTED each statement sees every commit that landed before it started, so a terminal
status (or "no open operation") read before the page guarantees that the event committed with it is in
this page or an earlier one. Read after the page, the status could see a commit the page missed, and the
stream would close before sending its terminal event.

**Following.** A full page is read again at once. When the stream has caught up, it ends if the run is
terminal and no operation is open (`open_operations` unset, or False); otherwise it waits on its `wake`
handle for up to `poll_s`, then reads again. A commit in this process wakes it at once (the outbox notifies
after the commit lands); the poll finds a commit made by another process. The stream subscribes once,
before its first read, and clears the handle before each read, so a commit that lands after a read's
snapshot wakes the next wait: none is lost between a read and its wait.

**Ending.** It is a plain async generator: when it ends, raises, or is closed (`aclose()` raises
`GeneratorExit` at its `yield`; a cancelled consumer raises `CancelledError` in its read or its wait), its
`finally` unsubscribes, and the read in progress, if any, rolls back and closes. Nothing is left behind.

Pattern from hermes-agent@0a374d167 gateway/hosted_rooms.py:read_events (L1140-1171): one short
transaction per page, the parent row read first, then ``seq > ? ORDER BY seq ASC LIMIT ?``; with changes:
Postgres and the scope's client and tenant; a cursor ahead of the log is replayed from the start where
Hermes raises ``since_seq is ahead of the hosted room log`` (L1153-1154), because row 3 forbids an
error for a bad cursor; no byte cap on a page (L1155-1171: Hermes returns one page as one response, and
this stream yields one event at a time). The stream around it is opencode@aec0b9a
packages/core/src/event.ts:durable (L585-603): subscribe to the aggregate's wake, then read after the
cursor, and read again on each wake; with changes: pages, a poll fallback (opencode's wake is in-process
only), and the close rule. reference-app@bc909070 backend/app/services/chat_run_manager.py:iter_events
(L616-692) also subscribes before its snapshot ("so no event slips through the replay->live boundary"),
polls every 1.0 s and ends after the terminal event. Hermes's run stream (gateway/platforms/
api_server_runs.py:_handle_run_events, L1064-1153) replays a 1,000-event memory backlog that dies with the
process (L116-160), so not taken: the outbox is the backlog.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import select

from agentogami.contracts import TERMINAL_RUN_STATUSES, Event, Scope, UnitOfWork, UnitOfWorkFactory
from agentogami.kernel.events import wake
from agentogami.kernel.state import tables
from agentogami.kernel.state.erased import require_not_erased

__all__ = ["PAGE", "POLL_S", "EventStream", "OpenOperations"]

# Does the run still have an `admitted` or `unknown` operation? Spec 03's seam: stage 2 has no `operations`
# table, so the default is None (no open operation).
OpenOperations = Callable[[UnitOfWork, str], Awaitable[bool]]

POLL_S = 1.0  # state-events.md section 5 row 02.21: "with a 1 s poll fallback"; reference's `idle_timeout=1.0`
PAGE = 500  # OBSERVED (hermes): gateway/hosted_rooms.py:MAX_LOG_LIMIT (L33), its most rows per page

_ENVELOPE = tuple(Event.model_fields)  # the outbox row's envelope columns


@dataclass(frozen=True)
class _Read:
    cursor: int  # the cursor the page was read after: the caller's, or 0 when it was ahead
    events: list[Event]
    full: bool  # the page is full: read again at once
    ended: bool  # terminal with no open operation, as read before the page


class EventStream:
    """`stream(scope, run_id, after_seq)` on the state core's units of work (the module docstring)."""

    def __init__(
        self,
        units: UnitOfWorkFactory,
        *,
        poll_s: float = POLL_S,
        page: int = PAGE,
        open_operations: OpenOperations | None = None,
    ) -> None:
        if isinstance(poll_s, bool) or not isinstance(poll_s, (int, float)):
            raise TypeError(f"poll_s is a number of seconds, not {type(poll_s).__name__}")
        if not (math.isfinite(poll_s) and poll_s > 0):
            raise ValueError("poll_s is a finite number of seconds above 0")
        if isinstance(page, bool) or not isinstance(page, int):
            raise TypeError(f"page is an int, not {type(page).__name__}")
        if page < 1:
            raise ValueError("page is at least 1")
        self._units = units
        self._poll_s = float(poll_s)
        self._page = page
        self._open_operations = open_operations

    async def stream(self, scope: Scope, run_id: str, after_seq: int) -> AsyncIterator[Event]:
        """The run's events with `seq > after_seq`, in order, then each new one, until the run is terminal
        and has no open operation. Raises `NotFound` at the first read for a run outside `scope`, and
        `StateUnavailable` when the store is (I12: the client reconnects from its cursor)."""
        if isinstance(after_seq, bool) or not isinstance(after_seq, int):
            raise TypeError(f"after_seq is an int cursor, not {type(after_seq).__name__}: parse a header with sse.parse_cursor")
        if after_seq < 0:
            raise ValueError("after_seq is 0 (the start) or more")
        handle = wake.subscribe(run_id)  # once, before the first read
        try:
            cursor, first = after_seq, True
            while True:
                # Cleared before the read: a commit that lands after this read's snapshot sets it again,
                # so the wait below returns at once instead of missing it until the poll.
                handle.clear()
                read = await self._read(scope, run_id, cursor, first=first)
                first = False
                cursor = read.cursor
                for event in read.events:  # the read's unit of work is closed: nothing is held here
                    cursor = event.seq
                    yield event
                if read.full:
                    continue
                if read.ended:
                    return
                await handle.wait(self._poll_s)
        finally:
            wake.unsubscribe(handle)

    async def _read(self, scope: Scope, run_id: str, cursor: int, *, first: bool) -> _Read:
        """One read, in its own unit of work, closed when this returns (the module docstring, "Reads")."""
        async with self._units(scope) as uow:
            # 1. The status first: a terminal status read here means its terminal event, committed in the
            # same transaction, is in the page below or an earlier one. The page first could miss it and
            # still see the status, and the stream would close without sending it.
            await require_not_erased(uow, run_id)  # S5: the receipt wins before any `runs` decode
            run = await uow.runs.get(run_id)  # type: ignore[attr-defined]  # the state core's scoped repository
            ended = run.status in TERMINAL_RUN_STATUSES
            if ended and self._open_operations is not None:
                # Seam: spec 03 (operations). Asked before the page for the same reason as the status: a
                # resolution commits with its `operation.outcome`, which the page then includes.
                ended = not await self._open_operations(uow, run_id)
            session = uow.session  # type: ignore[attr-defined]
            if first:
                sequences = tables.event_sequences
                last_seq = (
                    await session.execute(
                        select(sequences.c.last_seq).where(
                            sequences.c.client_id == run.client_id,
                            sequences.c.tenant_id == run.tenant_id,
                            sequences.c.run_id == run_id,
                        )
                    )
                ).scalar_one_or_none() or 0
                if cursor > last_seq:
                    cursor = 0  # ahead of the run's last seq: replay from the start (row 3)
            outbox = tables.outbox_events
            page = await session.execute(
                select(*(outbox.c[name] for name in _ENVELOPE))
                .where(
                    outbox.c.client_id == run.client_id,
                    outbox.c.tenant_id == run.tenant_id,
                    outbox.c.run_id == run_id,
                    outbox.c.seq > cursor,
                )
                .order_by(outbox.c.seq)
                .limit(self._page)
            )
            events = [Event.model_validate(dict(row)) for row in page.mappings()]
        return _Read(cursor=cursor, events=events, full=len(events) == self._page, ended=ended)
