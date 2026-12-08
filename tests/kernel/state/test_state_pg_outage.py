"""02.14's fault, the `pg_outage` proxy (agentogami/testing/faults/pg_outage.py; state-events.md section 5 row 02.14,
"a TCP proxy that drops connections"; section 6 A4 part 1, "`pg_outage` cuts the connection ..."; design I12).

The proxy sits between a test's own engine and the shared test database and drops only its own connections: a
connection through it works, `cut()` drops every open one and refuses new ones, `restore()` lets a new one in, and
`cut_during_commit()` drops the connection when the next COMMIT goes through, with the commit landed or lost. The
runtime tests (tests/kernel/runtime/test_runtime_fail_closed.py) use it to prove the kernel fails closed.
"""

from __future__ import annotations

import socket
import threading
from dataclasses import replace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.testing.db import PgSchema, run_async
from agentogami.testing.faults import PgOutage

pytestmark = pytest.mark.postgres


def _proxy_threads() -> list[str]:
    return [thread.name for thread in threading.enumerate() if thread.name.startswith("pg-outage")]


def _engine_through(proxy: PgOutage, schema: PgSchema) -> AsyncEngine:
    return replace(schema, url=proxy.url).engine()


def test_pg_outage_proxy_cut_and_restore(pg_schema: PgSchema) -> None:
    """A connection through the proxy works (the schema's `search_path` startup option reaches the server, and the
    proxy sees the COMMIT in the clear); `cut()` drops the open connection, and a new one is refused while it
    lasts; `restore()` lets a new connection in; `stop()` leaves no thread and no listener."""
    with PgOutage(pg_schema.url) as proxy:
        assert proxy.url.port != pg_schema.url.port and proxy.url.host == "127.0.0.1"

        async def go() -> None:
            engine = _engine_through(proxy, pg_schema)
            try:
                async with engine.connect() as conn:
                    assert (await conn.execute(text("SELECT current_schema()"))).scalar_one() == pg_schema.name
                    await conn.commit()
                    assert proxy.commits == 1  # the plain-text COMMIT: the proxy refused the SSL negotiation

                    async with engine.connect() as open_conn:
                        await open_conn.execute(text("SELECT 1"))
                        proxy.cut()
                        with pytest.raises(DBAPIError) as dropped:
                            await open_conn.execute(text("SELECT 1"))
                        assert dropped.value.connection_invalidated

                    with pytest.raises(DBAPIError):  # refused while cut
                        async with engine.connect() as refused:
                            await refused.execute(text("SELECT 1"))

                    proxy.restore()
                    async with engine.connect() as again:
                        assert (await again.execute(text("SELECT 1"))).scalar_one() == 1
            finally:
                await engine.dispose()

        run_async(go())
        assert (proxy.connections, proxy.refused >= 1) == (3, True)
    assert _proxy_threads() == []
    with pytest.raises(OSError):  # the listener is closed
        socket.create_connection(("127.0.0.1", proxy.port), timeout=2).close()
