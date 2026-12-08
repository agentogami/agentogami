"""04.60 durable child admission; explicit trusted ports, production stays disabled."""
from __future__ import annotations

import pytest
import asyncio
from datetime import timedelta
from sqlalchemy import select, update

from agentogami.contracts import (
    AuthorizedAction, ApprovalNever, EffectClass, GuardViolation, RunDeps,
    RunIdentity, RunScope, SpecRef, ToolSpec, Conflict, StateUnavailable, LimitReached,
    Cancelled, StaleGeneration, NotFound,
)
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.budget.children import ChildAdmission
from agentogami.kernel.dispatch.prepare import prepare
from agentogami.kernel.runtime.stop import RunStop
from pydantic import BaseModel, ValidationError
from runtime_harness import Ports, make_runtime, new_id, principal

pytestmark = pytest.mark.postgres


class ChildArgs(BaseModel):
    spec_ref: SpecRef
    input: str


DECLARATION = ToolSpec(name="delegate", version="1", input_model=ChildArgs,
    effect=EffectClass.READ, scopes=frozenset(), approval=ApprovalNever())
CHILD = SpecRef(client_id="c1", name="researcher", version="2", spec_hash="child-hash")


async def parent_fixture(engine):
    ports = Ports()
    runtime = make_runtime(engine, ports)
    who = principal(new_id("owner"), tenant_id=new_id("tenant"))
    parent_id = await runtime.start(who, new_id("session"), "private parent history", new_id("request"))
    leases = await runtime.claim("child-test", 100)
    lease = next(each for each in leases if each.run_id == parent_id)
    async with runtime._units(lease.scope) as uow:
        parent = await uow.runs.get(parent_id)
    deps = RunDeps(identity=RunIdentity(principal=who, acting_as=None, session_id=parent.session_id,
        run_id=parent_id, segment_id=lease.segment_id, root_run_id=parent_id, parent_run_id=None,
        policy_revision=parent.policy_revision, generation=lease.generation), scope=parent.scope, stop=RunStop())
    scope = RunScope(allowed_tools=frozenset(), limits=parent.scope.limits.model_copy(update={"spend": 4_000_000}),
        depth=1, deadline=parent.deadline)
    prepared = prepare(deps.identity, DECLARATION, tool_call_id="child-call",
        args={"spec_ref": CHILD.model_dump(mode="json"), "input": "public child task"})
    action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
        idempotency_key=prepared.op_id, generation=lease.generation)

    async def authorize(uow, parent, deps, action, ref):
        # Trusted fixture port; the real dispatch binding is exercised separately.
        if ref != CHILD:
            raise GuardViolation("child spec is not allowed")
        return ChildAdmission(scope, 100)

    async def resolve(uow, client_id, spec_hash):
        if (client_id, spec_hash) == (CHILD.client_id, CHILD.spec_hash):
            return CHILD
        raise GuardViolation("unknown child snapshot")

    runtime._child_authorize = authorize
    runtime._run_spec_resolver = resolve
    return runtime, ports, deps, action, scope


@pytest.mark.parametrize("allowed", [True, False])
def test_delegate_starts_child_with_parent_and_root(runtime_db, allowed):
    async def go(engine):
        runtime, ports, deps, action, scope = await parent_fixture(engine)
        start = getattr(runtime, "start_child", None)
        assert callable(start), "runtime has no durable child admission"
        ref = CHILD if allowed else SpecRef(client_id="c1", name="denied", version="1", spec_hash="denied")
        if not allowed:
            with pytest.raises(GuardViolation):
                await start(deps, action, ref, "public child task", scope)
            return deps.identity.run_id, None
        child_id = await start(deps, action, ref, "public child task", scope)
        assert len(ports.root_scope.calls) == 1, "a child must never get a fresh root allowance"
        return deps.identity.run_id, child_id

    parent_id, child_id = runtime_db.run(go)
    children = runtime_db.rows("runs", "parent_run_id=:p", {"p": parent_id})
    if not allowed:
        assert children == []
        assert len(runtime_db.rows("run_requests", "run_id=:p", {"p": parent_id})) == 1
        return
    [child] = children
    parent = runtime_db.run_row(parent_id)
    assert child["run_id"] == child_id and child["root_run_id"] == parent_id
    assert child["session_id"] != parent["session_id"]
    assert child["principal"] == parent["principal"]
    assert child["input"] == "public child task" and child["spec_hash"] == CHILD.spec_hash
    assert child["scope"]["depth"] == 1 and child["scope"]["allowed_tools"] == []
    assert child["status"] == "admitted" and child["generation"] == 0
    assert runtime_db.rows("messages", "run_id=:r", {"r": child_id}) == []
    assert runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": child_id}) == []
    assert len(runtime_db.rows("run_requests", "run_id=:r", {"r": child_id})) == 1
    assert [e["type"] for e in runtime_db.events(child_id)] == ["run.admitted"]


@pytest.mark.parametrize("refuse", [True, False])
def test_child_new_work_guard_follows_authority_and_preserves_replay(runtime_db, refuse):
    """46/62: task stop intent fences new allocation, never committed replay."""
    checked = []
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        authorize = runtime._child_authorize
        authorized = False
        async def observe_authority(*args):
            nonlocal authorized
            admission = await authorize(*args)
            authorized = True
            return admission
        runtime._child_authorize = observe_authority
        async def guard(uow, parent):
            assert authorized, "host barrier must follow current child authority"
            assert parent.run_id == deps.identity.run_id
            # The new child row is already locked in this transaction; the cap
            # barrier must precede allocation locks and never acquire a run lock.
            children = (await uow.session.execute(select(tables.runs.c.run_id)
                .where(tables.runs.c.parent_run_id == parent.run_id))).scalars().all()
            assert len(children) == 1
            receipts = (await uow.session.execute(select(tables.reservations.c.attempt_id)
                .where(tables.reservations.c.run_id == parent.run_id))).all()
            assert receipts == [], "allocation was written before the host barrier"
            checked.append(parent.run_id)
            if refuse:
                raise Cancelled()
        runtime._budget._admission_guard = guard
        if refuse:
            with pytest.raises(Cancelled):
                await runtime.start_child(deps, action, CHILD, "public child task", scope)
            return deps.identity.run_id, None
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async def stopped(uow, run):
            raise AssertionError("committed replay is observation, not new work")
        runtime._budget._admission_guard = stopped
        assert await runtime.start_child(deps, action, CHILD, "public child task", scope) == child
        return deps.identity.run_id, child
    parent, child = runtime_db.run(go)
    assert checked == [parent]
    children = runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})
    receipts = runtime_db.rows("reservations", "run_id=:p", {"p": parent})
    if refuse:
        assert children == receipts == []
        assert len(runtime_db.rows("run_requests", "run_id=:p", {"p": parent})) == 1
    else:
        assert [row["run_id"] for row in children] == [child]
        assert len(receipts) == 1


@pytest.mark.parametrize("attack", ["input", "active_time"])
def test_child_admission_refuses_changed_input_and_exhausted_parent(runtime_db, attack):
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        value = "substituted task" if attack == "input" else "public child task"
        if attack == "active_time":
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == deps.identity.run_id)
                    .values(active_time_s=scope.limits.active_time_s))
        with pytest.raises(GuardViolation if attack == "input" else LimitReached):
            await runtime.start_child(deps, action, CHILD, value, scope)
        return deps.identity.run_id
    parent = runtime_db.run(go)
    assert runtime_db.rows("runs", "parent_run_id=:p", {"p": parent}) == []


def test_child_call_concurrent_reservation_replays_one_child(runtime_db):
    async def go(engine):
        runtime, ports, deps, action, scope = await parent_fixture(engine)
        holding, release = asyncio.Event(), asyncio.Event()
        async def gate():
            holding.set()
            await asyncio.wait_for(release.wait(), 10)
        ports.emit.gate = gate
        first = asyncio.create_task(runtime.start_child(deps, action, CHILD, "public child task", scope))
        await asyncio.wait_for(holding.wait(), 10)
        # Observe the second writer waiting on the reservation, not a scheduler sleep.
        from runtime_harness import wait_until_one_waits_on_a_lock
        tag = new_id("child-contender")
        contender_engine = runtime_db.engine(tag)
        other = make_runtime(contender_engine, Ports())
        other._child_authorize, other._run_spec_resolver = runtime._child_authorize, runtime._run_spec_resolver
        second = asyncio.create_task(other.start_child(deps, action, CHILD, "public child task", scope))
        try:
            await wait_until_one_waits_on_a_lock(engine, tag)
        finally:
            release.set()
        try:
            a, b = await asyncio.wait_for(asyncio.gather(first, second), 10)
        finally:
            await contender_engine.dispose()
        assert a == b
        return deps.identity.run_id, a
    parent, child = runtime_db.run(go)
    assert len(runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})) == 1
    assert len(runtime_db.events(child)) == 1


@pytest.mark.parametrize("changed", ["scope", "input", "spec", "action"])
def test_child_call_binding_cannot_change(runtime_db, changed):
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        value, ref = "public child task", CHILD
        if changed == "scope":
            scope = RunScope(**{**scope.model_dump(), "deadline": scope.deadline - timedelta(seconds=1)})
        elif changed == "input":
            value = "different input"
        elif changed == "spec":
            ref = SpecRef(**{**CHILD.model_dump(), "version": "3"})
        else:
            action = action.model_copy(update={"prepared": action.prepared.model_copy(update={"description": "different source"})})
        with pytest.raises((Conflict, GuardViolation)):
            await runtime.start_child(deps, action, ref, value, scope)
        return deps.identity.run_id, child
    parent, child = runtime_db.run(go)
    assert [r["run_id"] for r in runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})] == [child]


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_child_admission_commit_fault_is_atomic(runtime_db, monkeypatch, fault):
    original = SqlUnitOfWork.__aexit__
    observed = []
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        async def end(uow, kind, error, tb):
            child = None
            if kind is None and not observed:
                child = (await uow.session.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.parent_run_id == deps.identity.run_id))).scalar_one_or_none()
            if child:
                observed.append(child)
                if fault == "rollback":
                    error = RuntimeError("child before COMMIT")
                    await original(uow, type(error), error, None)
                    raise error
            result = await original(uow, kind, error, tb)
            if child:
                raise StateUnavailable(commit_unknown=True)
            return result
        monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
        with pytest.raises(RuntimeError if fault == "rollback" else StateUnavailable) as caught:
            await runtime.start_child(deps, action, CHILD, "public child task", scope)
        if fault == "lost_ack":
            assert caught.value.commit_unknown
        assert len(observed) == 1, "an uncertain transaction must never retry itself"
        return deps.identity.run_id
    parent = runtime_db.run(go)
    child = observed[0]
    count = 0 if fault == "rollback" else 1
    assert len(runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})) == count
    assert len(runtime_db.rows("run_requests", "run_id=:c", {"c": child})) == count
    assert len(runtime_db.events(child)) == count
    assert len(runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})) == count
    assert len(runtime_db.rows("budget_scopes", "kind='child_run' AND key=:c", {"c": child})) == count
    [root] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:p", {"p": parent})
    assert root["held"] == count * 4_000_000


def test_child_restart_replays_committed_binding_after_generation_change(runtime_db):
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == deps.identity.run_id)
                .values(generation=deps.identity.generation + 1))
        new = make_runtime(engine, Ports())
        new._child_authorize, new._run_spec_resolver = runtime._child_authorize, runtime._run_spec_resolver
        fresh = deps.model_copy(update={"identity": deps.identity.model_copy(update={
            "generation": deps.identity.generation + 1, "segment_id": "after-restart"})})
        action = action.model_copy(update={"generation": fresh.identity.generation})
        assert await new.start_child(fresh, action, CHILD, "public child task", scope) == child
        return child
    child = runtime_db.run(go)
    assert len(runtime_db.events(child)) == 1


@pytest.mark.parametrize("attack", ["stale", "cancel", "expired", "awaited_expiry", "foreign_tenant",
    "foreign_subject", "root", "policy_revision", "scope", "depth", "deadline", "default_disabled"])
def test_child_parent_liveness_and_scope_rechecked(runtime_db, attack):
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        parent_id = deps.identity.run_id
        if attack in {"stale", "cancel", "expired"}:
            values = {"stale": {"generation": deps.identity.generation + 1},
                "cancel": {"cancel_requested": True}, "expired": {"lease_expires_at": scope.deadline + timedelta(seconds=1)}}[attack]
            if attack == "expired":
                runtime._clock = lambda: scope.deadline
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == parent_id).values(**values))
        elif attack == "awaited_expiry":
            async def expires(*args):
                runtime._clock = lambda: scope.deadline
                return ChildAdmission(scope, 100)
            runtime._child_authorize = expires
        elif attack.startswith("foreign_"):
            field = "tenant_id" if attack == "foreign_tenant" else "subject_id"
            identity = deps.identity.model_copy(update={"principal": deps.identity.principal.model_copy(update={field: "foreign"})})
            deps = deps.model_copy(update={"identity": identity})
        elif attack in {"root", "policy_revision"}:
            field, value = ("root_run_id", "foreign-root") if attack == "root" else ("policy_revision", 999)
            deps = deps.model_copy(update={"identity": deps.identity.model_copy(update={field: value})})
        elif attack in {"scope", "depth", "deadline"}:
            values = {"scope": {"allowed_tools": {"forbidden"}}, "depth": {"depth": 2},
                "deadline": {"deadline": scope.deadline + timedelta(seconds=1)}}[attack]
            scope = RunScope(**{**scope.model_dump(), **values})
        else:
            runtime._child_authorize = None
        from agentogami.contracts import AuthorityWidening
        with pytest.raises((GuardViolation, StaleGeneration, Cancelled, LimitReached, NotFound, AuthorityWidening)):
            await runtime.start_child(deps, action, CHILD, "public child task", scope)
        return parent_id
    parent = runtime_db.run(go)
    assert runtime_db.rows("runs", "parent_run_id=:p", {"p": parent}) == []


@pytest.mark.parametrize("field", ["input", "tenant_id", "deadline", "policy_revision", "session_id"])
def test_child_replay_refuses_corrupted_child_binding(runtime_db, field):
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        value = {"input": "corrupted", "tenant_id": "another-tenant",
            "deadline": scope.deadline - timedelta(seconds=1), "policy_revision": 999,
            "session_id": "substituted-session"}[field]
        async with engine.begin() as conn:
            # Keep deliberately invalid rows out of the shared fixture's worker scan.
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child)
                .values(status="failed", **{field: value}))
        with pytest.raises((GuardViolation, NotFound, ValidationError)):
            await runtime.start_child(deps, action, CHILD, "public child task", scope)
    runtime_db.run(go)
