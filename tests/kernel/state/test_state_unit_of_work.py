"""T02.10: the unit of work and its engine (work item 02.10; state-events.md section 4 "Rules";
contracts `UnitOfWork`, `UnitOfWorkFactory`, `Conflict`, `StateUnavailable`; rules 4 and 5).

- Commit hooks run in registration order: `before_commit` inside the transaction, `after_commit`
  only once the commit has landed, and never after a rollback; an `after_commit` error never undoes
  the commit.
- A rolled-back unit of work leaves nothing behind.
- The two unique keys a caller can race on map to `Conflict`: `request_key_reused`, and
  `session_busy` naming the run that holds the session and its status (a read after the violation).
- A connection lost in the body is `StateUnavailable(commit_unknown=False)`; lost during COMMIT it is
  `StateUnavailable(commit_unknown=True)`, and the commit is tried once, never again (I7).
- A database error swallowed in the body outside `session.begin_nested()` leaves the transaction
  aborted, so COMMIT would silently become ROLLBACK: the unit of work raises, runs no `after_commit`
  hook and commits nothing. The same error swallowed inside a savepoint is harmless.
- The session-busy read names a run only inside the unit's own scope; an error the server answers
  COMMIT with is translated as in the body; a cancellation during COMMIT propagates and is logged.
- The engine is Postgres through psycopg 3 only, with no fallback (design section 4.1 rule 3).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, insert, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from agentogami.contracts import (
    Conflict,
    ConflictKind,
    RunStatus,
    Scope,
    StateUnavailable,
    UnitOfWork,
    UnitOfWorkFactory,
)
from agentogami.kernel.state import SqlUnitOfWorkFactory, event_loop, make_engine, tables
from agentogami.testing import db as testing_db

SCOPE = Scope(client_id="c1", tenant_id="t1")
# Nothing listens on port 1. `connect_timeout`: on Windows the selector loop never sees a refused
# connection, so psycopg 3.3.6 waits out its own default connect timeout, 130 s
# (psycopg/conninfo.py:_DEFAULT_CONNECT_TIMEOUT); 1 s keeps the test short.
UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"


class Boom(Exception):
    """The caller's own error, which the unit of work must re-raise unchanged."""


async def _committed(engine: AsyncEngine, run_id: str) -> bool:
    """Whether another connection sees the run: the commit has landed."""
    async with engine.connect() as other:
        found = await other.execute(select(tables.runs.c.run_id).where(tables.runs.c.run_id == run_id))
        return found.first() is not None


def _count(state_db: Any, table: str, column: str, value: str) -> int:
    [(count,)] = state_db.execute(f"SELECT count(*) FROM {table} WHERE {column} = :v", {"v": value})
    return count


def test_unit_of_work_runs_commit_hooks_in_order(state_db: Any) -> None:
    """`before_commit` hooks run in registration order inside the transaction (the run is not yet
    visible elsewhere), hooks registered by a hook included; `after_commit` hooks run in order once
    the commit is visible."""
    row = state_db.run_row()
    seen: list[tuple[str, bool]] = []

    async def go(engine: AsyncEngine) -> None:
        def hook(name: str) -> Callable[[], Awaitable[None]]:
            async def fn() -> None:
                seen.append((name, await _committed(engine, row["run_id"])))

            return fn

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            assert isinstance(uow, UnitOfWork) and uow.scope == SCOPE
            await uow.session.execute(insert(tables.runs).values(**row))
            uow.before_commit(hook("before-1"))
            uow.after_commit(hook("after-1"))

            async def before_2() -> None:
                await hook("before-2")()
                uow.before_commit(hook("before-3"))
                uow.after_commit(hook("after-3"))

            uow.before_commit(before_2)
            uow.after_commit(hook("after-2"))
            assert seen == []

    state_db.run(go)
    assert seen == [
        ("before-1", False), ("before-2", False), ("before-3", False),
        ("after-1", True), ("after-2", True), ("after-3", True),
    ]


@pytest.mark.parametrize("failing", ["body", "before_commit"])
def test_after_commit_never_runs_on_rollback(state_db: Any, failing: str) -> None:
    """An error in the body or in a `before_commit` hook rolls the transaction back: no `after_commit`
    hook runs, the later `before_commit` hooks do not run, and the caller gets its own error back."""
    row = state_db.run_row()
    seen: list[str] = []
    raised = Boom("the caller's error")

    async def go(engine: AsyncEngine) -> None:
        async def record(name: str) -> None:
            seen.append(name)

        async def fail() -> None:
            raise raised

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await uow.session.execute(insert(tables.runs).values(**row))
            uow.after_commit(lambda: record("after"))
            if failing == "body":
                raise raised
            uow.before_commit(fail)
            uow.before_commit(lambda: record("before-after-the-failing-one"))

    with pytest.raises(Boom) as caught:
        state_db.run(go)
    assert caught.value is raised
    assert seen == []
    assert _count(state_db, "runs", "run_id", row["run_id"]) == 0


def test_a_rolled_back_unit_of_work_leaves_nothing_behind(state_db: Any) -> None:
    """Every part-A row written in a unit of work that fails is gone: it was one transaction."""
    run = state_db.run_row()
    run_id = run["run_id"]
    rows = [
        (tables.runs, run),
        (tables.run_requests, state_db.request_row(run_id=run_id)),
        (tables.run_segments, state_db.segment_row(run_id=run_id)),
        (tables.messages, state_db.message_row(run_id=run_id)),
        (tables.message_tool_calls, state_db.tool_call_row(run_id=run_id)),
    ]

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            for table, row in rows:
                await uow.session.execute(insert(table).values(**row))
            raise Boom

    with pytest.raises(Boom):
        state_db.run(go)
    for table in ("runs", "run_requests", "run_segments", "messages", "message_tool_calls"):
        assert _count(state_db, table, "run_id", run_id) == 0, table


@pytest.mark.parametrize("swallowed_in", ["body", "before_commit"])
def test_a_database_error_swallowed_outside_a_savepoint_commits_nothing(state_db: Any, swallowed_in: str) -> None:
    """The contract: `after_commit` hooks run once the commit is durable. A database error caught
    without `session.begin_nested()` leaves the Postgres transaction aborted, and COMMIT on it silently
    becomes ROLLBACK (psycopg does not raise). The unit of work must not call that a commit: it raises
    `RuntimeError`, runs no `after_commit` hook, and the row written before the error is gone."""
    row = state_db.run_row()
    seen: list[str] = []

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:

            async def swallow() -> None:
                seen.append("swallowed")
                try:
                    await uow.session.execute(insert(tables.runs).values(**row))  # the same key again
                except IntegrityError:
                    pass  # swallowed outside a savepoint: the transaction is now aborted

            async def after() -> None:
                seen.append("after")

            await uow.session.execute(insert(tables.runs).values(**row))
            uow.after_commit(after)
            if swallowed_in == "body":
                await swallow()
            else:
                uow.before_commit(swallow)

    with pytest.raises(RuntimeError, match="swallowed outside a savepoint") as caught:
        state_db.run(go)
    assert type(caught.value) is RuntimeError  # a bug in the caller's body: neither a 409 nor a 503
    assert seen == ["swallowed"]  # no "after"
    assert _count(state_db, "runs", "run_id", row["run_id"]) == 0


def test_a_database_error_swallowed_inside_a_savepoint_still_commits(state_db: Any) -> None:
    """The convention the previous test enforces (reference's, backend/app/repositories/model_group_repo.py
    L217-223): a database error caught around `session.begin_nested()` leaves the outer transaction
    usable, so the unit of work commits what the body wrote and runs its `after_commit` hooks."""
    row = state_db.run_row()
    seen: list[str] = []

    async def go(engine: AsyncEngine) -> None:
        async def after() -> None:
            seen.append("after")

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            uow.after_commit(after)
            await uow.session.execute(insert(tables.runs).values(**row))
            try:
                async with uow.session.begin_nested():
                    await uow.session.execute(insert(tables.runs).values(**row))  # the same key again
            except IntegrityError:
                pass  # only the savepoint is rolled back

    state_db.run(go)
    assert seen == ["after"]
    assert _count(state_db, "runs", "run_id", row["run_id"]) == 1


def test_an_after_commit_error_never_undoes_the_commit(state_db: Any, caplog: pytest.LogCaptureFixture) -> None:
    """The contract: an `after_commit` error never undoes the commit. It is logged, the later hooks
    still run, and the unit of work does not raise, so no caller retries work that landed (I7)."""
    row = state_db.run_row()
    seen: list[str] = []

    async def go(engine: AsyncEngine) -> None:
        async def broken() -> None:
            raise Boom("the delta publisher is down")

        async def later() -> None:
            seen.append("later")

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await uow.session.execute(insert(tables.runs).values(**row))
            uow.after_commit(broken)
            uow.after_commit(later)

    with caplog.at_level(logging.ERROR, logger="agentogami.kernel.state"):
        state_db.run(go)
    assert seen == ["later"]
    assert _count(state_db, "runs", "run_id", row["run_id"]) == 1
    assert "the delta publisher is down" in caplog.text


def test_unit_of_work_maps_a_reused_request_key_to_conflict(state_db: Any) -> None:
    """state-events.md L39 and L48: the `run_requests` key seen again is `request_key_reused`."""
    first = state_db.request_row()
    state_db.insert(tables.run_requests, first)

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await uow.session.execute(insert(tables.run_requests).values(**{**first, "run_id": "run-other"}))

    with pytest.raises(Conflict) as caught:
        state_db.run(go)
    assert caught.value.kind is ConflictKind.REQUEST_KEY_REUSED
    assert (caught.value.active_run_id, caught.value.status) == (None, None)
    assert isinstance(caught.value.__cause__, IntegrityError)


def test_unit_of_work_maps_the_session_index_to_session_busy(state_db: Any) -> None:
    """I10 and a second nonterminal run on a session is `session_busy`, naming the run that
    holds it and its status, read after the violation; nothing commits and no `after_commit` runs."""
    holder = state_db.run_row(status="waiting_approval")
    state_db.insert(tables.runs, holder)
    challenger = state_db.run_row(session_id=holder["session_id"], status="admitted")
    seen: list[str] = []

    async def go(engine: AsyncEngine) -> None:
        async def record() -> None:
            seen.append("after")

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            uow.after_commit(record)
            await uow.session.execute(insert(tables.runs).values(**challenger))

    with pytest.raises(Conflict) as caught:
        state_db.run(go)
    assert caught.value.kind is ConflictKind.SESSION_BUSY
    assert caught.value.active_run_id == holder["run_id"]
    assert caught.value.status is RunStatus.WAITING_APPROVAL
    assert isinstance(caught.value.__cause__, IntegrityError)
    assert seen == []
    assert _count(state_db, "runs", "run_id", challenger["run_id"]) == 0


@pytest.mark.parametrize(("client_id", "tenant_id"), [("c1", "t2"), ("c2", "t1")], ids=["other tenant", "other client"])
def test_session_busy_never_names_a_run_outside_the_units_scope(state_db: Any, client_id: str, tenant_id: str) -> None:
    """The holder is read only for a row in the unit's own scope. A writer bug that inserts another
    tenant's (or client's) row, colliding with that tenant's nonterminal run, gets the raw
    `IntegrityError`: a `Conflict` would leak that tenant's `run_id` and status (contracts `NotFound`:
    the answer never confirms that another tenant's row exists)."""
    holder = state_db.run_row(client_id=client_id, tenant_id=tenant_id, status="waiting_approval")
    state_db.insert(tables.runs, holder)
    stray = state_db.run_row(client_id=client_id, tenant_id=tenant_id, session_id=holder["session_id"], status="admitted")

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:  # scoped to c1/t1
            await uow.session.execute(insert(tables.runs).values(**stray))

    with pytest.raises(IntegrityError) as caught:
        state_db.run(go)
    assert type(caught.value) is IntegrityError  # not a Conflict
    assert holder["run_id"] not in str(caught.value)
    assert _count(state_db, "runs", "run_id", stray["run_id"]) == 0


def test_a_system_scope_names_the_holder_in_any_tenant_of_its_client(state_db: Any) -> None:
    """The control for the test above: the scanner's and the relay's system scope reads every tenant of
    its own client, so there the same collision is `session_busy` naming the holder."""
    holder = state_db.run_row(tenant_id="t2", status="running")
    state_db.insert(tables.runs, holder)
    stray = state_db.run_row(tenant_id="t2", session_id=holder["session_id"], status="admitted")

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(Scope.system("c1")) as uow:
            await uow.session.execute(insert(tables.runs).values(**stray))

    with pytest.raises(Conflict) as caught:
        state_db.run(go)
    assert caught.value.kind is ConflictKind.SESSION_BUSY
    assert (caught.value.active_run_id, caught.value.status) == (holder["run_id"], RunStatus.RUNNING)


async def _terminate(engine: AsyncEngine, pid: int) -> None:
    """End backend `pid` from another connection and wait until it is gone (Postgres 14+)."""
    async with engine.connect() as admin:
        ended = await admin.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
        assert ended.scalar_one() is True


def test_a_connection_dropped_during_commit_is_commit_unknown_and_never_retried(state_db: Any) -> None:
    """state-events.md L64 and the connection drops at COMMIT, so the transaction may have
    landed. The unit of work raises `StateUnavailable(commit_unknown=True)`, sends COMMIT once and
    never again, and runs no `after_commit` hook."""
    row = state_db.run_row()
    commits: list[int] = []
    seen: list[str] = []

    async def go(engine: AsyncEngine) -> None:
        event.listen(engine.sync_engine, "commit", lambda conn: commits.append(1))

        async def record() -> None:
            seen.append("after")

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await uow.session.execute(insert(tables.runs).values(**row))
            pid = (await uow.session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            uow.before_commit(lambda: _terminate(engine, pid))  # the last step before COMMIT
            uow.after_commit(record)

    with pytest.raises(StateUnavailable) as caught:
        state_db.run(go)
    assert caught.value.commit_unknown is True
    assert isinstance(caught.value.__cause__, DBAPIError)
    assert commits == [1]
    assert seen == []


class _ServerError(Exception):
    """Stands in for the driver error psycopg raises when the server answers with an error: it carries a
    SQLSTATE (or none, for a connection that gave no answer) and the violated constraint's name."""

    def __init__(self, sqlstate: str | None, constraint: str | None = None) -> None:
        super().__init__(f"stubbed server error {sqlstate}")
        self.sqlstate = sqlstate
        self.diag = SimpleNamespace(constraint_name=constraint)


_COMMIT_ERRORS = [
    pytest.param(
        IntegrityError("COMMIT", None, _ServerError("23505", tables.REQUEST_KEY_CONSTRAINT)),
        Conflict,
        ConflictKind.REQUEST_KEY_REUSED,
        id="a deferred constraint is its Conflict",
    ),
    pytest.param(
        OperationalError("COMMIT", None, _ServerError("40001")),
        StateUnavailable,
        False,
        id="another server answer: nothing landed",
    ),
    pytest.param(
        OperationalError("COMMIT", None, _ServerError("57P01")),
        StateUnavailable,
        True,
        id="the server ending the backend: outcome unknown",
    ),
    pytest.param(
        OperationalError("COMMIT", None, _ServerError(None)),
        StateUnavailable,
        True,
        id="no server answer: outcome unknown",
    ),
]


@pytest.mark.parametrize(("stub", "expected_type", "expected"), _COMMIT_ERRORS)
def test_an_error_the_server_answers_commit_with_is_translated_as_in_the_body(
    state_db: Any, monkeypatch: pytest.MonkeyPatch, stub: DBAPIError, expected_type: type, expected: Any
) -> None:
    """An error carrying a SQLSTATE means the server answered COMMIT, so nothing landed and it means what
    it means in the body: a violated key is its `Conflict` (409), not a 503. A store that is ending the
    backend (57P01) or gave no answer may have committed, so `commit_unknown` stays True. No hook runs."""
    row = state_db.run_row()
    seen: list[str] = []

    async def failing_commit(self: AsyncSession) -> None:
        raise stub

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)

    async def go(engine: AsyncEngine) -> None:
        async def after() -> None:
            seen.append("after")

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await uow.session.execute(insert(tables.runs).values(**row))
            uow.after_commit(after)

    with pytest.raises((Conflict, StateUnavailable)) as caught:
        state_db.run(go)
    raised = caught.value
    assert type(raised) is expected_type
    assert (raised.kind if expected_type is Conflict else raised.commit_unknown) == expected
    assert raised.__cause__ is stub
    assert seen == []
    assert _count(state_db, "runs", "run_id", row["run_id"]) == 0


def test_a_cancellation_during_commit_propagates_and_is_logged(
    state_db: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A cancellation propagates, never turned into a `StateUnavailable`. The commit may have
    landed, so the log says its outcome is unknown, and no `after_commit` hook runs."""
    row = state_db.run_row()
    seen: list[str] = []

    async def cancelled_commit(self: AsyncSession) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(AsyncSession, "commit", cancelled_commit)

    async def go(engine: AsyncEngine) -> None:
        async def after() -> None:
            seen.append("after")

        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await uow.session.execute(insert(tables.runs).values(**row))
            uow.after_commit(after)

    with caplog.at_level(logging.WARNING, logger="agentogami.kernel.state"), pytest.raises(asyncio.CancelledError):
        state_db.run(go)
    assert seen == []
    assert "cancelled during COMMIT: the outcome is unknown" in caplog.text


def test_a_connection_dropped_before_commit_is_state_unavailable(state_db: Any) -> None:
    """A connection lost before COMMIT cannot have committed: `StateUnavailable(commit_unknown=False)`
    (I12), with no fallback and nothing written."""
    row = state_db.run_row()

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            pid = (await uow.session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            await _terminate(engine, pid)
            await uow.session.execute(insert(tables.runs).values(**row))

    with pytest.raises(StateUnavailable) as caught:
        state_db.run(go)
    assert caught.value.commit_unknown is False
    assert isinstance(caught.value.__cause__, DBAPIError)
    assert _count(state_db, "runs", "run_id", row["run_id"]) == 0


def test_an_unreachable_database_is_state_unavailable() -> None:
    """Nothing listens on the port: `StateUnavailable(commit_unknown=False)`, never a fallback store
    (design section 4.1 rule 3; I12)."""
    engine = make_engine(UNREACHABLE, pooled=False)

    async def go() -> None:
        try:
            async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
                await uow.session.execute(text("SELECT 1"))
        finally:
            await engine.dispose()

    with pytest.raises(StateUnavailable) as caught:
        event_loop.run_async(go())
    assert caught.value.commit_unknown is False
    assert "not-the-password" not in str(caught.value)


def test_a_unit_of_work_is_one_read_committed_session(state_db: Any) -> None:
    """rule 4: one session per unit of work, never shared; state-events.md section 4: READ
    COMMITTED, even on a server whose default is SERIALIZABLE."""
    url = state_db.schema.url
    serializable = url.update_query_dict(
        {"options": f"{url.query['options']} -cdefault_transaction_isolation=serializable"}
    )
    show = text("SHOW transaction_isolation")

    async def go() -> None:
        plain = create_async_engine(serializable, poolclass=NullPool)
        engine = make_engine(serializable, pooled=False)
        try:
            async with plain.connect() as conn:
                assert (await conn.execute(show)).scalar_one() == "serializable"  # the server default took
            units = SqlUnitOfWorkFactory(engine)
            async with units(SCOPE) as first, units(SCOPE) as second:
                assert first.session is not second.session
                assert (await first.session.execute(show)).scalar_one() == "read committed"
                assert (await second.session.execute(show)).scalar_one() == "read committed"
        finally:
            await plain.dispose()
            await engine.dispose()

    event_loop.run_async(go())


def test_a_unit_of_work_takes_a_scope_and_is_used_once() -> None:
    """`unit_of_work(scope)` refuses anything but a `Scope`; a unit of work is entered once, and its
    session and hooks exist only while it is open."""
    engine = make_engine(UNREACHABLE, pooled=False)
    units = SqlUnitOfWorkFactory(engine)
    assert isinstance(units, UnitOfWorkFactory)
    for not_a_scope in (None, "c1", {"client_id": "c1", "tenant_id": "t1"}, ("c1", "t1")):
        with pytest.raises(TypeError, match="Scope"):
            units(not_a_scope)  # type: ignore[arg-type]

    async def noop() -> None:
        return None

    uow = units(SCOPE)
    with pytest.raises(RuntimeError):
        uow.session  # noqa: B018 - not open yet
    with pytest.raises(RuntimeError):
        uow.before_commit(noop)

    async def go() -> None:
        async with uow:
            pass  # nothing to commit: no connection is opened
        with pytest.raises(RuntimeError):
            async with uow:
                pass
        with pytest.raises(RuntimeError):
            uow.after_commit(noop)
        await engine.dispose()

    event_loop.run_async(go())


def test_make_engine_is_postgres_only_with_the_d089_options() -> None:
    """rule 4: the process engine pings before use and the job engine has no pool; sessions keep
    their objects after commit. Design section 4.1 rule 3: any other database is refused, without
    echoing the password."""
    pooled = make_engine(UNREACHABLE)
    assert pooled.pool._pre_ping is True  # noqa: SLF001 - the pool keeps the flag privately
    assert not isinstance(pooled.pool, NullPool)
    assert isinstance(make_engine(UNREACHABLE, pooled=False).pool, NullPool)
    assert SqlUnitOfWorkFactory(pooled).sessionmaker.kw["expire_on_commit"] is False
    for url in (
        "sqlite+aiosqlite:///state.db",
        "sqlite:///:memory:",
        "postgresql+asyncpg://agentogami:not-the-password@127.0.0.1/agentogami",
        "postgresql://agentogami:not-the-password@127.0.0.1/agentogami",
        "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:notaport/agentogami",
    ):
        with pytest.raises(ValueError) as caught:
            make_engine(url)
        assert "not-the-password" not in str(caught.value), url


def test_the_test_fixture_runs_async_code_on_the_state_event_loop() -> None:
    """rule 5: one helper gives async psycopg its selector loop on Windows, for the tests and the
    migration CLI alike; the 00.7 fixture re-exports it."""
    assert testing_db.run_async is event_loop.run_async
