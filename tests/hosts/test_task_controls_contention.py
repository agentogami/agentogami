"""Live Stack 1 self-tests (2026-11-03): the task-controls lock was held for seconds, so parallel starts were refused busy.

Three self-tests of a RAG agent (15 cases each, four attempts at once, P37) logged 124 `busy refusal` lines in 40 minutes
(`lock=task-controls mode=exclusive waited_ms=2001`, `where=quality_starter:current` and `task_starter:lock_claim_tasks`), and
dozens of case and judge attempts failed with `LockBusy`. The holder was every unit that takes the lock: `TaskControls.capacity`
runs two scans of the client's starts (`_occupied`, `holds_place`) under it. On the live database (8,424 starts, 9,237 runs,
19,270 reservations) their plans cost 14.7 M and 562 k, above PostgreSQL's `jit_above_cost` (100 000) and its optimize and
inline thresholds (500 000), so each was JIT-compiled before it ran: EXPLAIN ANALYZE gave 749 ms and 1,135 ms, of which JIT
took 712 ms and 1,114 ms; with `SET jit = off` the same two queries took 22 ms each. One capacity check held the client's
lock ~1.9 s, twice per start (`prepare_evaluation` and `TaskStarter.admission`), so the next waiter met 's 2 s bound.

The fix: every connection of the state engine runs with `jit=off` (`kernel/state/engine.py`), as the appliance's own
PostgreSQL already does (`hosts/appliance.py`). This test seeds the live volumes and runs parallel starts' critical section
(`TaskControls.lock` then `capacity`), on the server's own JIT setting (on, the default), and asserts that no start is refused busy.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, text

from agentogami.contracts import Limits, RunScope, Scope
from agentogami.hosts.task_controls import TaskControls
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import busy
from agentogami.kernel.state.migrate import upgrade
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import isolated_schema, run_async

pytestmark = pytest.mark.postgres

SCOPE = Scope(client_id="c1", tenant_id="t1")
NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
# The live database's volumes (cap_tasks.starts 8,424; runs 9,237; reservations 19,270; tasks 293), rounded.
TASKS, STARTS_PER_TASK, RESERVATIONS_PER_RUN = 300, 28, 2
# Parallel starts: four case attempts (P37 PARALLEL_CASES), their four runs' admissions and the task scanner.
PARALLEL, ROUNDS = 9, 3


def _principal(subject="owner"):
    return {"client_id": "c1", "tenant_id": "t1", "subject_id": subject, "kind": "user", "scopes": []}


async def _seed(engine):
    """The live shape, in bulk: paused tasks of the owner, each with finished (terminal, settled, ledgered) starts."""
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000)
    scope = RunScope(allowed_tools=frozenset({"search"}), limits=limits, depth=0,
                     deadline=NOW + timedelta(days=1)).model_dump(mode="json")
    task_rows, run_rows, budget_rows, start_rows, reservation_rows = [], [], [], [], []
    for t in range(TASKS):
        task_id = f"task-{t}"
        task_rows.append(dict(client_id="c1", tenant_id="t1", revision=0, task_id=task_id, owner_subject_id="owner",
            principal=_principal(), members=[], objective="o", source_message={}, constraints=[], done_criteria=[],
            state="paused", scope_snapshot={}, spend_limit=10_000_000, max_runs=40, auto_resume=False, resume_cap=0,
            task_session_id=f"session-{t}", creation_key=f"key-{t}", fingerprint="f"))
        for s in range(STARTS_PER_TASK):
            run_id = f"run-{t}-{s}"
            run_rows.append(dict(client_id="c1", tenant_id="t1", run_id=run_id, session_id=f"s-{t}-{s}",
                root_run_id=run_id, parent_run_id=None, status="completed", limit_reason=None, spec_hash="spec",
                core_release="0.1.0", principal=_principal(), scope=scope, deadline=NOW + timedelta(days=1),
                policy_revision=0, input="hello", result=None, active_time_s=1.0, active_since=None,
                cancel_requested=False, generation=1, lease_owner=None, lease_expires_at=None, revision=0,
                resume_requested=False, policy_denials=0))
            budget_rows.append(dict(client_id="c1", tenant_id="t1", kind="root_run", key=run_id, period="run",
                currency="USD", allowance=10_000_000, settled=100, held=0, max_model_requests=40, max_tool_calls=80,
                model_requests=1, tool_calls=0))
            start_rows.append(dict(client_id="c1", tenant_id="t1", task_id=task_id, seq=s + 1, wake_key=f"w-{t}-{s}",
                request_key=f"r-{t}-{s}", session_id=f"s-{t}-{s}", input="go", principal=_principal(),
                fingerprint="f", task_revision=0, reason="evaluation", status="admitted", run_id=run_id))
            for r in range(RESERVATIONS_PER_RUN):
                reservation_rows.append(dict(client_id="c1", tenant_id="t1", attempt_id=f"a-{t}-{s}-{r}", run_id=run_id,
                    root_run_id=run_id, segment_id=f"seg-{t}-{s}", generation=1, purpose="main", role="main", model="m",
                    currency="USD", bound=100, held=0, actual=100,
                    scopes=[{"kind": "root_run", "key": run_id, "period": "run"}], status="settled"))
    async with engine.begin() as conn:
        for table, rows in ((tasks, task_rows), (tables.runs, run_rows), (tables.budget_scopes, budget_rows),
                            (starts, start_rows), (tables.reservations, reservation_rows)):
            for at in range(0, len(rows), 2000):
                await conn.execute(insert(table), rows[at:at + 2000])
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text("ANALYZE"))


@pytest.fixture(scope="module")
def seeded(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        async def prepare():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
                await _seed(engine)
            finally:
                await engine.dispose()
        run_async(prepare())
        yield schema


def test_the_engine_turns_jit_off_and_keeps_the_schema_pin(seeded):
    """The mechanism: a connection of the state engine reports `jit = off` whatever the server's default (on here), and the
    URL's own `options` (the test schema's search_path pin) still apply. Plant: no `SET jit = off` in `make_engine`."""
    async def go():
        engine = seeded.engine()
        try:
            async with engine.connect() as conn:
                jit = (await conn.execute(text("SHOW jit"))).scalar_one()
                path = (await conn.execute(text("SHOW search_path"))).scalar_one()
        finally:
            await engine.dispose()
        return jit, path
    jit, path = run_async(go())
    assert jit == "off", jit
    assert path == seeded.name, path


def test_the_capacity_scans_are_not_jit_compiled_at_the_live_volumes(seeded):
    """At the live volumes the planner's cost of the capacity scans passes every JIT threshold (as on Stack 1), yet no
    query of the engine is JIT-compiled: EXPLAIN ANALYZE shows no JIT section. Plant: JIT left to the server (on)."""
    controls = TaskControls(authority=None, clock=datetime.now, config=None)
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql
    occupied = select(starts.c.tenant_id, starts.c.task_id, starts.c.seq).where(starts.c.client_id == "c1",
                                                                               controls._occupied())
    placed = select(*tasks.c).where(tasks.c.client_id == "c1", tasks.c.tenant_id == "t1",
                                    tasks.c.principal["subject_id"].astext == "owner", controls.holds_place())

    async def go():
        engine = seeded.engine()
        plans = []
        try:
            async with engine.connect() as conn:
                for query in (occupied, placed):
                    sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
                    sql = sql.replace("cap_tasks.", namespace_translation(seeded.url)["cap_tasks"] + ".")
                    lines = (await conn.execute(text("EXPLAIN (ANALYZE, FORMAT TEXT) " + sql))).scalars().all()
                    plans.append("\n".join(lines))
                threshold = float((await conn.execute(text("SHOW jit_above_cost"))).scalar_one())
        finally:
            await engine.dispose()
        return plans, threshold
    plans, threshold = run_async(go())
    for plan in plans:
        cost = float(plan.split("cost=", 1)[1].split("..", 1)[1].split(" ", 1)[0])
        assert cost > threshold, f"the seeded volumes no longer make this plan pass the JIT threshold: {cost}"
        assert "JIT:" not in plan, plan


def test_parallel_starts_under_the_task_controls_lock_are_never_refused_busy(seeded):
    """N parallel starts each take the client's task-controls lock and run `capacity` under it (the critical section of
    `prepare_evaluation` and `TaskStarter.admission`). The property: none of them is refused busy ('s 2 s bound). Live
    (JIT on) one hold was ~1.9 s and most waiters were refused; the holds are printed, not asserted. Plant: JIT left to the
    server: 18 of 27 refused, longest hold 0.885 s (measured 2026-11-03)."""
    controls = TaskControls(authority=None, clock=datetime.now, config=SimpleNamespace(
        max_active_tasks_per_principal=1000, max_task_runs_per_deployment=1000))
    task = {"task_id": "task-new", "tenant_id": "t1", "principal": _principal()}
    holds, refused = [], []

    async def start(units):
        async with units(SCOPE) as uow:
            await controls.lock(uow)
            began = time.monotonic()
            await controls.capacity(uow, task, new_claim=True)
        holds.append(time.monotonic() - began)   # the transaction lock is held from the grant to the unit's COMMIT

    async def one(units):
        for _ in range(ROUNDS):
            try:
                await start(units)
            except Exception as error:   # noqa: BLE001 - counted below
                if not busy(error):
                    raise
                refused.append(error)

    async def go():
        engine = seeded.engine()
        try:
            units = SqlUnitOfWorkFactory(engine)
            await asyncio.gather(*(one(units) for _ in range(PARALLEL)))
        finally:
            await engine.dispose()
    run_async(go())
    print(f"\ncontention: {PARALLEL} x {ROUNDS} starts, {len(refused)} refused busy, longest hold "
          f"{max(holds, default=0):.3f}s, total hold {sum(holds):.2f}s")
    assert not refused, f"{len(refused)} of {PARALLEL * ROUNDS} starts refused busy; longest hold {max(holds):.2f}s"
    assert len(holds) == PARALLEL * ROUNDS
    # Round-6 review: the property is zero busy refusals; the holds are reported (above), not asserted, so a loaded machine's
    # slower holds cannot fail a run that refused nothing.
