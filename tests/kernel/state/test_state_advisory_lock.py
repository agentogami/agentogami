"""02.23: the session-level advisory lock that the outbox relay takes (work item 02.23; state-events.md
section 4, `Scope.system` "for the scanner and relay only"; section 5 row 02.23, "a relay (advisory lock; ...
exports outside any control transaction ...)"; rule 4).

`advisory_lock(units, name)` holds one Postgres advisory lock on a connection of its own, in autocommit, for the
length of its `async with`: it yields True when it took the lock and False when another session holds it, and it
releases the lock on every way out (the body returns, raises, or is cancelled). It opens no transaction, so a
caller can wait on the network inside it without leaving "idle in transaction" behind. The key is a stable signed
64-bit integer from `sha256(name)`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from agentogami.contracts import StateUnavailable
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine
from agentogami.kernel.state.advisory import LockBusy, advisory_key, advisory_lock, bounded_xact_lock
from agentogami.kernel.state.engine import ISOLATION_LEVEL

# Nothing listens on port 1; `connect_timeout` keeps the Windows selector loop from waiting out psycopg's 130 s.
UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"


class Boom(Exception):
    """The caller's own error, which `advisory_lock` must let through after it has released the lock."""


def test_advisory_key_is_the_stable_signed_64_bit_prefix_of_the_names_sha256() -> None:
    """The first 8 bytes of sha256(name), big-endian, signed. Expected values are
    literals: sha256 of the empty string is the well-known e3b0c44298fc1c14..., read as a signed integer."""
    assert advisory_key("") == -2039914840885289964
    assert advisory_key("agentogami.outbox_relay:c1") == -4418845887189786424
    assert advisory_key("agentogami.outbox_relay:c1") == advisory_key("agentogami.outbox_relay:c1")
    assert advisory_key("agentogami.outbox_relay:c1") != advisory_key("agentogami.outbox_relay:c2")
    for name in ("", "a", "agentogami.outbox_relay:acme", "naïve ☃"):
        assert -(2**63) <= advisory_key(name) < 2**63


async def _holders(conn: AsyncConnection, key: int) -> int:
    """How many sessions hold the advisory lock `key` right now (a bigint key is `classid:objid`, objsubid 1)."""
    high, low = (key >> 32) & 0xFFFFFFFF, key & 0xFFFFFFFF
    found = await conn.execute(
        text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted AND objsubid = 1 "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND classid = :high AND objid = :low"
        ),
        {"high": high, "low": low},
    )
    return int(found.scalar_one())


def _run(state_db: Any, scenario: Callable[[AsyncEngine], Awaitable[Any]]) -> Any:
    return state_db.run(lambda engine: asyncio.wait_for(scenario(engine), 30))


def _pooled_units(state_db: Any) -> tuple[AsyncEngine, SqlUnitOfWorkFactory]:
    """Units on a POOLED engine, as a host runs. The test engine has no pool, so a lock that was never released
    would still end with its closed connection and no test could tell: on a pool the connection is kept, and so
    would a lock that was not released be."""
    engine = make_engine(state_db.schema.url, pooled=True)
    return engine, SqlUnitOfWorkFactory(engine)


@pytest.mark.postgres
def test_advisory_key_agrees_with_postgres_own_sha256(state_db: Any) -> None:
    """The independent source: Postgres computes sha256 and the signed 64-bit read itself."""

    async def scenario(engine: AsyncEngine) -> None:
        async with engine.connect() as conn:
            for name in ("", "agentogami.outbox_relay:c1", "agentogami.outbox_relay:acme", "naïve ☃"):
                found = await conn.execute(
                    text("SELECT ('x' || encode(substring(sha256(convert_to(:n, 'UTF8')) from 1 for 8), 'hex'))::bit(64)::bigint"),
                    {"n": name},
                )
                assert found.scalar_one() == advisory_key(name), name

    _run(state_db, scenario)


@pytest.mark.postgres
def test_advisory_lock_is_exclusive_per_name_and_free_after_exit(state_db: Any) -> None:
    async def scenario(engine: AsyncEngine) -> None:
        pooled, units = _pooled_units(state_db)
        try:
            async with advisory_lock(units, "lock-a") as first:
                assert first is True
                async with advisory_lock(units, "lock-a") as second:
                    assert second is False  # taken: the second caller does not wait and does not hold it
                async with advisory_lock(units, "lock-b") as other:
                    assert other is True  # another name is another lock
            async with advisory_lock(units, "lock-a") as again:
                assert again is True  # the first caller's exit released it, and the failed try did not keep it
            async with engine.connect() as conn:
                assert await _holders(conn, advisory_key("lock-a")) == 0
                assert await _holders(conn, advisory_key("lock-b")) == 0
        finally:
            await pooled.dispose()

    _run(state_db, scenario)


@pytest.mark.postgres
def test_advisory_lock_is_released_when_the_body_raises_or_is_cancelled(state_db: Any) -> None:
    async def scenario(engine: AsyncEngine) -> None:
        pooled, units = _pooled_units(state_db)
        key = advisory_key("lock-released")
        try:
            with pytest.raises(Boom):
                async with advisory_lock(units, "lock-released") as held:
                    assert held is True
                    raise Boom
            async with engine.connect() as conn:
                assert await _holders(conn, key) == 0

            inside = asyncio.Event()

            async def body() -> None:
                async with advisory_lock(units, "lock-released"):
                    inside.set()
                    await asyncio.Event().wait()  # never returns: only the cancel ends it

            task = asyncio.ensure_future(body())
            await asyncio.wait_for(inside.wait(), 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with engine.connect() as conn:
                assert await _holders(conn, key) == 0
            async with advisory_lock(units, "lock-released") as again:
                assert again is True
        finally:
            await pooled.dispose()

    _run(state_db, scenario)


@pytest.mark.postgres
def test_advisory_lock_keeps_no_transaction_open_while_it_is_held(state_db: Any) -> None:
    """The point of a session-level lock: the holder's
    connection is `idle` with no transaction start, so a long wait inside the lock never shows as
    "idle in transaction"."""

    async def scenario(_: AsyncEngine) -> None:
        engine = create_async_engine(
            state_db.schema.url, poolclass=NullPool, isolation_level=ISOLATION_LEVEL,
            connect_args={"application_name": "advisory-lock-test"},
        )
        probe = state_db.schema.engine()
        try:
            async with advisory_lock(SqlUnitOfWorkFactory(engine), "lock-no-tx") as held:
                assert held is True
                async with probe.connect() as conn:
                    sessions = (
                        await conn.execute(
                            text("SELECT state, xact_start FROM pg_stat_activity WHERE application_name = 'advisory-lock-test'")
                        )
                    ).all()
                    assert await _holders(conn, advisory_key("lock-no-tx")) == 1
            assert [tuple(row) for row in sessions] == [("idle", None)]
        finally:
            await engine.dispose()
            await probe.dispose()

    _run(state_db, scenario)


def test_advisory_lock_on_an_unreachable_store_is_state_unavailable() -> None:
    """I12: a store that cannot be reached is `StateUnavailable(commit_unknown=False)`, as for a unit of work."""
    from agentogami.testing.db import run_async

    async def scenario() -> None:
        engine = make_engine(UNREACHABLE, pooled=False)
        try:
            with pytest.raises(StateUnavailable) as caught:
                async with advisory_lock(SqlUnitOfWorkFactory(engine), "lock-down"):
                    raise AssertionError("the lock cannot be taken")
            assert caught.value.commit_unknown is False
        finally:
            await engine.dispose()

    run_async(asyncio.wait_for(scenario(), 30))


# --- the transaction lock (`bounded_xact_lock`) ----------------------------------------------------------------------


async def _free(engine: AsyncEngine, key: int, *, shared: bool = False) -> bool:
    """Whether another transaction could take `key` now."""
    async with engine.begin() as conn:
        name = "pg_try_advisory_xact_lock_shared" if shared else "pg_try_advisory_xact_lock"
        return bool((await conn.execute(text(f"SELECT {name}(CAST(:key AS bigint))"), {"key": key})).scalar_one())


def _sent(engine: AsyncEngine) -> list[str]:
    seen: list[str] = []
    event.listen(engine.sync_engine, "before_cursor_execute", lambda conn, cur, statement, *_: seen.append(statement))
    return seen


@pytest.mark.postgres
@pytest.mark.parametrize("on_a_session", [True, False], ids=["session", "connection"])
def test_a_lock_the_transaction_holds_is_not_asked_for_again_and_is_held_to_its_end(state_db: Any, on_a_session: bool) -> None:
    """One unit of a self-test asked for the same two locks up to six times, four round trips each, while it held them. Asking again
    sends nothing now, the lock stays held until COMMIT, and the next transaction of the same session has to take it for itself."""
    key = advisory_key("held-once")

    async def scenario(engine: AsyncEngine) -> None:
        seen = _sent(engine)
        async with (AsyncSession(engine) if on_a_session else engine.connect()) as unit:
            for _ in range(2):   # the second transaction finds no note of the first
                await bounded_xact_lock(unit, key)
                assert any("pg_advisory_xact_lock" in statement for statement in seen)
                seen.clear()
                await bounded_xact_lock(unit, key)
                await bounded_xact_lock(unit, key, shared=True)
                assert seen == [], "held already, and exclusively: nothing to ask"
                assert not await _free(engine, key, shared=True)
                await unit.commit()
                assert await _free(engine, key)
                seen.clear()

    _run(state_db, scenario)


@pytest.mark.postgres
def test_a_shared_lock_does_not_pass_for_an_exclusive_one(state_db: Any) -> None:
    key = advisory_key("shared-first")

    async def scenario(engine: AsyncEngine) -> None:
        async with AsyncSession(engine) as unit, AsyncSession(engine) as reader:
            await bounded_xact_lock(unit, key, shared=True)
            assert await _free(engine, key, shared=True)
            await bounded_xact_lock(unit, key)
            assert not await _free(engine, key, shared=True), "the exclusive lock was really taken"
            await unit.rollback()
            await bounded_xact_lock(unit, key, shared=True)
            await bounded_xact_lock(reader, key, shared=True)
            with pytest.raises(LockBusy):   # another reader holds it: a note of the shared lock must not hide that
                await bounded_xact_lock(unit, key)

    _run(state_db, scenario)


@pytest.mark.postgres
def test_a_lock_taken_in_a_savepoint_that_is_rolled_back_is_taken_again(state_db: Any) -> None:
    """ROLLBACK TO SAVEPOINT releases a lock taken inside it while the transaction goes on."""
    key = advisory_key("in-a-savepoint")

    async def scenario(engine: AsyncEngine) -> None:
        async with AsyncSession(engine) as unit:
            await unit.execute(text("SELECT 1"))
            savepoint = await unit.begin_nested()
            await bounded_xact_lock(unit, key)
            await savepoint.rollback()
            assert await _free(engine, key)
            await bounded_xact_lock(unit, key)
            assert not await _free(engine, key)

    _run(state_db, scenario)
