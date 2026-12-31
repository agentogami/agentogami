"""The outbox: `emit` queues an event on a unit of work, and the unit's final event flush writes it
in the same transaction (work item 02.20; design section 5 L481-486, the envelope; section 7.8 L758,
seq allocation, and L769, redaction; state-events.md section 4 L41, the port, and its "Rules": the
lock order and the event flush).

`emit(uow, draft)` checks the draft, redacts its payload with `StreamRedactor`'s rules
(`redact.redact_payload`), validates the redacted payload against its type's schema
(`registry.validate_payload`, which refuses a type with no schema) and queues it. It touches no
database. The first emit registers queue closure with `uow.before_commit`. Closure stays
at that original position, preserving late-emit refusal. The unit executes events' SQL
only after all ordinary hooks (including dynamically appended hooks), its business
flush and its private retained publication guard. Registration is then sealed (D272).

The final flush runs inside the transaction, after all ordinary business work:
1. For each run with queued events, in `run_id` order, it reads the run's row through the unit's
   scoped repository (`uow.runs.get`): the envelope's `client_id`, `session_id`, `root_run_id` and
   `parent_run_id`, and the row's `tenant_id`, come from there, never from the draft. A run outside the
   unit's scope is `NotFound`, and the unit rolls back. These reads take no lock.
2. For each run, in `run_id` order (sorted in Python, as `lock_order` asks), one statement takes the
   run's sequence row and adds the run's event count ``n``, creating the row on the run's first event:

       INSERT INTO event_sequences (client_id, tenant_id, run_id, last_seq) VALUES (:c, :t, :r, :n)
       ON CONFLICT (run_id) DO UPDATE SET last_seq = event_sequences.last_seq + excluded.last_seq
       RETURNING event_sequences.last_seq

   The run's events get ``last_seq - n + 1 .. last_seq`` in emit order. This is the spec's
   ``UPDATE event_sequences SET last_seq = last_seq + n ... RETURNING`` with the row's creation folded
   in: on READ COMMITTED, Postgres resolves ``INSERT ... ON CONFLICT DO UPDATE`` to exactly one of the
   two, also when two transactions create the same row at once (the second waits for the first, then
   updates the committed row, or inserts if the first rolled back). One statement, so no
   update-then-insert retry loop. The row lock it takes is held until COMMIT, so seq N+1 cannot commit
   before seq N, and a rollback gives the numbers back: no gap (design L758).
3. `ts` is read once the locks are held, so a later seq never carries an earlier time on one clock;
   each event gets a new `event_id` and `schema_version` 1, and every row goes in one INSERT.

Lock order (`agentogami.kernel.state.lock_order`): the sequence rows are the transaction's last locks,
because components take their `runs` and `budget_scopes` locks in the unit's body or ordinary
hooks, before the retained publication guard and final outbox SQL. Within the flush, sorted `run_id`s keep two units
that emit for the same runs from waiting on each other. An emit after the flush has run would need a
second flush, out of that order, so it is refused and the unit rolls back.

Where to emit: in the unit's body, or in a `before_commit` hook registered before the first emit (it runs
before queue closure). Never from a later `before_commit` hook (the queue is closed: refused, and the
unit rolls back), and never from an `after_commit` hook: the unit is closed by then, so `emit` raises,
and the unit of work only logs an `after_commit` error and the commit stands, so the event is lost.

Pattern from opencode@aec0b9a packages/core/src/event.ts:commitDurableEvent (L205-351): in one
transaction, read the aggregate's sequence row, number the event ``latest + 1``, insert it, and upsert
the sequence row with ``onConflictDoUpdate`` (L325-331), with changes: SQLite's single writer
(``behavior: "immediate"``, L351) becomes the Postgres row lock of the upsert, taken before the events
are numbered; seqs start at 1 (``Event.seq`` is at least 1, a cursor's 0 is the start); several events
and several runs flush together; the identity comes from the run row; and the replay and ownership
checks are not taken (event ids are generated here, never replayed). The upsert form is
langgraph@49cce0c libs/checkpoint-postgres/langgraph/checkpoint/postgres/base.py:UPSERT_CHECKPOINTS_SQL
(L137-144) on Postgres. Hermes allocates a room's seq in the transaction that appends the event, behind
SQLite's write lock (hermes-agent@0a374d167 gateway/hosted_rooms.py:append_event, L942-980, "payload
must be an object" L956), which is the same discipline; its in-process run streams number events in
memory (gateway/platforms/api_server_runs.py:_RunStream, L116), which is not durable, so not taken.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Any
from uuid import uuid4
from weakref import WeakKeyDictionary

from sqlalchemy import insert
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.contracts import Event, EventDraft, EventType, Run
from agentogami.kernel.events import wake
from agentogami.kernel.events.redact import redact_payload
from agentogami.kernel.events.registry import validate_payload
from agentogami.kernel.state import SqlUnitOfWork, tables

__all__ = ["SCHEMA_VERSION", "emit", "envelope", "prepare_payload"]

# The events whose commit leaves a run for a worker to claim: a saved run, and one asked to go on.
_CLAIMABLE = frozenset({EventType.RUN_ADMITTED, EventType.RUN_RESUME_REQUESTED})

SCHEMA_VERSION = 1  # the envelope's own version (spec 01 section 4.2; design section 5 L481)


@dataclass
class _Queue:
    """One unit of work's queued events, as (draft, redacted payload), in emit order."""

    events: list[tuple[EventDraft, dict[str, Any]]] = field(default_factory=list)
    flushed: bool = False


# Each unit of work's queue, dropped with the unit of work.
_queues: WeakKeyDictionary[SqlUnitOfWork, _Queue] = WeakKeyDictionary()


def prepare_payload(draft: EventDraft) -> dict[str, Any]:
    """The payload `emit` stores for `draft`: redacted with `StreamRedactor`'s rules, then validated
    against its type's schema, so what is checked is what is written and a validation error never
    holds a secret. Raises `UnregisteredEventType`, pydantic's `ValidationError` or the redactor's
    `ValueError`."""
    return validate_payload(draft.type, redact_payload(draft.model_dump(mode="json")["payload"]))


def emit(uow: SqlUnitOfWork, draft: EventDraft) -> None:
    """Queue `draft` on `uow`; its final event phase writes it (the module docstring). No
    database access here. Raises `TypeError` for a non-draft, `UnregisteredEventType` or a
    `ValueError` for a payload that cannot be stored, and `RuntimeError` when `uow` is not open or has
    already closed its event queue. A refused event is not queued.

    Emit in the unit's body, or in a `before_commit` hook registered before the first emit. Never from a
    later `before_commit` hook (refused: the queue is closed, and the unit rolls back) and never from an
    `after_commit` hook (the unit is closed, so `emit` raises, and the unit of work only logs an
    `after_commit` error: the commit stands and the event is lost)."""
    if not isinstance(draft, EventDraft):
        raise TypeError(f"emit takes an EventDraft, not {type(draft).__name__}")
    draft = EventDraft.model_validate(draft)  # a constructed or copied draft is checked again
    payload = prepare_payload(draft)
    _ = uow.session  # raises RuntimeError unless the unit of work is open; opens no transaction
    queue = _queues.get(uow)
    if queue is None:
        queue = _Queue()
        uow.before_commit(partial(_close_queue, uow, queue))
        uow.after_commit(partial(_wake, queue))  # 02.21: registered while the unit is open, like the flush
        # Registration may fail in the sealed final phase. Do not leave behind
        # an unregistered queue that a second caught emit could silently reuse.
        _queues[uow] = queue
    elif queue.flushed:
        raise RuntimeError(
            "an event was emitted after the outbox flushed this unit of work's events: emit in the body, "
            "or in a before_commit hook registered before the first emit"
        )
    queue.events.append((draft, payload))


def envelope(
    draft: EventDraft,
    payload: dict[str, Any],
    *,
    seq: int,
    event_id: str,
    ts: datetime,
    client_id: str,
    session_id: str,
    root_run_id: str,
    parent_run_id: str | None,
) -> Event:
    """The design section 5 envelope of `draft`, with what the flush assigns and reads."""
    return Event(
        schema_version=SCHEMA_VERSION,
        event_id=event_id,
        seq=seq,
        ts=ts,
        type=draft.type,
        client_id=client_id,
        session_id=session_id,
        run_id=draft.run_id,
        segment_id=draft.segment_id,
        root_run_id=root_run_id,
        parent_run_id=parent_run_id,
        op_id=draft.op_id,
        attempt_id=draft.attempt_id,
        payload=payload,
    )


async def _close_queue(uow: SqlUnitOfWork, queue: _Queue) -> None:
    queue.flushed = True
    uow._set_event_flush(partial(_flush, uow, queue))


async def _flush(uow: SqlUnitOfWork, queue: _Queue) -> None:
    by_run: dict[str, list[tuple[EventDraft, dict[str, Any]]]] = {}
    for item in queue.events:
        by_run.setdefault(item[0].run_id, []).append(item)
    run_ids = sorted(by_run)
    runs: dict[str, Run] = {run_id: await uow.runs.get(run_id) for run_id in run_ids}
    session = uow.session
    sequences = tables.event_sequences
    first_seq: dict[str, int] = {}
    for run_id in run_ids:
        run, count = runs[run_id], len(by_run[run_id])
        upsert = pg_insert(sequences).values(
            client_id=run.client_id, tenant_id=run.tenant_id, run_id=run_id, last_seq=count
        )
        upsert = upsert.on_conflict_do_update(
            index_elements=[sequences.c.run_id],
            set_={"last_seq": sequences.c.last_seq + upsert.excluded.last_seq},
        ).returning(sequences.c.last_seq)
        last_seq = (await session.execute(upsert)).scalar_one()
        first_seq[run_id] = last_seq - count + 1
    ts = datetime.now(timezone.utc)
    rows = []
    for run_id in run_ids:
        run = runs[run_id]
        for offset, (draft, payload) in enumerate(by_run[run_id]):
            event = envelope(
                draft,
                payload,
                seq=first_seq[run_id] + offset,
                event_id=str(uuid4()),
                ts=ts,
                client_id=run.client_id,
                session_id=run.session_id,
                root_run_id=run.root_run_id,
                parent_run_id=run.parent_run_id,
            )
            rows.append({**event.model_dump(mode="json"), "ts": event.ts, "tenant_id": run.tenant_id})
    if rows:
        await session.execute(insert(tables.outbox_events), rows)


async def _wake(queue: _Queue) -> None:
    """The unit's `after_commit` hook (work item 02.21): wake this process's cursor streams of the runs
    whose events just committed, and its worker's claim loop when one of those runs waits to be claimed. It runs
    only once the commit has landed, and a rollback runs no `after_commit` hook (`agentogami.kernel.state.uow`),
    so a rolled-back unit wakes no one."""
    names = {draft.run_id for draft, _ in queue.events}
    if any(draft.type in _CLAIMABLE for draft, _ in queue.events):
        names.add(wake.CLAIMABLE)
    wake.notify(names)
