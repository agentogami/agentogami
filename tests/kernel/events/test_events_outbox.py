"""T02.20 cursor race: the outbox (work item 02.20; state-events.md section 4 "Rules", the
lock order and the event flush; section 6 T02.20 row L94; design section 5 L481-486 and
section 7.8 L758, L769).

`emit(uow, draft)` only queues: it validates and redacts the payload and touches no database. The unit of
work's final event flush, after ordinary business hooks and publication guards, reads the run's identity and takes its
`event_sequences` row lock, the transaction's last lock, assigns contiguous seqs in emit order and
inserts the envelopes. The row lock is held until COMMIT, so seq N+1 cannot commit before seq N, and a
rolled-back flush gives its seqs back, so no gap is left.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

import event_golden_writer as golden
from agentogami.contracts import BudgetScopeKey, BudgetScopeKind, Event, EventDraft, EventType, NotFound, Scope
from agentogami.kernel.events import outbox, redact, registry
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.lock_order import scope_lock_key

pytestmark = pytest.mark.postgres

SCOPE = Scope(client_id="c1", tenant_id="t1")
UNITS = 20
SEQS = "SELECT seq FROM outbox_events WHERE run_id = :r ORDER BY seq"
# Secret-shaped test values, built in pieces so the source holds no literal key.
ANTHROPIC_KEY = "sk-ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"


class _RolledBack(Exception):
    """Raised inside a unit of work to roll it back on purpose."""


def draft(run_id: str, payload: dict[str, Any] | None = None, type_: EventType = EventType.PROGRESS_NOTICE) -> EventDraft:
    return EventDraft(type=type_, run_id=run_id, segment_id=None, op_id=None, attempt_id=None, payload=payload or {})


async def seqs_in(uow: Any, run_id: str) -> list[int]:
    """The seqs this unit of work sees for `run_id`: the committed ones and its own."""
    return [seq for (seq,) in await uow.session.execute(text(SEQS), {"r": run_id})]


async def after_outbox_sql(uow: Any, callback: Any) -> None:
    """D272 rendezvous after real INSERT, not an ordinary business hook.

    SQLAlchemy's installed AdaptedConnection.run_async (engine/interfaces.py)
    awaits the test callback inside this connection's cursor event. No SQL,
    transaction, sequence assertion or production flush is replaced.
    """
    connection = await uow.session.connection()
    def inserted(conn, cursor, statement, parameters, context, executemany):
        compiled = context.compiled
        if context.isinsert and compiled is not None and getattr(compiled.statement, 'table', None) is tables.outbox_events:
            conn.connection.dbapi_connection.run_async(lambda driver: callback())
    event.listen(connection.sync_connection, 'after_cursor_execute', inserted)


def test_seq_contiguous_and_commit_ordered_under_concurrent_emitters(events_db: Any) -> None:
    """20 concurrent units of work emit two events each on one run that has no sequence row yet; every
    third rolls back after its flush, holding the lock until then. The committed seqs are 1..N with no
    gap, each unit's two events are adjacent and in emit order, and commit order is seq order: when a
    unit has been given its seqs, every lower seq has already committed (it sees exactly 1..its own),
    and a reader polling meanwhile only ever sees a gap-free prefix."""
    run_id = events_db.add_run()["run_id"]
    seen_in_unit: dict[int, list[int]] = {}
    snapshots: list[list[int]] = []

    async def unit(factory: SqlUnitOfWorkFactory, i: int) -> None:
        async with factory(SCOPE) as uow:
            emit(uow, draft(run_id, {"unit": i, "n": 0}))
            emit(uow, draft(run_id, {"unit": i, "n": 1}))

            async def after_flush() -> None:
                seen_in_unit[i] = await seqs_in(uow, run_id)
                await asyncio.sleep(random.Random(i).uniform(0, 0.02))  # others queue on the lock meanwhile
                if i % 3 == 0:
                    raise _RolledBack(i)

            await after_outbox_sql(uow, after_flush)

    async def reader(engine: AsyncEngine, stop: asyncio.Event) -> None:
        async with engine.connect() as conn:
            while not stop.is_set():
                snapshots.append([seq for (seq,) in await conn.execute(text(SEQS), {"r": run_id})])
                await conn.rollback()
                await asyncio.sleep(0.002)

    async def go(engine: AsyncEngine) -> list[BaseException | None]:
        factory = SqlUnitOfWorkFactory(engine)
        stop = asyncio.Event()
        watcher = asyncio.create_task(reader(engine, stop))
        try:
            return await asyncio.wait_for(
                asyncio.gather(*(unit(factory, i) for i in range(UNITS)), return_exceptions=True), timeout=60
            )
        finally:
            stop.set()
            await watcher

    outcomes = events_db.run(go)
    rolled_back = {i for i in range(UNITS) if i % 3 == 0}
    assert {i: type(o).__name__ for i, o in enumerate(outcomes) if o is not None} == dict.fromkeys(rolled_back, "_RolledBack")
    committed = 2 * (UNITS - len(rolled_back))
    assert events_db.seqs(run_id) == list(range(1, committed + 1))
    assert events_db.last_seq(run_id) == [committed]
    assert len(seen_in_unit) == UNITS
    for i, seen in seen_in_unit.items():
        assert seen == list(range(1, seen[-1] + 1)), (i, seen)
    assert len(snapshots) > 1
    for snapshot in snapshots:
        assert snapshot == list(range(1, len(snapshot) + 1)), snapshot
    by_unit: dict[int, list[tuple[int, int]]] = {}
    for row in events_db.rows(run_id):
        by_unit.setdefault(row["payload"]["unit"], []).append((row["payload"]["n"], row["seq"]))
    assert set(by_unit) == set(range(UNITS)) - rolled_back
    for pairs in by_unit.values():
        (n0, first), (n1, second) = pairs
        assert (n0, n1, second) == (0, 1, first + 1)


def test_rolled_back_emit_leaves_no_gap(events_db: Any) -> None:
    """A rollback after the flush gives its seqs back, also when it created the run's sequence row (the
    run's first event); a rollback before the flush never took them. The next commit continues the
    sequence with no gap."""
    run_id = events_db.add_run()["run_id"]

    def unit(count: int, *, fail: str | None = None) -> None:
        async def go(engine: AsyncEngine) -> None:
            async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
                for n in range(count):
                    emit(uow, draft(run_id, {"n": n}))
                if fail == "in the body":
                    raise _RolledBack(fail)

                async def after_flush() -> None:
                    if fail == "after the flush":
                        raise _RolledBack(fail)

                await after_outbox_sql(uow, after_flush)

        if fail is None:
            events_db.run(go)
        else:
            with pytest.raises(_RolledBack, match=fail):
                events_db.run(go)

    unit(1, fail="after the flush")  # it created the sequence row, then rolled back
    assert (events_db.seqs(run_id), events_db.last_seq(run_id)) == ([], [])
    unit(2)
    assert (events_db.seqs(run_id), events_db.last_seq(run_id)) == ([1, 2], [2])
    unit(1, fail="in the body")
    unit(3, fail="after the flush")
    unit(1)
    assert (events_db.seqs(run_id), events_db.last_seq(run_id)) == ([1, 2, 3], [3])


def test_acme_late_commit_event_not_skipped_by_cursor(events_db: Any) -> None:
    """Two connections: the first holds its emit open after its flush (it has seq N) while the second
    emits. The second waits on the run's sequence row, and a reader sees neither N nor N+1, so a cursor
    can never pass N before N commits. The first commits N, then the second gets N+1. Then the same with
    the first rolling back: the second gets N, not N+1, so no gap is left."""
    run_id = events_db.add_run()["run_id"]

    async def go(engine: AsyncEngine, *, first_commits: bool) -> tuple[list[int], list[int]]:
        factory = SqlUnitOfWorkFactory(engine)
        holding, release, second_flushed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        second_pid: list[int] = []

        async def first() -> None:
            async with factory(SCOPE) as uow:
                emit(uow, draft(run_id, {"who": "first"}))

                async def hold() -> None:
                    holding.set()
                    await release.wait()
                    if not first_commits:
                        raise _RolledBack("first")

                await after_outbox_sql(uow, hold)

        async def second() -> None:
            async with factory(SCOPE) as uow:
                second_pid.append((await uow.session.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                emit(uow, draft(run_id, {"who": "second"}))

                async def flushed() -> None:
                    second_flushed.set()

                await after_outbox_sql(uow, flushed)

        first_task = asyncio.create_task(first())
        await asyncio.wait_for(holding.wait(), timeout=10)
        second_task = asyncio.create_task(second())
        async with engine.connect() as watcher:
            for _ in range(500):  # until the second's flush waits on the lock the first holds
                if second_pid and (await watcher.execute(
                    text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted"), {"pid": second_pid[0]}
                )).scalar_one():
                    break
                await watcher.rollback()
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("the second emit never waited on the sequence row")
            await watcher.rollback()
            assert not second_flushed.is_set()
            during = [seq for (seq,) in await watcher.execute(text(SEQS), {"r": run_id})]
            await watcher.rollback()
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first_task, second_task, return_exceptions=True), timeout=10)
        assert [type(r).__name__ for r in results] == ["NoneType" if first_commits else "_RolledBack", "NoneType"]
        return during, [seq for (seq,) in (await _all(engine, run_id))]

    during, after = events_db.run(lambda engine: go(engine, first_commits=True))
    assert during == [] and after == [1, 2]
    assert [row["payload"]["who"] for row in events_db.rows(run_id)] == ["first", "second"]
    during, after = events_db.run(lambda engine: go(engine, first_commits=False))
    assert during == [1, 2] and after == [1, 2, 3]
    assert [row["payload"]["who"] for row in events_db.rows(run_id)] == ["first", "second", "second"]


async def _all(engine: AsyncEngine, run_id: str) -> list[Any]:
    async with engine.connect() as conn:
        return list(await conn.execute(text(SEQS), {"r": run_id}))


def test_event_payload_redacted_and_golden_roundtrip(events_db: Any) -> None:
    """Every stage-2 type, emitted with secret-shaped values in its payload (a type whose owner has pinned its
    fields, `run.admitted`, with its own fields instead), is stored redacted, as the envelope its golden
    shows; each golden reads back as an `Event` and renders to the same bytes."""
    run_id = events_db.add_run()["run_id"]
    drafts = golden.drafts(run_id)
    assert [d.type for d in drafts] == list(EventType)

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            for each in drafts:
                emit(uow, each)

    events_db.run(go)
    stored = events_db.rows(run_id)
    assert golden.check() == []
    assert len(stored) == len(drafts) == len(golden.expected_files())
    for row, each in zip(stored, drafts, strict=True):
        text_ = golden.GOLDEN_DIR.joinpath(golden.file_name(each.type)).read_text(encoding="utf-8")
        expected = Event.model_validate_json(text_)
        assert golden.render(expected) == text_  # the golden reads back as an Event, byte for byte
        assert ANTHROPIC_KEY not in text_ and AWS_KEY_ID not in text_
        assert ("[REDACTED]" in text_) == (each.type not in golden.PINNED_PAYLOADS), each.type  # a pinned payload has none
        envelope = {key: row[key] for key in Event.model_fields}
        event = Event.model_validate(envelope)
        assert ANTHROPIC_KEY not in json.dumps(row["payload"]) and AWS_KEY_ID not in json.dumps(row["payload"])
        same = ("schema_version", "seq", "type", "segment_id", "op_id", "attempt_id", "payload")
        assert {k: getattr(event, k) for k in same} == {k: getattr(expected, k) for k in same}, each.type


def test_nul_in_a_payload_is_removed_so_the_event_flushes_and_commits(events_db: Any) -> None:
    """JSONB cannot hold U+0000: a NUL in a value or a key (a model-chosen tool name in `tool.denied`)
    made the flush's INSERT fail with `UntranslatableCharacter` and roll the emitter's whole transaction
    back, on every retry. `emit` removes it with the rest of the redaction, so the event is stored, with
    no NUL in it, in the same transaction as the emitter's other writes."""
    run_id = events_db.add_run()["run_id"]
    payload = {
        "tool": "sea\x00rch",
        "reason": "not on the \x00allow list",
        "args": {"na\x00me": ["a\x00b", {"deep\x00": "v\x00"}, 7]},
        "\x00": "a key that is only a NUL",
    }

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            emit(uow, draft(run_id, payload, EventType.TOOL_DENIED))

    events_db.run(go)
    [row] = events_db.rows(run_id)
    assert row["payload"] == {
        "tool": "search",
        "reason": "not on the allow list",
        "args": {"name": ["ab", {"deep": "v"}, 7]},
        "": "a key that is only a NUL",
    }
    assert "\x00" not in json.dumps(row["payload"], ensure_ascii=False) and "\\u0000" not in json.dumps(row["payload"])
    assert events_db.last_seq(run_id) == [1]


def test_payload_is_redacted_before_it_is_validated(events_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """`prepare_payload` redacts, then validates, so what the schema checks is what is written and a
    validation error never holds a secret. The payload that reaches `validate_payload` holds no secret:
    neither the secret-shaped key nor the value the vault registered."""
    registered = "vault-value-" + "7f3a9c2e"  # a value the vault registered, not secret-shaped by itself
    seen: list[str] = []
    validate = outbox.validate_payload

    def spy(event_type: EventType, payload: Any) -> dict[str, Any]:
        seen.append(json.dumps(payload))
        return validate(event_type, payload)

    monkeypatch.setattr(outbox, "validate_payload", spy)
    run_id = events_db.add_run()["run_id"]

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            emit(uow, draft(run_id, {"reason": f"rejected {ANTHROPIC_KEY}", "nested": [{registered: registered}]}))

    saved = list(redact._RUNTIME_VALUES)  # the registry is process-wide: put it back as it was
    redact.register_secret_value(registered)
    try:
        events_db.run(go)
    finally:
        redact._RUNTIME_VALUES[:] = saved
    assert len(seen) == 1 and "[REDACTED]" in seen[0]
    assert ANTHROPIC_KEY not in seen[0] and registered not in seen[0]
    [row] = events_db.rows(run_id)
    assert row["payload"] == {"reason": "rejected [REDACTED]", "nested": [{"[REDACTED]": "[REDACTED]"}]}


def test_unknown_unregistered_or_invalid_events_are_refused_and_queue_nothing(
    events_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A type name outside `EventType` does not parse; a member with no schema, and a payload its schema
    refuses, are refused by `emit` with nothing queued. The good event in the same unit is the only one
    written."""
    run_id = events_db.add_run()["run_id"]
    with pytest.raises(ValidationError):
        EventDraft(type="run.exploded", run_id=run_id, segment_id=None, op_id=None, attempt_id=None, payload={})

    class Pinned(registry.OpenPayload):
        reason: str

    monkeypatch.delitem(registry.PAYLOAD_SCHEMAS, EventType.RUN_CLAIMED)
    monkeypatch.setitem(registry.PAYLOAD_SCHEMAS, EventType.TOOL_DENIED, Pinned)

    async def go(engine: AsyncEngine) -> None:
        unit = SqlUnitOfWorkFactory(engine)(SCOPE)
        with pytest.raises(RuntimeError, match="not open"):
            emit(unit, draft(run_id))
        async with unit as uow:
            with pytest.raises(registry.UnregisteredEventType):
                emit(uow, draft(run_id, type_=EventType.RUN_CLAIMED))
            with pytest.raises(ValidationError):
                emit(uow, draft(run_id, {"no_reason": True}, EventType.TOOL_DENIED))
            with pytest.raises(TypeError):
                emit(uow, {"type": "progress.notice", "run_id": run_id})  # type: ignore[arg-type]
            emit(uow, draft(run_id, {"reason": "not on the allow list"}, EventType.TOOL_DENIED))

    events_db.run(go)
    assert [(row["seq"], row["type"], row["payload"]) for row in events_db.rows(run_id)] == [
        (1, "tool.denied", {"reason": "not on the allow list"})
    ]


def test_draft_cannot_set_seq_ts_or_identity_and_identity_comes_from_the_run_row(events_db: Any) -> None:
    """A draft refuses the fields events assigns (`seq`, `ts`, `event_id`, `schema_version`) and the ones
    it reads from the run row (client, session, root and parent run). A draft for another client's or
    another tenant's run is `NotFound` at the flush and writes nothing. The stored identity is the run
    row's, a child run's parent included, and a system scope writes the run's own tenant."""
    base = {"type": EventType.RUN_CLAIMED, "segment_id": None, "op_id": None, "attempt_id": None, "payload": {}}
    for field, value in [("seq", 5), ("ts", "2026-10-12T09:00:00Z"), ("event_id", "e-1"), ("schema_version", 1),
                         ("client_id", "c2"), ("session_id", "s-2"), ("root_run_id", "r-2"), ("parent_run_id", "r-3")]:
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            EventDraft(run_id="run-1", **base, **{field: value})

    parent = events_db.add_run()
    child = events_db.add_run(root_run_id=parent["run_id"], parent_run_id=parent["run_id"])
    foreign_client = events_db.add_run(client_id="c2")
    foreign_tenant = events_db.add_run(tenant_id="t2")

    def emit_one(scope: Scope, run_id: str) -> None:
        async def go(engine: AsyncEngine) -> None:
            async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                # `run.claimed`'s fields are pinned (02.31): the payload is the claim's own.
                emit(uow, draft(run_id, {"generation": 1, "segment_id": "seg-1", "worker_id": "w-1"}, EventType.RUN_CLAIMED))

        events_db.run(go)

    for run in (foreign_client, foreign_tenant):
        with pytest.raises(NotFound):
            emit_one(SCOPE, run["run_id"])
        assert (events_db.rows(run["run_id"]), events_db.last_seq(run["run_id"])) == ([], [])

    emit_one(SCOPE, child["run_id"])
    emit_one(Scope.system("c1"), foreign_tenant["run_id"])
    for run in (child, foreign_tenant):
        [row] = events_db.rows(run["run_id"])
        identity = ("client_id", "tenant_id", "session_id", "root_run_id", "parent_run_id")
        assert {k: row[k] for k in identity} == {k: run[k] for k in identity}
        assert (row["seq"], row["schema_version"], row["exported_at"]) == (1, 1, None)
        assert row["ts"].tzinfo is not None
    assert events_db.rows(child["run_id"])[0]["parent_run_id"] == parent["run_id"]
    assert events_db.rows(foreign_tenant["run_id"])[0]["tenant_id"] == "t2"


def test_sequence_lock_taken_after_run_and_budget_locks_without_deadlock(events_db: Any) -> None:
    """02.11's lock-order test with the real `emit`: 30 concurrent transactions over 3 runs that share
    budget rows, each locking its `runs` row FOR UPDATE, then its scope rows in section 9.1 order, then
    emitting; the flush takes the run's sequence row last, creating it on the run's first event. All
    commit, none deadlocks, and each run's seqs are 1..N."""
    runs = [events_db.add_run()["run_id"] for _ in range(3)]
    deployment = events_db.new_id("deployment")
    principals = ("u1", "u2")
    day = "2026-10-12"
    for kind, key, period in [(BudgetScopeKind.DEPLOYMENT, deployment, day),
                              *((BudgetScopeKind.PRINCIPAL, p, day) for p in principals),
                              *((BudgetScopeKind.ROOT_RUN, r, "run") for r in runs)]:
        events_db.execute(tables.budget_scopes.insert().values(
            client_id="c1", tenant_id="t1", kind=kind.value, key=key, period=period, currency="USD",
            allowance=10**12, settled=0, held=0, max_model_requests=None, max_tool_calls=None,
            model_requests=0, tool_calls=0,
        ))
    transactions = 30

    async def transaction(factory: SqlUnitOfWorkFactory, i: int) -> None:
        run_id, principal = runs[i % 3], principals[(i // 3) % 2]
        wanted = [BudgetScopeKey(kind=BudgetScopeKind.DEPLOYMENT, key=deployment, period=day),
                  BudgetScopeKey(kind=BudgetScopeKind.PRINCIPAL, key=principal, period=day),
                  BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run_id, period="run")]
        random.Random(i).shuffle(wanted)
        async with factory(SCOPE) as uow:
            session = uow.session
            await session.execute(text("SELECT generation FROM runs WHERE run_id = :r FOR UPDATE"), {"r": run_id})
            for scope in sorted(wanted, key=scope_lock_key):
                await session.execute(
                    text("UPDATE budget_scopes SET held = held + 1 "
                         "WHERE client_id = 'c1' AND kind = :kind AND key = :key AND period = :period"),
                    {"kind": scope.kind.value, "key": scope.key, "period": scope.period},
                )
                await session.execute(text("SELECT pg_sleep(0.001)"))
            emit(uow, draft(run_id, {"i": i}, EventType.ATTEMPT_ADMITTED))

    async def go(engine: AsyncEngine) -> list[BaseException | None]:
        factory = SqlUnitOfWorkFactory(engine)
        return await asyncio.wait_for(
            asyncio.gather(*(transaction(factory, i) for i in range(transactions)), return_exceptions=True), timeout=60
        )

    assert [o for o in events_db.run(go) if o is not None] == []  # a deadlock shows here (SQLSTATE 40P01)
    for run_id in runs:
        assert events_db.seqs(run_id) == list(range(1, transactions // 3 + 1))
        assert events_db.last_seq(run_id) == [transactions // 3]


def test_several_runs_in_one_unit_lock_their_sequences_in_run_id_order(events_db: Any) -> None:
    """Units that emit for the same three runs, each in its own shuffled order, flush them in `run_id`
    order, so two units never wait on each other's sequence rows: all commit, and each run's events are
    numbered in each unit's emit order."""
    runs = [events_db.add_run()["run_id"] for _ in range(3)]

    async def unit(factory: SqlUnitOfWorkFactory, i: int) -> None:
        order = random.Random(i).sample(runs, k=3)
        async with factory(SCOPE) as uow:
            for n, run_id in enumerate(order * 2):
                emit(uow, draft(run_id, {"unit": i, "n": n}))

    async def go(engine: AsyncEngine) -> list[BaseException | None]:
        factory = SqlUnitOfWorkFactory(engine)
        return await asyncio.wait_for(
            asyncio.gather(*(unit(factory, i) for i in range(UNITS)), return_exceptions=True), timeout=60
        )

    assert [o for o in events_db.run(go) if o is not None] == []
    for run_id in runs:
        rows = events_db.rows(run_id)
        assert [row["seq"] for row in rows] == list(range(1, 2 * UNITS + 1))
        by_unit: dict[int, list[tuple[int, int]]] = {}
        for row in rows:
            by_unit.setdefault(row["payload"]["unit"], []).append((row["seq"], row["payload"]["n"]))
        for pairs in by_unit.values():
            (seq0, n0), (seq1, n1) = pairs
            assert seq1 == seq0 + 1 and n0 < n1


def test_emit_from_an_after_commit_hook_raises_and_the_event_is_lost(events_db: Any, caplog: pytest.LogCaptureFixture) -> None:
    """The emitter rule in `outbox`'s docstrings: the unit is closed in an `after_commit` hook, so `emit`
    raises `RuntimeError`, and the unit of work only logs that error. The commit stands without the event,
    which is why an emitter must emit in the body, or in a `before_commit` hook registered before its
    first emit, and never here."""
    run_id = events_db.add_run()["run_id"]
    raised: list[BaseException] = []

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            emit(uow, draft(run_id, {"where": "body"}))

            async def emits_after_the_commit() -> None:
                try:
                    emit(uow, draft(run_id, {"where": "after_commit"}))
                except RuntimeError as error:
                    raised.append(error)
                    raise

            uow.after_commit(emits_after_the_commit)

    with caplog.at_level(logging.ERROR, logger="agentogami.kernel.state.uow"):
        events_db.run(go)  # the commit stands: nothing is raised to the emitter
    assert len(raised) == 1 and "not open" in str(raised[0])
    assert [record.exc_info[1] for record in caplog.records if record.exc_info] == raised
    assert [row["payload"] for row in events_db.rows(run_id)] == [{"where": "body"}]


def test_nothing_written_when_the_unit_of_work_rolls_back_and_emit_does_no_io(events_db: Any) -> None:
    """`emit` only queues: after three emits the session has not begun a transaction. A body that then
    raises writes nothing, no event and no sequence row. An emit after the flush (from a hook that runs
    after it) is refused, and the whole unit rolls back."""
    run_id = events_db.add_run()["run_id"]

    async def body_raises(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            for n in range(3):
                emit(uow, draft(run_id, {"n": n, "key": ANTHROPIC_KEY}))
            assert not uow.session.in_transaction()
            raise _RolledBack("body")

    async def late_emit(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            emit(uow, draft(run_id, {"n": 0}))

            async def emits_after_the_flush() -> None:
                emit(uow, draft(run_id, {"n": 1}))

            uow.before_commit(emits_after_the_flush)

    with pytest.raises(_RolledBack):
        events_db.run(body_raises)
    with pytest.raises(RuntimeError, match="after the outbox flushed"):
        events_db.run(late_emit)
    assert (events_db.rows(run_id), events_db.last_seq(run_id)) == ([], [])
