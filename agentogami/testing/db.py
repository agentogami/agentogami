"""The Postgres test fixture (spec 00 §4 `agentogami/testing/db.py`, §6 T00.2; work item 00.7).

Every kernel test that needs Postgres runs on this fixture, so it must never touch a
database that is not a test database:

- It reads **only** ``AGENTOGAMI_TEST_DATABASE_URL``. It never reads or falls back to
  ``DATABASE_URL``, because reference's conftest does exactly that (spec 00 §9, "Test database").
- It refuses any database whose name does not end in ``_test``, and a malformed URL, with a
  clear error that names the rule and never echoes the password.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

# The isolation level the state core pins on its engine (READ COMMITTED), which `PgSchema.engine` pins too.
from agentogami.kernel.state.engine import ISOLATION_LEVEL, make_engine
from agentogami.kernel.state.namespace_schemas import namespace_translation

# Tests drive async code with `run_async`, never `asyncio.run`: on Windows it gives async psycopg the
# selector loop it needs (rule 5). It lives with the state core since work item 02.10, so the
# migration CLI and the hosts share it; this module keeps both names for the tests.
from agentogami.kernel.state.event_loop import _run_on_new_loop, run_async  # noqa: F401

ENV_VAR = "AGENTOGAMI_TEST_DATABASE_URL"
REQUIRED_SUFFIX = "_test"
DRIVER = "postgresql+psycopg"  # SQLAlchemy 2 with psycopg 3 (the 00.5 pins)
EXAMPLE_URL = f"{DRIVER}://agentogami:agentogami@127.0.0.1:5432/agentogami{REQUIRED_SUFFIX}"

# NET-NEW (docs/REFERENCE-PARAMETERS.md has no database timeouts): how long the schema's DROP waits for
# a lock before it gives up. Rationale: with nothing in its way the drop takes milliseconds; 10 s
# leaves a loaded runner time to finish ending the backends signalled just before it, and still
# fails far inside CI's job timeout, so a lock nothing ends is an error naming the schema, not a hang.
DROP_LOCK_TIMEOUT = "10s"
LOCK_NOT_AVAILABLE = "55P03"  # the SQLSTATE of "canceling statement due to lock timeout"

# Ends every other backend in this database that holds a lock in the schema `:name`: on one of its
# relations (tables, indexes, sequences), or on the schema itself, which an uncommitted CREATE TABLE
# holds while its new table is still invisible to us. It finds them by their locks, not by a name a
# test could override with `connect_args`; backends of other schemas (parallel runs) hold none.
_END_LOCK_HOLDERS = text(
    "SELECT pg_terminate_backend(a.pid) FROM pg_stat_activity a "
    "WHERE a.datname = current_database() AND a.pid <> pg_backend_pid() AND a.pid IN ("
    "SELECT l.pid FROM pg_locks l WHERE l.relation IN ("
    "SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :name) "
    "OR (l.classid = 'pg_namespace'::regclass "
    "AND l.objid = (SELECT oid FROM pg_namespace WHERE nspname = :name)))"
)


class DatabaseRefused(RuntimeError):
    """``AGENTOGAMI_TEST_DATABASE_URL`` is malformed or names a database the fixture must not touch."""


def read_test_database_url(environ: Mapping[str, str] | None = None) -> URL | None:
    """The test database's URL from ``AGENTOGAMI_TEST_DATABASE_URL`` alone, checked; ``None`` when unset.

    No other variable is read, so a set ``DATABASE_URL`` never reaches a test. A set but
    malformed or non-test URL raises `DatabaseRefused`: it is never skipped or replaced.
    """
    __tracebackhide__ = True  # `pytest -l` would print `raw` (the password) among the frame's locals
    raw = (os.environ if environ is None else environ).get(ENV_VAR, "").strip()
    return _checked(raw) if raw else None


def _checked(raw: str | URL) -> URL:
    """``raw`` as a URL, if it is a psycopg URL whose database name ends in ``_test``."""
    __tracebackhide__ = True  # as in `read_test_database_url`: keep `raw` out of `pytest -l`
    try:
        url = make_url(raw)
    except (ArgumentError, ValueError):  # ValueError: a non-numeric port
        # `from None`: the parser's own message quotes the raw URL, password included.
        raise DatabaseRefused(f"{ENV_VAR} is not a valid database URL; expected {EXAMPLE_URL}") from None
    shown = url.render_as_string(hide_password=True)
    if url.drivername != DRIVER:
        raise DatabaseRefused(
            f"{ENV_VAR} ({shown}) uses the driver {url.drivername!r}; use {DRIVER}:// (psycopg 3)"
        )
    # The name the driver will really get: SQLAlchemy lets the query string override the path
    # (`?dbname=production`), so check the connect arguments, not `url.database`.
    dbname = url.get_dialect()().create_connect_args(url)[1].get("dbname")
    if not (isinstance(dbname, str) and dbname.endswith(REQUIRED_SUFFIX)):
        raise DatabaseRefused(
            f"{ENV_VAR} ({shown}) names the database {dbname!r}; refused: the test fixture only "
            f"touches a database whose name ends in '{REQUIRED_SUFFIX}' (spec 00 sec. 4). "
            "DATABASE_URL is never used."
        )
    return url


@dataclass(frozen=True)
class PgSchema:
    """One test session's own schema in the test database.

    ``url`` is the test database's URL with ``options=-csearch_path=<name>``, so every connection
    made from it (an engine, Alembic, a worker subprocess) works in this schema. ``public`` is not
    on the path, so nothing lands there by accident. The connections still holding a lock in it when
    the schema is dropped are ended first.

    **Never pass** ``options`` **in** ``connect_args``: the driver then replaces the URL's ``options``
    and the ``search_path`` pin is lost without a word (the path falls back to ``"$user", public``
    and tables land in ``public``). To add a server setting, extend the URL's own value::

        url = schema.url.update_query_dict({"options": f"{schema.url.query['options']} -cstatement_timeout=5000"})

    Other ``connect_args`` are safe, ``application_name`` included: the cleanup finds connections by
    their locks, not by a name.
    """

    name: str
    url: URL

    def engine(self) -> AsyncEngine:
        """An async engine (SQLAlchemy 2 with psycopg 3) on this schema, with no pool.

        A test drives it with `run_async`, whose loop ends with the call; a pooled connection would
        outlive its loop, so there is no pool (rule 4). Dispose of it when done.

        Every connection runs at the isolation level the state core pins (READ COMMITTED, as
        `agentogami.kernel.state.engine.make_engine` does), so a server whose default differs does not
        make the tests run at another one.
        """
        return make_engine(self.url, pooled=False)


# Ported from langgraph@49cce0c libs/langgraph/tests/conftest_checkpointer.py:_checkpointer_postgres_aio
# (L151-172) and its sync twin _checkpointer_postgres (L80-97), with changes: a uniquely named schema in
# the one test database instead of a new database per run (spec 00 §4), created and dropped over a
# sync connection (a pytest fixture has no event loop), with the URL checked first and every
# connection pinned to the schema by its search_path.
@contextmanager
def isolated_schema(url: str | URL) -> Iterator[PgSchema]:
    """A new, uniquely named schema in the test database, dropped on exit, also when the body raises.

    The URL is checked like ``AGENTOGAMI_TEST_DATABASE_URL`` before anything connects. Parallel
    runs on one database each get their own schema, so they never collide.
    """
    base = _checked(url)
    name = f"pytest_{uuid4().hex[:16]}"
    admin = create_engine(base, poolclass=NullPool)
    try:
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{name}"'))
        scoped = base.update_query_dict({"options": f"-csearch_path={name}"})
        try:
            yield PgSchema(name=name, url=scoped)
        finally:
            try:
                with admin.begin() as conn:
                    
                    # (L162-168): end leftover connections first, or a leaked open transaction holds a
                    # lock in the schema and the drop waits forever. reference ends a whole test database's
                    # connections; here only the ones that hold a lock in this schema, so a parallel
                    # run on the same database is left alone. The lock timeout is the backstop.
                    conn.execute(text(f"SET LOCAL lock_timeout = '{DROP_LOCK_TIMEOUT}'"))
                    for owned in (*namespace_translation(scoped).values(), name):
                        conn.execute(_END_LOCK_HOLDERS, {"name": owned})
                        conn.execute(text(f'DROP SCHEMA IF EXISTS "{owned}" CASCADE'))
            except OperationalError as exc:
                if getattr(exc.orig, "sqlstate", None) != LOCK_NOT_AVAILABLE:
                    raise
                raise RuntimeError(
                    f'could not drop the test schema "{name}": a lock in it was still held after '
                    f"{DROP_LOCK_TIMEOUT} (the schema is left in the database)"
                ) from exc
    finally:
        admin.dispose()
