"""The Postgres test fixture (spec 00 §4 `agentogami/testing/db.py`, §6 T00.2; work item 00.7;
).

The fixture must never touch a database that is not a test database. It reads only
``AGENTOGAMI_TEST_DATABASE_URL``,
refuses any database whose name does not end in ``_test``, and gives each test session its own
schema, dropped afterwards. The first tests need no database; the ones marked ``postgres`` run
against the database the variable names and skip, loudly, without it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from typing import Any, TypeVar

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from agentogami.testing import db

pytest_plugins = ("pytester",)

T = TypeVar("T")

# A production-looking database on a port where nothing listens: if anything ever connected to
# it, the connection would fail loudly instead of a test passing by accident.
PROD_URL = "postgresql+psycopg://app:s3cret@127.0.0.1:1/production"
TEST_URL = "postgresql+psycopg://app:s3cret@127.0.0.1:1/agentogami_test"
PLUGIN = ("-p", "agentogami.testing.pytest_plugin")


def test_pg_fixture_refuses_non_test_db_and_ignores_DATABASE_URL(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T00.2: the DB fixture is safe."""
    pytester.makepyfile("def test_needs_postgres(pg_schema):\n    raise AssertionError('must not run')\n")
    monkeypatch.delenv("AGENTOGAMI_REQUIRE_POSTGRES", raising=False)

    # 1. DATABASE_URL are never read: with only them set there is
    #    no test database, and a test that asks for one skips loudly, without connecting anywhere.
    monkeypatch.delenv(db.ENV_VAR, raising=False)
    monkeypatch.setenv("DATABASE_URL", PROD_URL)
    monkeypatch.setenv("TEST_DATABASE_URL", "auto")
    assert db.read_test_database_url() is None
    skipped = pytester.runpytest_inprocess(*PLUGIN)
    skipped.assert_outcomes(skipped=1)
    skipped.stdout.fnmatch_lines(["*1 Postgres test(s) SKIPPED*AGENTOGAMI_TEST_DATABASE_URL is not set*"])

    # 2. A database whose name does not end in `_test` is refused, naming the rule. The check runs
    #    on the name the driver would really get, so `?dbname=` cannot swap the database.
    for url in (
        PROD_URL,
        "postgresql+psycopg://app:s3cret@127.0.0.1:1/agentogami_testing",
        "postgresql+psycopg://app:s3cret@127.0.0.1:1/agentogami_test_copy",
        "postgresql+psycopg://app:s3cret@127.0.0.1:1/AGENTOGAMI_TEST",
        "postgresql+psycopg://app:s3cret@127.0.0.1:1/",
        TEST_URL + "?dbname=production",
    ):
        with pytest.raises(db.DatabaseRefused, match=r"ends in '_test'") as refused:
            db.read_test_database_url({db.ENV_VAR: url})
        assert "s3cret" not in str(refused.value)
    # It is refused before any connection: port 1 would raise OperationalError instead.
    with pytest.raises(db.DatabaseRefused, match=r"ends in '_test'"):
        with db.isolated_schema(PROD_URL):
            raise AssertionError("must not get a schema")
    # Through the pytest fixture, a refused URL is an error, never a skip or a fallback.
    monkeypatch.setenv(db.ENV_VAR, PROD_URL)
    refused_run = pytester.runpytest_inprocess(*PLUGIN)
    refused_run.assert_outcomes(errors=1)
    refused_run.stdout.fnmatch_lines(["*DatabaseRefused*ends in '_test'*"])

    # 3. A malformed URL, or one for another driver, is a clear error that does not echo the
    #    password.
    for url in ("not a url", "postgresql+psycopg://app:s3cret@127.0.0.1:notaport/agentogami_test"):
        with pytest.raises(db.DatabaseRefused, match="not a valid database URL") as malformed:
            db.read_test_database_url({db.ENV_VAR: url})
        assert "s3cret" not in str(malformed.value)
    with pytest.raises(db.DatabaseRefused, match=r"postgresql\+psycopg://"):
        db.read_test_database_url({db.ENV_VAR: "postgresql://app:s3cret@127.0.0.1:1/agentogami_test"})

    # The one variable, well formed and naming a `_test` database, is accepted.
    accepted = db.read_test_database_url({db.ENV_VAR: TEST_URL, "DATABASE_URL": PROD_URL})
    assert accepted is not None and accepted.database == "agentogami_test"


def test_a_refused_url_never_leaks_its_password_into_a_traceback_with_locals(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pytest -l`` prints each frame's locals; the frames that hold the raw URL are hidden from
    the traceback, so a refused URL's password stays out of the report."""
    pytester.makepyfile("def test_needs_postgres(pg_schema):\n    raise AssertionError('must not run')\n")
    monkeypatch.setenv(db.ENV_VAR, PROD_URL)
    result = pytester.runpytest_inprocess(*PLUGIN, "-l")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*DatabaseRefused*ends in '_test'*"])
    assert "s3cret" not in result.stdout.str()


def test_a_test_that_uses_pg_schema_is_a_postgres_test_even_unmarked(pytester: pytest.Pytester) -> None:
    """A test that takes ``pg_schema`` but forgot ``@pytest.mark.postgres`` would be skipped in the main
    matrix and filtered out of CI's ``-m postgres`` job, so it would pass CI without ever running. The
    plugin marks it at collection, also when the fixture comes in through another fixture."""
    pytester.makepyfile(
        """
        import pytest

        @pytest.fixture
        def wrapped(pg_schema):
            return pg_schema

        def test_asks_for_the_schema(pg_schema): ...
        def test_asks_through_a_fixture(wrapped): ...
        def test_needs_no_database(): ...
        """
    )
    items, _ = pytester.inline_genitems(*PLUGIN)
    marked = {item.name: item.get_closest_marker("postgres") is not None for item in items}
    assert marked == {
        "test_asks_for_the_schema": True,
        "test_asks_through_a_fixture": True,
        "test_needs_no_database": False,
    }


def test_require_postgres_turns_the_skip_into_a_failure(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI's Postgres job sets ``AGENTOGAMI_REQUIRE_POSTGRES=1`` (spec 00 §4 "Markers"), so a job
    whose database variable went missing fails instead of passing on skipped tests."""
    pytester.makepyfile("def test_needs_postgres(pg_schema):\n    pass\n")
    monkeypatch.delenv(db.ENV_VAR, raising=False)
    monkeypatch.setenv("AGENTOGAMI_REQUIRE_POSTGRES", "1")
    result = pytester.runpytest_inprocess(*PLUGIN)
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*AGENTOGAMI_REQUIRE_POSTGRES=1 but AGENTOGAMI_TEST_DATABASE_URL is not set*"])


def test_run_async_gives_async_psycopg_a_loop_it_accepts() -> None:
    """rule 5: async psycopg refuses Windows' default ProactorEventLoop, so ``run_async``
    runs each coroutine on a fresh selector loop (on Linux, asyncio's default already is one)."""

    async def running_loop() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    loop = db.run_async(running_loop())
    assert isinstance(loop, asyncio.SelectorEventLoop), f"async psycopg cannot run on {type(loop).__name__}"
    assert loop.is_closed()


def _run_via_the_python_3_10_branch(coro: Coroutine[Any, Any, T]) -> T:
    """What `run_async` does on Windows under Python 3.10, which has no ``asyncio.Runner``; called
    directly so every Python version exercises it."""
    return db._run_on_new_loop(asyncio.SelectorEventLoop(), coro)


@pytest.mark.parametrize(
    "run", [db.run_async, _run_via_the_python_3_10_branch], ids=["run_async", "python-3.10-branch"]
)
def test_run_async_cancels_pending_tasks_and_lets_their_cleanup_finish(
    run: Callable[[Coroutine[Any, Any, str]], str],
) -> None:
    """Like ``asyncio.run``: a background task still pending when the main coroutine returns is
    cancelled and awaited, so its ``finally`` finishes (a connection held there is closed, not
    leaked with "Task was destroyed but it is pending!")."""
    cleaned: list[str] = []

    async def background() -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0)  # an awaited close, as a connection's is: it needs a live loop
            cleaned.append("closed")

    async def main() -> str:
        asyncio.get_running_loop().create_task(background())
        await asyncio.sleep(0)  # let it start
        return "done"

    assert run(main()) == "done"
    assert cleaned == ["closed"]


async def _write_probe(schema: db.PgSchema, who: str) -> None:
    engine = schema.engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE isolation_probe (who text)"))
            await conn.execute(text("INSERT INTO isolation_probe VALUES (:who)"), {"who": who})
    finally:
        await engine.dispose()


async def _read_probe(schema: db.PgSchema, *, drop: bool = False) -> tuple[str, list[str]]:
    engine = schema.engine()
    try:
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT current_schema(), array_agg(who) FROM isolation_probe"))).one()
            if drop:
                await conn.execute(text("DROP TABLE isolation_probe"))
            return row[0], list(row[1])
    finally:
        await engine.dispose()


@pytest.mark.postgres
def test_connections_use_the_session_schema_and_parallel_runs_are_isolated(pg_schema: db.PgSchema) -> None:
    """Every connection the fixture hands out works in this session's schema (``search_path``),
    and a parallel run on the same database, in its own schema, never sees its tables."""
    url = db.read_test_database_url()
    assert url is not None
    with db.isolated_schema(url) as other:  # a parallel run on the same database
        assert other.name != pg_schema.name

        async def both_runs() -> tuple[tuple[str, list[str]], tuple[str, list[str]]]:
            await _write_probe(pg_schema, "this run")
            await _write_probe(other, "the other run")  # the same table name: no collision
            return await _read_probe(pg_schema, drop=True), await _read_probe(other)

        mine, theirs = db.run_async(both_runs())
    assert mine == (pg_schema.name, ["this run"])
    assert theirs == (other.name, ["the other run"])


@pytest.mark.postgres
def test_the_test_engine_pins_read_committed_whatever_the_servers_default_is(pg_schema: db.PgSchema) -> None:
    """Production's `make_engine` pins READ COMMITTED on every connection (state-events.md section 4
    "Rules": correctness rests on row locks at that level), so the test engine pins it too: a server whose
    default differs must not make the tests run at another isolation. Here the connection's own default
    is SERIALIZABLE (a server setting added to the URL's `options`, as `PgSchema` documents)."""
    options = f"{pg_schema.url.query['options']} -cdefault_transaction_isolation=serializable"
    strict = db.PgSchema(name=pg_schema.name, url=pg_schema.url.update_query_dict({"options": options}))

    async def isolation(schema: db.PgSchema) -> str:
        engine = schema.engine()
        try:
            async with engine.connect() as conn:
                return (await conn.execute(text("SHOW transaction_isolation"))).scalar_one()
        finally:
            await engine.dispose()

    assert db.run_async(isolation(strict)) == "read committed"


# One inner test session: both tests record the schema they got, one writes a table to it, and one
# fails, so the session ends after a failure with something in its schema.
SESSION = """
from pathlib import Path

from sqlalchemy import text

from agentogami.testing.db import run_async


def _record(pg_schema):
    with open(Path(__file__).with_name("seen.txt"), "a", encoding="utf-8") as seen:
        print(pg_schema.name, file=seen)


async def _create_table(pg_schema):
    engine = pg_schema.engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE IF NOT EXISTS kept (id int)"))
    finally:
        await engine.dispose()


def test_writes_to_the_schema(pg_schema):
    _record(pg_schema)
    run_async(_create_table(pg_schema))


def test_fails_after_using_the_schema(pg_schema):
    _record(pg_schema)
    raise AssertionError("deliberate: the session's schema must still be dropped")
"""


async def _existing(schema: db.PgSchema, names: Iterable[str]) -> list[str]:
    engine = schema.engine()
    try:
        async with engine.connect() as conn:
            found = await conn.execute(
                text("SELECT nspname FROM pg_namespace WHERE nspname = ANY(:names)"), {"names": list(names)}
            )
            return sorted(found.scalars())
    finally:
        await engine.dispose()


@pytest.mark.postgres
def test_each_session_gets_its_own_schema_dropped_at_the_end_even_after_a_failure(
    pytester: pytest.Pytester, pg_schema: db.PgSchema
) -> None:
    """Two test sessions on one database get two schemas; each is dropped when its session ends,
    though one of its tests failed. A schema used directly is dropped when its body raises."""
    pytester.makepyfile(SESSION)
    seen = pytester.path / "seen.txt"
    sessions = []
    for _ in range(2):
        seen.unlink(missing_ok=True)
        pytester.runpytest_inprocess(*PLUGIN).assert_outcomes(passed=1, failed=1)
        names = set(seen.read_text(encoding="utf-8").split())
        assert len(names) == 1, f"the tests of one session must share one schema, got {names}"
        sessions.append(names.pop())
    assert sessions[0] != sessions[1]

    url = db.read_test_database_url()
    assert url is not None
    with pytest.raises(RuntimeError, match="the body fails"):
        with db.isolated_schema(url) as doomed:
            raise RuntimeError("the body fails")

    assert db.run_async(_existing(pg_schema, [*sessions, doomed.name])) == []
    assert db.run_async(_existing(pg_schema, [pg_schema.name])) == [pg_schema.name]  # the query can see one


@pytest.mark.postgres
@pytest.mark.parametrize(
    "connect_args",
    [{}, {"application_name": "not_the_schema"}],
    ids=["as-made", "renamed-connection"],
)
@pytest.mark.parametrize(
    "leak",
    ["SELECT * FROM held", "CREATE TABLE unfinished (id int)"],
    ids=["open-read", "uncommitted-create"],
)
def test_a_leftover_connection_does_not_block_the_drop(
    pg_schema: db.PgSchema, connect_args: dict[str, str], leak: str
) -> None:
    """A test that leaks an open transaction cannot hang the end of the session: the fixture ends
    the connections that hold a lock in the schema before it drops the schema (reference does so before
    it drops its test database). It finds them by their locks, not by a name a test could override
    (`connect_args`), and an uncommitted CREATE TABLE holds the schema's own lock, not one on a
    table another session can see. Were any of that to fail, the drop would stop waiting after
    ``DROP_LOCK_TIMEOUT`` (the next test), so this one cannot hang either."""
    url = db.read_test_database_url()
    assert url is not None
    with db.isolated_schema(url) as schema:
        leaky = create_engine(schema.url, poolclass=NullPool, connect_args=connect_args)
        with leaky.begin() as conn:
            conn.execute(text("CREATE TABLE held (id int)"))
        leaked = leaky.connect()
        leaked.execute(text(leak))  # holds a lock in the schema; never closed
    try:
        assert db.run_async(_existing(pg_schema, [schema.name])) == []
        with pytest.raises(DBAPIError):
            leaked.execute(text("SELECT 1"))  # the fixture ended it
    finally:
        leaked.close()
        leaky.dispose()


@pytest.mark.postgres
def test_a_drop_that_stays_blocked_fails_loudly_naming_the_schema(
    monkeypatch: pytest.MonkeyPatch, pg_schema: db.PgSchema
) -> None:
    """The backstop behind ending the lock holders: were a lock still in the way (here the step that
    ends them is switched off), the drop gives up after ``DROP_LOCK_TIMEOUT`` and names the schema it
    could not drop, instead of waiting for ever."""
    monkeypatch.setattr(db, "_END_LOCK_HOLDERS", text("SELECT 1"))
    monkeypatch.setattr(db, "DROP_LOCK_TIMEOUT", "500ms")
    url = db.read_test_database_url()
    assert url is not None
    name = holder = leaked = None
    try:
        with pytest.raises(RuntimeError, match=r"pytest_[0-9a-f]{16}") as stuck:
            with db.isolated_schema(url) as schema:
                name = schema.name
                holder = create_engine(schema.url, poolclass=NullPool, connect_args={"application_name": "other"})
                with holder.begin() as conn:
                    conn.execute(text("CREATE TABLE held (id int)"))
                leaked = holder.connect()
                leaked.execute(text("SELECT * FROM held"))  # a lock nothing ends
        assert name in str(stuck.value)
        assert "lock" in str(stuck.value)
        assert db.run_async(_existing(pg_schema, [name])) == [name]  # as the message says: left behind
    finally:
        if leaked is not None:
            leaked.close()  # frees the lock, so the schema the failed drop left behind can go
        if holder is not None:
            holder.dispose()
        if name is not None:
            with create_engine(url, poolclass=NullPool).begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
