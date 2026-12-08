"""The runtime tests' harness (T02.30; runtime-hosts.md section 6): a schema migrated to head, the ports
runtime takes by injection, seeded runs and reads of every table.

- `StubRootScope` stands in for policy's `root_scope` port (02.82): the root `RunScope` and the policy
  revision, with an optional `gate` the test awaits inside the start transaction (a rendezvous of two
  starts, or a pause while the first holds its rows);
- `RecordingRejector` stands in for dispatch's `reject_pending` (a no-op until spec 03): it reads the run's
  status through the caller's unit, so the test sees that the call ran after the status was written (that it
  ran in the cancel's transaction is shown by a rejector that fails: `test_runtime_cancel.py`'s 02.34 I1 test);
- `RecordingEmit` is events' real `emit` (02.20) with a record of each draft, and an optional commit gate;
- `Clock` is runtime's injected clock, which a test moves (02.31's leases); `recover_by_hand` moves a run on
  as `Runtime.recover` and `resume` do (02.35), so a test can make a worker stale;
- `make_runtime` builds a runtime that starts, claims, fences and renews: its `execute` ports (02.32) are
  `Unwired`, which fail the test if used (`execute_harness.Rig.wired` builds the wired runtime).

Every async step runs through `run_async` on its own loop (rule 5), with an engine of its own and no
pool, as in `tests/kernel/state/conftest.py`. The fixtures are in `conftest.py`; this module has its own
name so the tests import it directly (a test never imports `conftest`, whose module name every test
directory shares).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy import Executable, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from agentogami.contracts import (
    CONTRACTS_VERSION,
    EventDraft,
    Limits,
    Principal,
    PrincipalKind,
    RunScope,
    Scope,
    SpecRef,
)
from agentogami.kernel.budget import Budget
from agentogami.kernel.events.deltas import DeltaChannel
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.runtime import Runtime
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.engine import ISOLATION_LEVEL
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async

T = TypeVar("T")

SCOPE = Scope(client_id="c1", tenant_id="t1")
NOW = datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc)  # runtime's fake clock
DEADLINE = NOW + timedelta(hours=1)  # the root scope's absolute deadline (design section 7.1 step 3)
CURRENCY = "USD"
SPEC_REF = SpecRef(client_id="c1", name="assistant", version="1", spec_hash="spec-hash-1")
CORE_RELEASE = "0.3.0"
POLICY_REVISION = 7
LIMITS = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=5_000_000)
ROOT_SCOPE = RunScope(allowed_tools=frozenset({"search"}), limits=LIMITS, depth=0, deadline=DEADLINE)
GATE_TIMEOUT_S = 10.0  # a gate that is never opened fails the test instead of hanging it


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


def principal(
    subject_id: str = "u1", *, client_id: str = "c1", tenant_id: str = "t1",
    scopes: frozenset[str] = frozenset({"tools.read"}),
) -> Principal:
    return Principal(
        client_id=client_id, tenant_id=tenant_id, subject_id=subject_id, kind=PrincipalKind.USER, scopes=scopes,
    )


class StubRootScope:
    """policy's `root_scope` port until 02.82: `ROOT_SCOPE` and `POLICY_REVISION`. Each call is recorded
    with the principal and the instant it was given; `gate`, if set, is awaited inside the call, while the
    start's transaction holds what it has locked so far."""

    def __init__(self, gate: Callable[[], Awaitable[None]] | None = None) -> None:
        self.calls: list[tuple[Principal, datetime]] = []
        self.gate = gate

    async def __call__(
        self, uow: SqlUnitOfWork, principal: Principal, now: datetime, *, mode: str = "work",
    ) -> tuple[RunScope, int]:
        self.calls.append((principal, now))
        if self.gate is not None:
            await self.gate()
        return ROOT_SCOPE, POLICY_REVISION


class RecordingRejector:
    """dispatch's `reject_pending(uow, run_id)` (contracts `PendingRejector`; a no-op until spec 03). Each
    call records the run, the unit's scope and the run's status as the caller's unit sees it: `cancelled`
    there shows that the call ran after the status was written, not that it ran in the same transaction (a
    later unit sees it too). That it did is shown by a rejector that raises: the cancel then writes nothing
    (`test_runtime_cancel.py::test_cancel_rolls_back_when_reject_pending_fails`, the 02.34 review's I1)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Scope, str]] = []

    async def reject_pending(self, uow: SqlUnitOfWork, run_id: str) -> None:
        from agentogami.kernel.dispatch.pending_actions import PendingActions
        runs = tables.runs
        status = (await uow.session.execute(select(runs.c.status).where(runs.c.run_id == run_id))).scalar_one()
        self.calls.append((run_id, uow.scope, status))
        await PendingActions().reject_pending(uow, run_id)


class RecordingEmit:
    """events' own `emit(uow, draft)` (02.20), with a record of each draft it was handed. `gate`, if set, is
    registered as a `before_commit` hook of each unit at its first draft, ahead of the outbox's flush: the
    unit then waits there, inside its transaction, holding every row it has locked so far (02.31's claim:
    its `runs` rows), until the test opens the gate."""

    def __init__(self, gate: Callable[[], Awaitable[None]] | None = None) -> None:
        self.drafts: list[EventDraft] = []
        self.gate = gate
        self._gated: list[SqlUnitOfWork] = []

    def __call__(self, uow: SqlUnitOfWork, draft: EventDraft) -> None:
        self.drafts.append(draft)
        if self.gate is not None and not any(each is uow for each in self._gated):
            self._gated.append(uow)
            uow.before_commit(self.gate)
        emit(uow, draft)

    def types(self) -> list[str]:
        return [draft.type.value for draft in self.drafts]


@dataclass
class Ports:
    """The ports a test hands the runtime, kept so it can read what they saw."""

    root_scope: StubRootScope = field(default_factory=StubRootScope)
    rejector: RecordingRejector = field(default_factory=RecordingRejector)
    emit: RecordingEmit = field(default_factory=RecordingEmit)


class Clock:
    """runtime's injected clock, stopped at `now` until a test moves it (`advance`)."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now


def make_runtime(
    engine: AsyncEngine, ports: Ports, *, client_id: str = "c1", clock: Callable[[], datetime] | None = None,
    lease_s: float | None = None, scan_grace_s: float | None = None,
) -> Runtime:
    """The runtime on `engine`, with the test's ports and the fake clock (stopped at `NOW` unless a `clock` is
    given). `client_id` is the client of the deployment's spec (02.31's worker claims that client's runs):
    a test that claims uses a client of its own, so it never meets another test's runs in the shared schema.
    `lease_s` is the lease length, the runtime's default (30 s) unless given. `scan_grace_s` is the scanner's skew
    margin (H1-12), the runtime's default (none: the tests' actors share one clock) unless given."""
    spec_ref = SPEC_REF if client_id == SPEC_REF.client_id else SpecRef(
        client_id=client_id, name=SPEC_REF.name, version=SPEC_REF.version, spec_hash=SPEC_REF.spec_hash
    )
    extra: dict[str, Any] = {} if lease_s is None else {"lease_s": lease_s}
    if scan_grace_s is not None:
        extra["scan_grace_s"] = scan_grace_s
    now = (lambda: NOW) if clock is None else clock
    return Runtime(
        units=SqlUnitOfWorkFactory(engine),
        spec_ref=spec_ref,
        core_release=CORE_RELEASE,
        root_scope=ports.root_scope,
        reject_pending=ports.rejector,
        currency=CURRENCY,
        emit=ports.emit,
        assembler=Unwired(),
        agent_check=Unwired(),
        budget=Budget(emit=ports.emit, fence=Unwired(), clock=now),
        deltas=DeltaChannel(),
        polling_tools=Unwired(),
        run_end=Unwired(),
        clock=now,
        **extra,
    )


class Unwired:
    """The `execute` ports (02.32, 02.33) of a runtime that never executes: 02.30's and 02.31's tests start,
    claim, fence and renew only (and read a result). Any use fails the test (`execute_harness.Rig.wired` builds
    the wired runtime)."""

    async def assemble(self, ref: SpecRef) -> Any:
        raise AssertionError("this runtime is not wired for execute (execute_harness.Rig.wired)")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("this runtime is not wired for execute (execute_harness.Rig.wired)")


class RuntimeDb:
    """A schema migrated to head, the helpers that reach it, and seeded runs."""

    new_id = staticmethod(new_id)

    def __init__(self, schema: PgSchema) -> None:
        self.schema = schema

    def engine(self, application_name: str | None = None) -> AsyncEngine:
        """An engine on the schema with no pool; `application_name` tags its connections, so a watcher can
        find them in `pg_stat_activity` (an `options` connect argument would drop the schema's pin)."""
        if application_name is None:
            return self.schema.engine()
        return create_async_engine(
            self.schema.url, poolclass=NullPool, isolation_level=ISOLATION_LEVEL,
            connect_args={"application_name": application_name},
        )

    def run(self, fn: Callable[[AsyncEngine], Awaitable[T]], *, application_name: str | None = None) -> T:
        """`fn(engine)` on a fresh selector loop, with an engine made for it and disposed after."""

        async def go() -> T:
            engine = self.engine(application_name)
            try:
                return await fn(engine)
            finally:
                await engine.dispose()

        return run_async(go())

    def start(
        self, who: Principal, session_id: str, input: str, request_key: str, *, supersede: bool = False,
        ports: Ports | None = None,
    ) -> str:
        """One `Runtime.start` on its own loop and engine."""
        ports = Ports() if ports is None else ports
        return self.run(lambda engine: make_runtime(engine, ports).start(
            who, session_id, input, request_key, supersede=supersede
        ))

    def execute(self, statement: Executable | str, params: dict[str, Any] | None = None) -> list[Any]:
        """One statement in its own committed transaction; the rows it returns, if any."""

        async def go(engine: AsyncEngine) -> list[Any]:
            sql = text(statement) if isinstance(statement, str) else statement
            async with engine.begin() as conn:
                result = await (conn.execute(sql) if params is None else conn.execute(sql, params))
                return list(result.all()) if result.returns_rows else []

        return self.run(go)

    def snapshot(self) -> dict[str, list[str]]:
        """Every row of every table, each table's rows in a stable order: equal snapshots mean nothing was
        written, deleted or changed in between."""

        async def go(engine: AsyncEngine) -> dict[str, list[str]]:
            seen: dict[str, list[str]] = {}
            async with engine.connect() as conn:
                for name, table in sorted(tables.metadata.tables.items()):
                    rows = (await conn.execute(select(table))).mappings().all()
                    seen[name] = sorted(repr(sorted(dict(row).items())) for row in rows)
            return seen

        return self.run(go)

    def rows(self, table: str, where: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(row._mapping) for row in self.execute(f"SELECT * FROM {table} WHERE {where}", params)]

    def runs_in(self, session_id: str) -> list[dict[str, Any]]:
        return self.rows("runs", "session_id = :s ORDER BY created_at, run_id", {"s": session_id})

    def run_row(self, run_id: str) -> dict[str, Any]:
        [row] = self.rows("runs", "run_id = :r", {"r": run_id})
        return row

    def events(self, run_id: str) -> list[dict[str, Any]]:
        return self.rows("outbox_events", "run_id = :r ORDER BY seq", {"r": run_id})

    def requests(self, subject_id: str) -> list[dict[str, Any]]:
        return self.rows("run_requests", "subject_id = :s ORDER BY request_key", {"s": subject_id})

    def budget_rows(self, run_id: str) -> list[dict[str, Any]]:
        return self.rows("budget_scopes", "key = :r", {"r": run_id})

    def segments(self, run_id: str) -> list[dict[str, Any]]:
        return self.rows("run_segments", "run_id = :r ORDER BY generation", {"r": run_id})

    def seed_run(
        self, session_id: str, status: str, *, subject_id: str = "u1", generation: int = 2, client_id: str = "c1",
        tenant_id: str = "t1", resume_requested: bool = False, cancel_requested: bool = False,
    ) -> str:
        """A run of `subject_id` in `session_id`, at `status` and `generation`, written as runtime's later
        items leave it (a lease only while `running`); its root-run budget row is not needed here."""
        values = run_values(
            session_id, status, subject_id=subject_id, generation=generation, client_id=client_id,
            tenant_id=tenant_id, resume_requested=resume_requested, cancel_requested=cancel_requested,
        )
        self.execute(insert(tables.runs).values(values))
        return str(values["run_id"])


def run_values(
    session_id: str, status: str, *, subject_id: str = "u1", generation: int = 2, client_id: str = "c1",
    tenant_id: str = "t1", resume_requested: bool = False, cancel_requested: bool = False,
) -> dict[str, Any]:
    """The `runs` row `RuntimeDb.seed_run` writes (a new `run_id`), for a test that inserts several at once."""
    run_id = new_id("run")
    running = status == "running"
    return dict(
        client_id=client_id, tenant_id=tenant_id, run_id=run_id, session_id=session_id, root_run_id=run_id,
        parent_run_id=None, status=status, limit_reason="budget" if status == "limit_reached" else None,
        spec_hash="spec-hash-0", core_release="0.2.0", contracts_version=CONTRACTS_VERSION,
        principal=principal(subject_id, client_id=client_id, tenant_id=tenant_id).model_dump(mode="json"),
        scope=ROOT_SCOPE.model_dump(mode="json"), deadline=DEADLINE, policy_revision=6, input="the earlier request",
        result=None, active_time_s=12.5, active_since=NOW if running else None, cancel_requested=cancel_requested,
        generation=generation, lease_owner="worker-1" if running else None,
        lease_expires_at=NOW + timedelta(seconds=30) if running else None,
        revision=3, resume_requested=resume_requested, policy_denials=1,
    )


async def recover_by_hand(engine: AsyncEngine, run_id: str, generation: int) -> None:
    """The run at `generation` moved on as the scanner's `Runtime.recover` moves a run whose lease lapsed
    (runtime-hosts.md section 4 "Transitions": `running` -> `interrupted`, generation + 1 fences the old
    worker), with the resume requested (`Runtime.resume`) that lets a worker claim it again; a direct write
    that needs no lapsed lease. The lease columns are left as the old worker had them."""
    runs = tables.runs
    async with engine.begin() as conn:
        moved = await conn.execute(
            update(runs).where(runs.c.run_id == run_id, runs.c.generation == generation).values(
                status="interrupted", generation=generation + 1, resume_requested=True, active_since=None,
                revision=runs.c.revision + 1,
            )
        )
    assert moved.rowcount == 1, f"run {run_id} was not at generation {generation}"


async def wait_until_one_waits_on_a_lock(engine: AsyncEngine, application_name: str) -> None:
    """Poll until a connection tagged `application_name` waits on a row lock (`pg_stat_activity`), or fail.
    Pattern from tests/kernel/events/test_events_outbox.py::test_acme_late_commit_event_not_skipped_by_cursor
    (the watcher polls `pg_locks` for the second writer's ungranted lock); here the tag finds the connection,
    because the runtime opens its own."""
    async with engine.connect() as watcher:
        for _ in range(1000):
            waiting = (await watcher.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :tag AND wait_event_type = 'Lock'"),
                {"tag": application_name},
            )).scalar_one()
            await watcher.rollback()
            if waiting:
                return
            await asyncio.sleep(0.01)
    raise AssertionError("the second start never waited on a lock the first one holds")


def start_while_the_first_holds_its_key(db: RuntimeDb, who: Principal, session_id: str, ports: Ports) -> list[Any]:
    """Two starts with the same key and body. The first stops inside its transaction, after its
    `run_requests` insert (in the root scope call), until the second is seen waiting on a lock; then the
    first goes on and commits. Returns both outcomes, an exception as a value."""
    tag = new_id("t0230")

    async def go(engine: AsyncEngine) -> list[Any]:
        holding, release = asyncio.Event(), asyncio.Event()

        async def gate() -> None:
            holding.set()
            await asyncio.wait_for(release.wait(), timeout=GATE_TIMEOUT_S)

        ports.root_scope.gate = gate
        runtime = make_runtime(engine, ports)
        first = asyncio.create_task(runtime.start(who, session_id, "hello", "k-1"))
        await asyncio.wait_for(holding.wait(), timeout=GATE_TIMEOUT_S)
        second = asyncio.create_task(runtime.start(who, session_id, "hello", "k-1"))
        try:
            await wait_until_one_waits_on_a_lock(engine, tag)
        finally:
            release.set()
        return list(await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=GATE_TIMEOUT_S))

    return db.run(go, application_name=tag)


def migrated_runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own, migrated to head, for as long as the generator is open."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield RuntimeDb(schema)
