"""Shared fixtures of the state tests (T02.10; state-events.md section 6): a schema migrated to head,
and builders for valid part-A rows that each test then breaks one way.

Every async step runs through `run_async` on its own loop (rule 5: async psycopg needs the
selector loop on Windows), so each step makes its own engine without a pool and disposes of it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timezone
from typing import Any, TypeVar
from uuid import uuid4

import pytest
from sqlalchemy import Executable, Table, insert, text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.kernel.state.migrate import upgrade
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.testing.db import PgSchema, isolated_schema, run_async

T = TypeVar("T")

DEADLINE = datetime(2030, 1, 1, tzinfo=timezone.utc)
STARTED = datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


class StateDb:
    """A schema (migrated to head, for `state_db`), the helpers that reach it, and valid rows for the
    part-A tables and migration 0002's."""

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

    def insert(self, table: Table, row: dict[str, Any]) -> None:
        self.execute(insert(table).values(**row))

    # --- valid rows; a test overrides the column it breaks ---------------------------------------

    @staticmethod
    def principal(client_id: str = "c1", tenant_id: str = "t1", subject_id: str = "u1") -> dict[str, Any]:
        return {"client_id": client_id, "tenant_id": tenant_id, "subject_id": subject_id, "kind": "user", "scopes": []}

    @staticmethod
    def run_scope() -> dict[str, Any]:
        limits = {"model_requests": 10, "tool_calls": 10, "active_time_s": 60.0, "policy_denials": 3, "spend": 0}
        return {"allowed_tools": ["search"], "limits": limits, "depth": 0, "deadline": DEADLINE.isoformat()}

    def run_row(self, *, client_id: str = "c1", tenant_id: str = "t1", **overrides: Any) -> dict[str, Any]:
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
            "principal": self.principal(client_id, tenant_id),
            "scope": self.run_scope(),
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
        return row

    @staticmethod
    def request_row(**overrides: Any) -> dict[str, Any]:
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "subject_id": "u1",
            "request_key": request_key_digest(new_id("key")),  # stored encoding since 0030
            "fingerprint": "0" * 64,
            "run_id": new_id("run"),
        }
        row.update(overrides)
        return row

    @staticmethod
    def segment_row(**overrides: Any) -> dict[str, Any]:
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "segment_id": new_id("segment"),
            "run_id": new_id("run"),
            "generation": 1,
            "sdk_run_id": None,
            "worker": "worker-1",
            "started_at": STARTED,
            "ended_at": None,
            "end_reason": None,
        }
        row.update(overrides)
        return row

    @staticmethod
    def message_row(**overrides: Any) -> dict[str, Any]:
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "run_id": new_id("run"),
            "idx": 0,
            "session_id": new_id("session"),
            "segment_id": new_id("segment"),
            "payload": {"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "hello"}]},
            "sdk_version": "1.107.1",
        }
        row.update(overrides)
        return row

    @staticmethod
    def tool_call_row(**overrides: Any) -> dict[str, Any]:
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "run_id": new_id("run"),
            "tool_call_id": new_id("call"),
            "message_idx": 1,
            "tool_name": "search",
        }
        row.update(overrides)
        return row

    @staticmethod
    def snapshot_row(**overrides: Any) -> dict[str, Any]:
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "spec_hash": new_id("spec"),
            "spec": {"name": "assistant"},
            "report": {"capabilities": []},
            "core_release": "0.1.0",
        }
        row.update(overrides)
        return row

    # --- migration 0002 (03.01): operations, approvals, session grants ---------------------------

    @staticmethod
    def operation_row(**overrides: Any) -> dict[str, Any]:
        """An admitted write (spec 03 section 4.1; design section 7.3 step 7): its resource key, and the
        idempotency key, generation and admission time every operation from `admitted` on holds."""
        op_id = new_id("op")
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "op_id": op_id,
            "run_id": new_id("run"),
            "tool_call_id": new_id("call"),
            "tool": "workorders.create",
            "tool_version": "1",
            "effect": "write_reconcilable",
            "args": {"asset_id": "A-1001"},
            "resource_key": new_id("acme:asset"),
            "preconditions": {},
            "description": "Create a work order for asset A-1001.",
            "digest": "0" * 64,
            "idempotency_key": op_id,
            "status": "admitted",
            "approval_id": None,
            "grant_id": None,
            "generation": 1,
            "receipt": None,
            "result_ref": None,
            "reason": None,
            "resolution": None,
            "evidence": None,
            "resolved_by": None,
            "admitted_at": STARTED,
            "completed_at": None,
            "resolved_at": None,
        }
        row.update(overrides)
        return row

    @staticmethod
    def approval_row(op_id: str, **overrides: Any) -> dict[str, Any]:
        """A pending approval of the operation `op_id`, which must exist (the column is a foreign key)."""
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "approval_id": new_id("approval"),
            "op_id": op_id,
            "run_id": new_id("run"),
            "tool": "workorders.create",
            "tool_version": "1",
            "digest": "0" * 64,
            "requested_by": "u1",
            "reviewers": {"roles": ["supervisor"], "count": 1, "not_requester": False},
            "decided_by": None,
            "note": None,
            "policy_revision": 0,
            "expires_at": DEADLINE,
            "revision": 0,
            "status": "pending",
            "status_reason": None,
            "decided_at": None,
            "consumed_at": None,
        }
        row.update(overrides)
        return row

    @staticmethod
    def grant_row(**overrides: Any) -> dict[str, Any]:
        """A live session grant: no end time and no end reason."""
        row = {
            "client_id": "c1",
            "tenant_id": "t1",
            "grant_id": new_id("grant"),
            "session_id": new_id("session"),
            "tool": "workorders.create",
            "tool_version": "1",
            "policy_revision": 0,
            "granted_by": "u1",
            "approval_id": new_id("approval"),
            "ended_at": None,
            "end_reason": None,
        }
        row.update(overrides)
        return row


def upgraded(schema: PgSchema) -> None:
    """Migrate `schema` to head through the programmatic path (`migrate.upgrade`)."""

    async def go() -> None:
        engine = schema.engine()
        try:
            await upgrade(engine, contract=True)
        finally:
            await engine.dispose()

    run_async(go())


@pytest.fixture(scope="module")
def state_db(pg_schema: PgSchema) -> Iterator[StateDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new ids."""
    with isolated_schema(pg_schema.url) as schema:
        upgraded(schema)
        yield StateDb(schema)


@pytest.fixture
def fresh_schema(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """An empty schema of its own for one test."""
    with isolated_schema(pg_schema.url) as schema:
        yield schema


@pytest.fixture
def empty_state_db(pg_schema: PgSchema) -> Iterator[StateDb]:
    """An empty schema of its own for one test, not migrated, with the `StateDb` helpers: a test that
    upgrades it step by step (0001, then head) writes rows between the steps (03.01)."""
    with isolated_schema(pg_schema.url) as schema:
        yield StateDb(schema)
