"""The async engine (work item 02.10; rule 4; design section 4.1 rule 3).

One engine per process, made at startup by the host's bootstrap (02.40) and handed to the unit of
work factory; never one per request. Postgres through psycopg 3 only: there is no fallback to
memory, files, SQLite or a second database, so any other URL is refused here.
"""

from __future__ import annotations

from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from agentogami.kernel.state.namespace_schemas import configure_test_namespaces

DRIVER = "postgresql+psycopg"  # SQLAlchemy 2 with psycopg 3 (the 00.5 pins)
# state-events.md section 4 "Rules": correctness rests on conditional writes and row locks at READ
# COMMITTED, so the engine says so on every connection instead of trusting the server's default.
ISOLATION_LEVEL = "READ COMMITTED"



# pool_pre_ping=True)`) and make_task_engine_and_session (L73-101: a NullPool engine for work started
# with `asyncio.run`), with changes: the URL is checked first (psycopg 3 only), the isolation
# level is pinned, and reference's pool sizes and `pool_recycle` are left at SQLAlchemy's defaults unless the host
# sizes the pool (02.40; H1-06: `hosts/bootstrap.py:pool_for`).
def make_engine(
    url: str | URL, *, pooled: bool = True, pool_size: int | None = None, max_overflow: int | None = None
) -> AsyncEngine:
    """The state core's async engine for `url`, a ``postgresql+psycopg://`` URL.

    ``pooled=True`` is the process engine: a connection pool whose connections are pinged before
    use (``pool_pre_ping``), so one the server dropped is replaced instead of failing a unit of
    work. ``pooled=False`` is for a job started with ``asyncio.run`` or `run_async`: a pooled
    connection would outlive the loop it was made on, so there is no pool (``NullPool``).
    ``pool_size`` and ``max_overflow`` size the pool (a host sizes it for its claimed runs, H1-06); a caller that
    says nothing gets SQLAlchemy's 5 and 10.

    Raises ``ValueError`` for a malformed URL or another driver, without echoing the URL.
    """
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError):  # ValueError: a non-numeric port
        # `from None`: the parser's own message quotes the raw URL, password included.
        raise ValueError(f"the state database URL is not a valid {DRIVER}:// URL") from None
    if parsed.drivername != DRIVER:
        raise ValueError(
            f"state runs on Postgres through psycopg 3 ({DRIVER}://), not {parsed.drivername!r}; "
            "there is no fallback store (design section 4.1 rule 3)"
        )
    if pooled:
        sizes = {k: v for k, v in (("pool_size", pool_size), ("max_overflow", max_overflow)) if v is not None}
        engine = create_async_engine(parsed, pool_pre_ping=True, isolation_level=ISOLATION_LEVEL, **sizes)
    else:
        engine = create_async_engine(parsed, poolclass=NullPool, isolation_level=ISOLATION_LEVEL)
    event.listen(engine.sync_engine, "connect", _jit_off)
    return configure_test_namespaces(engine, parsed)


# Live Stack 1 self-tests (2026-11-03): the scans `TaskControls.capacity` runs under the client's task-controls lock cost
# 14.7 M and 562 k in the planner at 8,424 starts, past PostgreSQL's JIT thresholds (100 000; optimize and inline 500 000),
# so each was JIT-compiled first: 749 ms and 1,135 ms, of which JIT 712 ms and 1,114 ms; 22 ms each with `jit = off`. The
# lock was held ~1.9 s per check and parallel starts were refused busy ((15)'s 2 s bound). The state core's
# statements are short units of work, many of them under a lock held to COMMIT (rule 4; state-events.md section 4),
# so compiling one never pays. NET-NEW (docs/REFERENCE-PARAMETERS.md "Self-tests and the database"): `jit = off`, the appliance's own value
# (`hosts/appliance.py`, `postgres -c jit=off`), set on every new connection whatever the server's default, as the
# isolation level is. A session `SET`, not a startup `options` parameter: a session-mode pooler may refuse that one, and a
# test URL's `options` (its search_path pin) stays as it is.
def _jit_off(dbapi_connection, _connection_record) -> None:
    """`SET jit = off` on a new DBAPI connection, outside any transaction (the caller's autocommit setting is restored)."""
    autocommit = dbapi_connection.autocommit
    dbapi_connection.autocommit = True
    try:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SET jit = off")
        finally:
            cursor.close()
    finally:
        dbapi_connection.autocommit = autocommit
