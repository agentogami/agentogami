"""A finished run's held MODEL reservation occupied task capacity forever.

An unknown-outcome model attempt (a read timeout, a cut stream) keeps its hold by design, and nothing
settles it later. `TaskControls._occupied` counted any unsettled reservation of a terminal family, so two such evaluation
tasks filled `max_active_tasks_per_principal=2` and every later self-test was refused "task principal capacity is full".
Now only a non-model hold (a child's or a tool's allowance) or a live run keeps the slot; the model hold stays held and
`quiescent_usage` still counts it as spend at its whole bound.

Rows are seeded in a migrated schema of this module's own, in the shape the kernel writes them (`budget.admit`'s
reservation, `children.admit_child`'s allocation); no model is called.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text

from agentogami.contracts import GuardViolation, Limits, RunScope, Scope
from agentogami.hosts.task_accounting import quiescent_usage
from agentogami.hosts.task_controls import TaskControls
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async

pytestmark = pytest.mark.postgres

SCOPE = Scope(client_id="c1", tenant_id="t1")
NOW = datetime(2026, 10, 19, 9, 0, tzinfo=timezone.utc)
BOUND = 40_000
SETTLED = 1_500


def _id(prefix):
    return f"{prefix}-{uuid4().hex[:12]}"


class Db:
    def __init__(self, schema: PgSchema):
        self.schema = schema

    def run(self, fn):
        async def go():
            engine = self.schema.engine()
            try:
                return await fn(engine)
            finally:
                await engine.dispose()
        return run_async(go())


@pytest.fixture(scope="module")
def db(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        async def migrate():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(migrate())
        yield Db(schema)


def _principal(subject):
    return {"client_id": "c1", "tenant_id": "t1", "subject_id": subject, "kind": "user", "scopes": []}


async def _seed_family(conn, subject, *, status, limit_reason=None, state="done"):
    """One admitted task start whose root run is `status`, with its root budget row (settled, nothing held yet); the task
    is in `state`."""
    task_id, run_id = _id("task"), _id("run")
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000)
    scope = RunScope(allowed_tools=frozenset({"search"}), limits=limits, depth=0, deadline=NOW + timedelta(days=1))
    live = status == "running"
    await conn.execute(insert(tasks).values(
        client_id="c1", tenant_id="t1", revision=0, task_id=task_id, owner_subject_id=subject,
        principal=_principal(subject), members=[], objective="Evaluate the build.", source_message={},
        constraints=[], done_criteria=[], state=state, scope_snapshot={}, spend_limit=10_000_000, max_runs=1,
        auto_resume=False, resume_cap=0, task_session_id=_id("session"), creation_key=_id("key"), fingerprint="f"))
    await conn.execute(insert(tables.runs).values(
        client_id="c1", tenant_id="t1", run_id=run_id, session_id=_id("session"), root_run_id=run_id,
        parent_run_id=None, status=status, limit_reason=limit_reason, spec_hash="spec-1", core_release="0.1.0",
        principal=_principal(subject), scope=scope.model_dump(mode="json"), deadline=NOW + timedelta(days=1),
        policy_revision=0, input="hello", result=None, active_time_s=0.0, active_since=NOW if live else None,
        cancel_requested=False, generation=1, lease_owner="worker-1" if live else None,
        lease_expires_at=NOW + timedelta(seconds=30) if live else None, revision=0, resume_requested=False,
        policy_denials=0))
    await conn.execute(insert(tables.budget_scopes).values(
        client_id="c1", tenant_id="t1", kind="root_run", key=run_id, period="run", currency="USD",
        allowance=10_000_000, settled=SETTLED, held=0, max_model_requests=40, max_tool_calls=80, model_requests=1,
        tool_calls=0))
    await conn.execute(insert(starts).values(
        client_id="c1", tenant_id="t1", task_id=task_id, seq=1, wake_key=_id("wake"), request_key=_id("request"),
        session_id=_id("session"), input="Evaluate.", principal=_principal(subject), fingerprint="f", task_revision=0,
        reason="initial", status="admitted", run_id=run_id))
    return task_id, run_id


async def _hold(conn, run_id, purpose, *, bound=BOUND):
    """An unsettled reservation of the run, as `budget.admit` (a model attempt) or `admit_child` (an allowance) writes it,
    and the root row holding its bound."""
    attempt_id = _id("attempt")
    key = {"kind": "root_run", "key": run_id, "period": "run"}
    await conn.execute(insert(tables.reservations).values(
        client_id="c1", tenant_id="t1", attempt_id=attempt_id, run_id=run_id, root_run_id=run_id, segment_id=_id("seg"),
        generation=1, purpose=purpose, role="main", model="m", currency="USD", bound=bound, held=bound, actual=None,
        scopes=[key], status="held"))
    await conn.execute(text("UPDATE budget_scopes SET held = held + :bound WHERE client_id = 'c1' AND kind = 'root_run' "
                            "AND key = :run AND period = 'run'"), {"bound": bound, "run": run_id})
    return attempt_id


async def _capacity(engine, subject, *, cap=1):
    """`TaskControls.capacity` for another task of the same person, with `cap` active tasks allowed."""
    controls = TaskControls(authority=None, clock=datetime.now, config=SimpleNamespace(
        max_active_tasks_per_principal=cap, max_task_runs_per_deployment=99))
    other = {"task_id": _id("task-other"), "tenant_id": "t1", "principal": _principal(subject)}
    async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
        await controls.capacity(uow, other)


def test_a_terminal_run_with_a_held_model_attempt_does_not_occupy_capacity(db):
    """The live bug: the family is terminal (`limit_reached`), its one model attempt is still `held` (unknown outcome),
    and the root row holds its bound. The slot is free, the hold is not released, and the hold still counts as spend."""
    subject = _id("u")

    async def go(engine):
        async with engine.begin() as conn:
            _, run_id = await _seed_family(conn, subject, status="limit_reached", limit_reason="budget")
            attempt_id = await _hold(conn, run_id, "main")
        await _capacity(engine, subject)  # another task of the person: raises "task principal capacity is full" if held
        async with engine.connect() as conn:
            reservation = (await conn.execute(select(tables.reservations).where(
                tables.reservations.c.attempt_id == attempt_id))).mappings().one()
            root = (await conn.execute(select(tables.budget_scopes).where(
                tables.budget_scopes.c.key == run_id, tables.budget_scopes.c.kind == "root_run"))).mappings().one()
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            usage = await quiescent_usage(uow, [{"run_id": run_id}], held_ok=True)
        return reservation, root, usage

    reservation, root, usage = db.run(go)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("held", BOUND, None)
    assert (root["settled"], root["held"]) == (SETTLED, BOUND)
    assert usage == SETTLED + BOUND


@pytest.mark.parametrize("purpose", ["child", "tool"])
def test_a_child_hold_or_a_live_run_still_occupies(db, purpose):
    """What still keeps a slot: an unsettled NON-model hold in a terminal family (a child's or a tool's allowance, which
    closes only at its durable end), and a run still live with its attempt in flight."""
    held_subject, live_subject = _id("u"), _id("u")

    async def go(engine):
        async with engine.begin() as conn:
            _, closed = await _seed_family(conn, held_subject, status="limit_reached", limit_reason="budget")
            await _hold(conn, closed, purpose)
            _, running = await _seed_family(conn, live_subject, status="running")
            await _hold(conn, running, "main")
        for subject in (held_subject, live_subject):
            with pytest.raises(GuardViolation, match="task principal capacity is full"):
                await _capacity(engine, subject)

    db.run(go)


async def _unknown_operation(conn, run_id, tool="test_scaffold", resource_key="exec:task:t"):
    """An operation of the run whose outcome is unknown (an EXECUTE cut mid-flight): I7 keeps it unresolved."""
    await conn.execute(insert(tables.operations).values(
        client_id="c1", tenant_id="t1", op_id=_id("op"), run_id=run_id, tool_call_id=_id("call"), tool=tool,
        tool_version="1", effect="execute", args={}, preconditions={}, description=tool, digest="d", status="unknown",
        generation=1, admitted_at=NOW, idempotency_key=_id("idem"), resource_key=resource_key))


@pytest.mark.parametrize("ended", ["completed", "cancelled"])
def test_p115_an_active_task_whose_run_ended_frees_its_place(db, ended):
    """P115 (G3 runs 11-12): the brain's turn made two sandbox tasks; each task's own run ended (completed; a Stop gives
    cancelled), and nothing moves a task out of `active` when its run ends (task state is never run state, L6). The two
    `active` tasks then filled max_active_tasks_per_principal=2 for good, and every case of every later self-test was
    refused "task principal capacity is full". The cap bounds the person's live task work (Hermes _tick_spawn_budget
    counts live work; brain-growth 4.1 "so a conversation always finds a slot"): a task whose every run has ended and
    quiesced holds no place, whatever its state says."""
    subject = _id("u")

    async def go(engine):
        async with engine.begin() as conn:
            for _ in range(2):
                await _seed_family(conn, subject, status=ended, state="active")
        await _capacity(engine, subject, cap=2)   # the self-test's task: raised "task principal capacity is full"

    db.run(go)


def test_p115_an_ended_run_with_an_unknown_operation_or_a_task_never_started_still_holds_its_place(db):
    """What still holds a place: a task whose run ended with an operation of unknown outcome (an in-flight sandbox call
    cut by the Stop: I7, never assumed ended), and an `active` task that has not started any run yet (its state is the
    only claim on the place, T04.46: the state tool must not bypass the cap)."""
    uncertain, unstarted = _id("u"), _id("u")

    async def go(engine):
        async with engine.begin() as conn:
            _, run_id = await _seed_family(conn, uncertain, status="cancelled", state="active")
            await _unknown_operation(conn, run_id)
            task_id, _ = await _seed_family(conn, unstarted, status="completed", state="active")
            await conn.execute(starts.delete().where(starts.c.task_id == task_id))
        for subject in (uncertain, unstarted):
            with pytest.raises(GuardViolation, match="task principal capacity is full"):
                await _capacity(engine, subject)

    db.run(go)


async def _seed_host_task(conn, subject, origin, approval_id, *, task_id=None, state="open"):
    """A host-made build task as hosts/self_test_task.py and hosts/improvement_task.py write it: its id is
    derived from the build approval, its source names that approval and its origin. `task_id` overrides the id (a forgery)."""
    from agentogami.hosts.improvement_task import improvement_task_id
    from agentogami.hosts.self_test_task import self_test_task_id
    derive = self_test_task_id if origin == "self-test" else improvement_task_id
    task_id = task_id or derive("c1", "t1", approval_id)
    await conn.execute(insert(tasks).values(
        client_id="c1", tenant_id="t1", revision=0, task_id=task_id, owner_subject_id=subject,
        principal=_principal(subject), members=[], objective="Self-test of the built agent",
        source_message={"run_id": _id("run"), "origin": origin, "approval_id": approval_id}, constraints=[],
        done_criteria=[], state=state, scope_snapshot={}, spend_limit=10_000_000, max_runs=3, auto_resume=False,
        resume_cap=0, task_session_id=_id("session"), creation_key=origin + ":" + approval_id, fingerprint="f"))
    return task_id


async def _held_by_the_person(conn, subject, count=2):
    """G3 run 14: the brain's own create_task sandbox tasks, each paused with its run ended `cancelled` and its
    run_in_sandbox call of unknown outcome. Each rightly holds a place (I7: never assumed ended)."""
    for _ in range(count):
        _, run_id = await _seed_family(conn, subject, status="cancelled", state="paused")
        await _unknown_operation(conn, run_id, tool="run_in_sandbox", resource_key=_id("exec:task"))


async def _check(engine, task, *, cap=2, deployment=99, new_claim=True):
    controls = TaskControls(authority=None, clock=datetime.now, config=SimpleNamespace(
        max_active_tasks_per_principal=cap, max_task_runs_per_deployment=deployment))
    async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
        row = (await uow.session.execute(select(tasks).where(tasks.c.task_id == task))).mappings().one()
        await controls.capacity(uow, dict(row), new_claim=new_claim)


@pytest.mark.parametrize("origin", ["self-test", "improvement"])
def test_g3_run14_a_build_task_is_not_refused_by_the_persons_full_task_cap(db, origin):
    """G3 run 14 (stack 2, build 4b18eff8): the person's two places were held by the brain's own sandbox tasks (unknown
    run_in_sandbox calls), so every case attempt of the build's self-test was refused "task principal capacity is
    full", the scanner gave up after 8 tries and the run was dead. The improvement task stayed `open` with no run and held
    nothing. A host-made build task (self-test, improvement) is authorized by the build card and bounded by its
    cap, its run count, the evaluation's own width and the deployment cap: the person's cap does not refuse it. The
    person's own next task is still refused."""
    subject, approval = _id("u"), _id("approval")

    async def go(engine):
        async with engine.begin() as conn:
            await _held_by_the_person(conn, subject)
            await _seed_host_task(conn, subject, "improvement", approval)
            build = await _seed_host_task(conn, subject, "self-test", approval)
            if origin == "improvement":
                build = await _seed_host_task(conn, subject, "improvement", approval + "-2")
            third, _ = await _seed_family(conn, subject, status="completed", state="active")
            await conn.execute(starts.delete().where(starts.c.task_id == third))
        await _check(engine, build)                 # raised "task principal capacity is full"
        await _check(engine, build, new_claim=False)  # the claim's admission rechecks the cap
        with pytest.raises(GuardViolation, match="task principal capacity is full"):
            await _check(engine, third)             # the person's own third task

    db.run(go)


def test_g3_run14_a_forged_build_task_and_the_deployment_cap_still_refuse(db):
    """The exemption is the host's alone: a task whose source says `self-test` but whose id is not the one derived from
    its approval is an ordinary task and is refused. A real self-test is still refused when the deployment is full."""
    subject, approval = _id("u"), _id("approval")

    async def go(engine):
        async with engine.begin() as conn:
            await _held_by_the_person(conn, subject)
            forged = await _seed_host_task(conn, subject, "self-test", approval, task_id=_id("task-forged"))
            build = await _seed_host_task(conn, subject, "self-test", _id("approval"))
        with pytest.raises(GuardViolation, match="task principal capacity is full"):
            await _check(engine, forged)
        with pytest.raises(GuardViolation, match="task deployment capacity is full"):
            await _check(engine, build, deployment=2)   # the person's two held claims fill a deployment of 2

    db.run(go)
