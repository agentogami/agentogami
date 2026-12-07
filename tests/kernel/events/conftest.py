"""Shared fixtures of the events tests (T02.20; state-events.md section 6): a schema migrated to head,
the runs that events are emitted for, and reads of what the outbox holds.

Every async step runs through `run_async` on its own loop (rule 5: async psycopg needs the selector
loop on Windows), with an engine made for the step and disposed after it, as in `tests/kernel/state`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timezone
from typing import Any, TypeVar
from uuid import uuid4

import pytest
from sqlalchemy import Executable, insert, text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.kernel.state import tables
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async

T = TypeVar("T")

DEADLINE = datetime(2030, 1, 1, tzinfo=timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


class EventsDb:
    """A schema migrated to head, the helpers that reach it, and the runs the tests emit for."""

    new_id = staticmethod(new_id)

    def __init__(self, schema: PgSchema) -> None:
        self.schema = schema

    def run(self, fn: Callable[[AsyncEngine], Awaitable[T]]) -> T:
        """`fn(engine)` on a fresh selector loop, with an engine made for it and disposed after."""

        async def go() -> T:
            engine = self.schema.engine()
            try:
                return await fn(engine)
            finally:
                await engine.dispose()

        return run_async(go())

    def execute(self, statement: Executable | str, params: dict[str, Any] | None = None) -> list[Any]:
        """One statement in its own committed transaction; the rows it returns, if any."""

        async def go(engine: AsyncEngine) -> list[Any]:
            sql = text(statement) if isinstance(statement, str) else statement
            async with engine.begin() as conn:
                result = await (conn.execute(sql) if params is None else conn.execute(sql, params))
                return list(result.all()) if result.returns_rows else []

        return self.run(go)

    def add_run(self, *, client_id: str = "c1", tenant_id: str = "t1", **overrides: Any) -> dict[str, Any]:
        """Insert a valid `runs` row (a root run unless `root_run_id` and `parent_run_id` are given)."""
        run_id = overrides.pop("run_id", None) or new_id("run")
        row = {
            "client_id": client_id,
            "tenant_id": tenant_id,
            "run_id": run_id,
            "session_id": new_id("session"),
            "root_run_id": run_id,
            "parent_run_id": None,
            "status": "running",
            "limit_reason": None,
            "spec_hash": "spec-1",
            "core_release": "0.1.0",
            "principal": {"client_id": client_id, "tenant_id": tenant_id, "subject_id": "u1", "kind": "user", "scopes": []},
            "scope": {
                "allowed_tools": ["search"],
                "limits": {"model_requests": 10, "tool_calls": 10, "active_time_s": 60.0, "policy_denials": 3, "spend": 0},
                "depth": 0,
                "deadline": DEADLINE.isoformat(),
            },
            "deadline": DEADLINE,
            "policy_revision": 0,
            "input": "hello",
            "result": None,
            "active_time_s": 0.0,
            "active_since": None,
            "cancel_requested": False,
            "generation": 1,
            "lease_owner": None,
            "lease_expires_at": None,
            "revision": 0,
            "resume_requested": False,
            "policy_denials": 0,
        }
        row.update(overrides)
        self.execute(insert(tables.runs).values(**row))
        return row

    def seqs(self, run_id: str) -> list[int]:
        """The committed seqs of `run_id`, in order."""
        return [seq for (seq,) in self.execute("SELECT seq FROM outbox_events WHERE run_id = :r ORDER BY seq", {"r": run_id})]

    def last_seq(self, run_id: str) -> list[int]:
        """The run's counter, `[]` while it has no row."""
        return [n for (n,) in self.execute("SELECT last_seq FROM event_sequences WHERE run_id = :r", {"r": run_id})]

    def rows(self, run_id: str) -> list[dict[str, Any]]:
        """The run's outbox rows, every column, by seq."""
        found = self.execute("SELECT * FROM outbox_events WHERE run_id = :r ORDER BY seq", {"r": run_id})
        return [dict(row._mapping) for row in found]


def _upgraded(schema: PgSchema) -> None:
    async def go() -> None:
        engine = schema.engine()
        try:
            await upgrade(engine, contract=True)
        finally:
            await engine.dispose()

    run_async(go())


@pytest.fixture(scope="module")
def events_db(pg_schema: PgSchema) -> Iterator[EventsDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new ids."""
    with isolated_schema(pg_schema.url) as schema:
        _upgraded(schema)
        yield EventsDb(schema)
