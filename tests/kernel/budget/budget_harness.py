"""The budget tests' harness (T02.60; gateway-budget.md section 6): a schema migrated to head, a run
seeded with its root-run budget row, a stand-in for runtime's fence and a recorder around events' emit:

- `fence_check`, a small test fence until runtime's (02.31): it locks the `runs` row (the first lock of
  the transaction, `agentogami.kernel.state.lock_order`) and raises `StaleGeneration` when the run's
  generation is not the fence's;
- `RecordingEmit`, events' real `emit(uow, draft)` (02.20) with a record of each draft and a switch that
  makes the unit's flush fail, so a test can see what was queued and what a failed outbox write undoes.

A seeded run belongs to client `c1` and, unless a test names others (02.61's deployment and principal
scopes), to tenant `t1` and subject `u1`; its unit of work runs in its own tenant's scope (`run.scope`).

Every async step runs through `run_async` on its own loop (rule 5), with an engine of its own and
no pool, as in `tests/kernel/state/conftest.py`. The fixtures are in `conftest.py`; this module has its own
name so the tests import it directly (a test never imports `conftest`, whose module name every test
directory shares).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy import Executable, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    BudgetScopeKey,
    BudgetScopeKind,
    EventDraft,
    Limits,
    NotFound,
    Principal,
    PrincipalKind,
    Run,
    RunFence,
    RunIdentity,
    RunScope,
    Scope,
    StaleGeneration,
)
from agentogami.kernel.budget import Budget, PeriodAllowances, open_root_scope
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import run_from_row
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async

T = TypeVar("T")

SCOPE = Scope(client_id="c1", tenant_id="t1")
NOW = datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc)  # the budget's fake clock
LEASE = NOW + timedelta(seconds=30)  # runtime-hosts.md section 4: a 30 s lease
DEADLINE = datetime(2030, 1, 1, tzinfo=timezone.utc)
CURRENCY = "USD"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


async def fence_check(uow: SqlUnitOfWork, fence: RunFence) -> Run:
    """The test fence (until runtime's, 02.31): the run in the unit's scope, its row locked, at the
    fence's generation, else `StaleGeneration` (I9; runtime-hosts.md section 4)."""
    runs = tables.runs
    where = [runs.c.run_id == fence.run_id, runs.c.client_id == uow.scope.client_id]
    if uow.scope.tenant_id is not None:
        where.append(runs.c.tenant_id == uow.scope.tenant_id)
    row = (await uow.session.execute(select(runs).where(*where).with_for_update())).mappings().first()
    if row is None:
        raise NotFound(f"no run {fence.run_id!r}")
    if row["generation"] != fence.generation:
        raise StaleGeneration(f"run {fence.run_id!r} is at generation {row['generation']}, not {fence.generation}")
    return run_from_row(row)


class RecordingEmit:
    """`emit(uow, draft) -> None`: events' own `emit` (02.20), which queues the draft for the unit's
    `before_commit` flush (the run's identity from its row, the next `seq` under the `event_sequences`
    lock, last). Each draft is recorded first. `fail_flush` registers a `before_commit` hook that raises
    ahead of the outbox's flush, as a failed outbox write would."""

    def __init__(self) -> None:
        self.drafts: list[EventDraft] = []
        self.fail_flush = False

    def __call__(self, uow: SqlUnitOfWork, draft: EventDraft) -> None:
        self.drafts.append(draft)
        if self.fail_flush:

            async def fail() -> None:
                raise RuntimeError("the outbox flush failed")

            uow.before_commit(fail)
        emit(uow, draft)

    def types(self) -> list[str]:
        return [draft.type.value for draft in self.drafts]


@dataclass(frozen=True)
class SeededRun:
    run_id: str
    segment_id: str
    fence: RunFence
    tenant_id: str = "t1"
    subject_id: str = "u1"
    session_id: str = "session-1"

    @property
    def root_key(self) -> BudgetScopeKey:
        return BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=self.run_id, period="run")

    @property
    def scope(self) -> Scope:
        """The unit-of-work scope of the run's own tenant."""
        return Scope(client_id="c1", tenant_id=self.tenant_id)

    @property
    def identity(self) -> RunIdentity:
        """The run's identity as runtime builds it (design section 5 L411-418): a root run."""
        return RunIdentity(
            principal=Principal(client_id="c1", tenant_id=self.tenant_id, subject_id=self.subject_id,
                                kind=PrincipalKind.USER, scopes=frozenset()),
            acting_as=None, session_id=self.session_id, run_id=self.run_id, segment_id=self.segment_id,
            root_run_id=self.run_id, parent_run_id=None, policy_revision=0, generation=self.fence.generation,
        )


class BudgetDb:
    """A schema migrated to head, the helpers that reach it, and seeded runs."""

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

    def in_uow(self, fn: Callable[[SqlUnitOfWork], Awaitable[T]], scope: Scope = SCOPE) -> T:
        """`fn(uow)` in one unit of work, committed when it returns."""

        async def go(engine: AsyncEngine) -> T:
            async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                return await fn(uow)

        return self.run(go)

    def execute(self, statement: Executable | str, params: dict[str, Any] | None = None) -> list[Any]:
        """One statement in its own committed transaction; the rows it returns, if any."""

        async def go(engine: AsyncEngine) -> list[Any]:
            sql = text(statement) if isinstance(statement, str) else statement
            async with engine.begin() as conn:
                result = await (conn.execute(sql) if params is None else conn.execute(sql, params))
                return list(result.all()) if result.returns_rows else []

        return self.run(go)

    def scope_row(self, kind: str, key: str, period: str) -> dict[str, Any]:
        found = self.execute(
            "SELECT settled, held, model_requests, tool_calls FROM budget_scopes "
            "WHERE client_id = 'c1' AND kind = :kind AND key = :key AND period = :period",
            {"kind": kind, "key": key, "period": period},
        )
        assert len(found) == 1, (kind, key, period)
        return dict(found[0]._mapping)

    def root_row(self, run: SeededRun) -> dict[str, Any]:
        return self.scope_row("root_run", run.run_id, "run")

    def reservations(self, run: SeededRun) -> list[dict[str, Any]]:
        rows = self.execute("SELECT * FROM reservations WHERE run_id = :r ORDER BY created_at, attempt_id", {"r": run.run_id})
        return [dict(row._mapping) for row in rows]

    def events(self, run: SeededRun) -> list[dict[str, Any]]:
        rows = self.execute("SELECT * FROM outbox_events WHERE run_id = :r ORDER BY seq", {"r": run.run_id})
        return [dict(row._mapping) for row in rows]

    def seed_run(
        self,
        *,
        spend: int = 10_000_000,
        model_requests: int = 40,
        tool_calls: int = 80,
        generation: int = 1,
        cancel_requested: bool = False,
        deadline: datetime = DEADLINE,
        lease_expires_at: datetime | None = LEASE,
        active_since: datetime | None = NOW,
        tenant_id: str = "t1",
        subject_id: str = "u1",
    ) -> SeededRun:
        """A running root run at `generation`, holding a live lease, with its event counter and its
        root-run budget row, which budget's `open_root_scope` opens from the run's limits. The run is
        `subject_id`'s, in `tenant_id`, and its segment has counted active time since `active_since`."""
        run_id = new_id("run")
        session_id = new_id("session")
        scope = RunScope(
            allowed_tools=frozenset({"search"}),
            limits=Limits(model_requests=model_requests, tool_calls=tool_calls, active_time_s=600.0,
                          policy_denials=3, spend=spend),
            depth=0,
            deadline=deadline,
        )
        self.execute(insert(tables.runs).values(
            client_id="c1", tenant_id=tenant_id, run_id=run_id, session_id=session_id, root_run_id=run_id,
            parent_run_id=None, status="running", limit_reason=None, spec_hash="spec-1", core_release="0.1.0",
            principal={"client_id": "c1", "tenant_id": tenant_id, "subject_id": subject_id, "kind": "user", "scopes": []},
            scope=scope.model_dump(mode="json"), deadline=deadline, policy_revision=0, input="hello", result=None,
            active_time_s=0.0, active_since=active_since, cancel_requested=cancel_requested, generation=generation,
            lease_owner="worker-1", lease_expires_at=lease_expires_at, revision=0, resume_requested=False,
            policy_denials=0,
        ))
        self.execute(insert(tables.event_sequences).values(client_id="c1", tenant_id=tenant_id, run_id=run_id, last_seq=0))
        run = SeededRun(run_id=run_id, segment_id=new_id("segment"), fence=RunFence(run_id=run_id, generation=generation),
                        tenant_id=tenant_id, subject_id=subject_id, session_id=session_id)
        self.in_uow(lambda uow: open_root_scope(uow, run_id, scope.limits, CURRENCY), scope=run.scope)
        return run


async def lockable(db: BudgetDb, sql: str, params: dict[str, Any]) -> bool:
    """Whether another connection can lock the rows `sql` selects right now (`FOR UPDATE NOWAIT`): `False`
    while a transaction holds one. The rows must exist, or the answer is `True` for nothing. 02.61's
    lock-order check (`test_scopes.py`); 02.62's too (`test_no_progress.py`)."""
    engine = db.schema.engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"{sql} FOR UPDATE NOWAIT"), params)
        return True
    except DBAPIError as error:
        assert getattr(error.orig, "sqlstate", None) == "55P03", error  # lock_not_available, nothing else
        return False
    finally:
        await engine.dispose()


def migrated_budget_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own, migrated to head, for as long as the generator is open."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield BudgetDb(schema)


def make_budget(recorder: RecordingEmit, *, allowances: PeriodAllowances | None = None, now: datetime = NOW) -> Budget:
    """The brake with the recording emit, the test fence and a clock stopped at `now` (the fake clock);
    `allowances` are the deployment and principal day allowances (02.61), none by default."""
    return Budget(emit=recorder, fence=fence_check, clock=lambda: now, allowances=allowances)
