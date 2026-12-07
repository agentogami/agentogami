"""T02.10: the scoped read repositories (work item 02.10; design section 8.1 L796-797: "Repositories
require a scope derived from the `Principal` for every query"; state-events.md L38; contracts
`Scope`, `NotFound`).

A repository cannot be built without a `Scope`, so it cannot run a query without one. A tenant scope
sees only its own client and tenant: tenant B gets `NotFound` for tenant A's run, as for an id that
does not exist (scenario 12, design section 14). `Scope.system(client_id)`, the scanner's and the
relay's, sees every tenant of its own client and nothing of another client's.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from agentogami.contracts import LimitReason, NotFound, Principal, Run, RunSegment, RunStatus, Scope
from agentogami.kernel.state import RunRepository, SegmentRepository, SqlUnitOfWorkFactory, make_engine, tables

ACTIVE = datetime(2026, 10, 12, 9, 30, tzinfo=timezone.utc)


def _read(state_db: Any, scope: Scope, run_id: str) -> tuple[Run | None, tuple[RunSegment, ...]]:
    async def go(engine: AsyncEngine) -> tuple[Run | None, tuple[RunSegment, ...]]:
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            try:
                run: Run | None = await uow.runs.get(run_id)
            except NotFound:
                run = None
            return run, await uow.segments.list_for_run(run_id)

    return state_db.run(go)


def test_repositories_require_scope(state_db: Any) -> None:
    """No scope, no repository; and tenant B cannot read tenant A (T02.10; design section 8.1 L797)."""
    session = AsyncSession(make_engine("postgresql+psycopg://agentogami@127.0.0.1:1/agentogami_test", pooled=False))
    principal = Principal(client_id="c1", tenant_id="tA", subject_id="u1", kind="user", scopes=frozenset())
    for repository in (RunRepository, SegmentRepository):
        for not_a_scope in (None, "c1", principal, {"client_id": "c1", "tenant_id": "tA"}):
            with pytest.raises(TypeError, match="Scope"):
                repository(session, not_a_scope)  # type: ignore[arg-type]

    run = state_db.run_row(tenant_id="tA")
    state_db.insert(tables.runs, run)
    state_db.insert(tables.run_segments, state_db.segment_row(tenant_id="tA", run_id=run["run_id"]))

    for scope, visible in (
        (Scope(client_id="c1", tenant_id="tA"), True),
        (Scope(client_id="c1", tenant_id="tB"), False),
        (Scope(client_id="c2", tenant_id="tA"), False),
        (Scope.system("c1"), True),
        (Scope.system("c2"), False),
    ):
        found, segments = _read(state_db, scope, run["run_id"])
        assert (found is not None, len(segments)) == (visible, 1 if visible else 0), scope
        if visible:
            assert found is not None and found.run_id == run["run_id"]
    with pytest.raises(NotFound):
        _read_or_raise(state_db, Scope(client_id="c1", tenant_id="tB"), run["run_id"])


def _read_or_raise(state_db: Any, scope: Scope, run_id: str) -> Run:
    async def go(engine: AsyncEngine) -> Run:
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            return await uow.runs.get(run_id)

    return state_db.run(go)


def test_the_run_repository_reads_back_a_run_record(state_db: Any) -> None:
    """A stored row reads back as the contract's `Run`, its JSON columns as records, its timestamps
    aware, and `limit_reason` typed."""
    run = state_db.run_row(
        status="limit_reached", limit_reason="no_progress", result={"partial": "half an answer"},
        active_since=ACTIVE, active_time_s=12.5, lease_owner="worker-1", lease_expires_at=ACTIVE,
        generation=3, revision=7, policy_revision=2, policy_denials=1, cancel_requested=True,
    )
    state_db.insert(tables.runs, run)
    found = _read_or_raise(state_db, Scope(client_id="c1", tenant_id="t1"), run["run_id"])
    assert isinstance(found, Run)
    assert found.status is RunStatus.LIMIT_REACHED and found.limit_reason is LimitReason.NO_PROGRESS
    assert found.principal.tenant_id == "t1" and found.scope.allowed_tools == frozenset({"search"})
    assert found.deadline == found.scope.deadline
    assert dict(found.result) == {"partial": "half an answer"}  # type: ignore[arg-type]
    assert (found.active_since, found.lease_expires_at) == (ACTIVE, ACTIVE)
    assert (found.generation, found.revision, found.policy_revision, found.policy_denials) == (3, 7, 2, 1)
    assert found.created_at.tzinfo is not None


def test_the_run_repository_finds_a_sessions_holder(state_db: Any) -> None:
    """`session_holder`: the session's nonterminal run (at most one, I10), else its latest run, else
    nothing; within the scope only."""
    session = state_db.new_id("session")
    scope = Scope(client_id="c1", tenant_id="t1")

    async def holder(engine: AsyncEngine, in_scope: Scope = scope) -> str | None:
        async with SqlUnitOfWorkFactory(engine)(in_scope) as uow:
            found = await uow.runs.session_holder(session)
            return None if found is None else found.run_id

    assert state_db.run(holder) is None
    done = state_db.run_row(session_id=session, status="completed")
    state_db.insert(tables.runs, done)
    assert state_db.run(holder) == done["run_id"]
    active = state_db.run_row(session_id=session, status="interrupted")
    state_db.insert(tables.runs, active)
    state_db.insert(tables.runs, state_db.run_row(session_id=session, status="cancelled"))
    assert state_db.run(holder) == active["run_id"]
    assert state_db.run(lambda engine: holder(engine, Scope(client_id="c1", tenant_id="t2"))) is None


def test_the_segment_repository_lists_a_runs_segments_by_generation(state_db: Any) -> None:
    run_id = state_db.new_id("run")
    for generation in (2, 1, 3):
        state_db.insert(tables.run_segments, state_db.segment_row(run_id=run_id, generation=generation))
    _, segments = _read(state_db, Scope(client_id="c1", tenant_id="t1"), run_id)
    assert [s.generation for s in segments] == [1, 2, 3]
    assert all(isinstance(s, RunSegment) and s.run_id == run_id for s in segments)
