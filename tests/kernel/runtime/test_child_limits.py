"""04.61 durable allocations; real Postgres, explicit trusted authorization port."""
from dataclasses import dataclass

import pytest

from agentogami.contracts import (
    Cost, ReservationPurpose, RunFence, RunScope,
)
from agentogami.kernel.budget import Admitted
from agentogami.kernel.dispatch.prepare import prepare
from test_child_admission import CHILD, DECLARATION, parent_fixture

pytestmark = pytest.mark.postgres


@dataclass(frozen=True)
class AdmissionCeiling:
    scope: RunScope
    max_concurrent: int


async def limited_parent(engine, *, spend=2_000_000, max_concurrent=2):
    runtime, ports, deps, action, scope = await parent_fixture(engine)
    scope = deps.scope.narrow(
        tools=scope.allowed_tools, depth=scope.depth, deadline=scope.deadline,
        limits=deps.scope.limits.model_copy(update={"spend": spend}),
    )
    old = runtime._child_authorize

    async def authorize(uow, parent, deps, action, ref):
        await old(uow, parent, deps, action, ref)
        return AdmissionCeiling(scope, max_concurrent)

    runtime._child_authorize = authorize
    runtime._budget._fence = runtime.fence
    return runtime, ports, deps, action, scope


def test_child_scope_budget_deadline_depth(runtime_db):
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        assert await runtime.start_child(deps, action, CHILD, "public child task", scope) == child
        return deps.identity.run_id, child

    parent, child = runtime_db.run(go)
    rows = runtime_db.rows("budget_scopes", "kind='child_run' AND key=:c", {"c": child})
    assert len(rows) == 1, "child admission has no durable carved allowance"
    assert rows[0]["allowance"] == 2_000_000
    assert rows[0]["held"] == rows[0]["settled"] == 0
    [root] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:p", {"p": parent})
    assert root["held"] == 2_000_000 and root["settled"] == 0
    [allocation] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
    assert allocation["bound"] == allocation["held"] == 2_000_000
    assert allocation["actual"] is None and allocation["status"] == "held"
    assert len(runtime_db.rows("run_requests", "run_id=:c", {"c": child})) == 1
    assert [event["type"] for event in runtime_db.events(child)] == ["run.admitted"]


async def claimed_child(runtime, child):
    leases = await runtime.claim("child-limits-worker", 100)
    lease = next(each for each in leases if each.run_id == child)
    async with runtime._units(lease.scope) as uow:
        row = await uow.runs.get(child)
    return runtime._recovery_deps(row, lease.segment_id)


def test_child_allocation_receipt_preserves_admitting_parent_segment_identity(runtime_db):
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, spend=600)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        child_deps = await claimed_child(runtime, child)
        grand_scope = scope.narrow(depth=2, limits=scope.limits.model_copy(update={"spend": 300}))

        async def authorize(*args):
            return AdmissionCeiling(grand_scope, 2)

        runtime._child_authorize = authorize
        prepared = prepare(child_deps.identity, DECLARATION, tool_call_id="identity-grandchild",
            args={"spec_ref": CHILD.model_dump(mode="json"), "input": "grandchild task"})
        grand = await runtime.start_child(child_deps, action.model_copy(update={"prepared": prepared,
            "generation": child_deps.identity.generation, "idempotency_key": prepared.op_id}),
            CHILD, "grandchild task", grand_scope)
        return ((deps.identity, child), (child_deps.identity, grand))

    lineage = runtime_db.run(go)
    for parent, child in lineage:
        [receipt] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
        [segment] = runtime_db.rows("run_segments", "segment_id=:s", {"s": receipt["segment_id"]})
        run = runtime_db.run_row(parent.run_id)
        assert (receipt["run_id"], receipt["generation"], receipt["segment_id"]) == (
            segment["run_id"], segment["generation"], segment["segment_id"]), "allocation receipt mixes parent segment with child identity"
        assert (receipt["run_id"], receipt["generation"], receipt["segment_id"]) == (
            parent.run_id, parent.generation, parent.segment_id)
        assert receipt["root_run_id"] == parent.root_run_id
        assert (receipt["run_id"], receipt["generation"]) == (run["run_id"], run["generation"])
        assert receipt["actual"] is None and receipt["held"] in (300, 600)
    assert len(runtime_db.rows("reservations", "root_run_id=:r", {"r": lineage[0][0].root_run_id})) == 2

    async def close(engine):
        from sqlalchemy import update
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state import tables
        from runtime_harness import Ports, make_runtime

        runtime = make_runtime(engine, Ports())
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id.in_(
                [child for _, child in lineage])).values(status="completed"))
        # Both terminal statuses still leave a nested allocation receipt open.
        async with runtime._units(scope_of(lineage[0][0].principal)) as uow:
            assert not await runtime._budget.release_child(uow, lineage[0][1])
        for parent, child in reversed(lineage):
            async with runtime._units(scope_of(parent.principal)) as uow:
                assert await runtime._budget.release_child(uow, child)

    runtime_db.run(close)
    for parent, child in lineage:
        [receipt] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
        [event] = [event for event in runtime_db.events(parent.run_id)
            if event["attempt_id"] == receipt["attempt_id"]]
        assert (event["run_id"], event["segment_id"]) == (receipt["run_id"], receipt["segment_id"])
        assert event["type"] == "attempt.settled" and event["payload"]["actual"] == 0
        assert receipt["held"] == receipt["actual"] == 0 and receipt["status"] == "settled"
    [root] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": lineage[0][0].root_run_id})
    assert root["held"] == root["settled"] == 0


async def attempt(runtime, deps, name, bound, actual):
    from agentogami.kernel.policy import scope_of
    async with runtime._units(scope_of(deps.identity.principal)) as uow:
        result = await runtime._budget.admit(uow, name, runtime._budget.scope_keys(deps.identity),
            Cost(amount=bound, currency="USD"), ReservationPurpose.MAIN,
            fence=RunFence(run_id=deps.identity.run_id, generation=deps.identity.generation),
            segment_id=deps.identity.segment_id)
        assert isinstance(result, Admitted), result
    async with runtime._units(scope_of(deps.identity.principal)) as uow:
        await runtime._budget.settle(uow, name, None if actual is None else Cost(amount=actual, currency="USD"))


def test_child_limits_nested_actuals_charge_each_scope_once(runtime_db):
    async def go(engine):
        from agentogami.kernel.budget import PeriodAllowances
        runtime, _, deps, action, scope = await limited_parent(engine, spend=600)
        runtime._budget._allowances = PeriodAllowances(
            deployment_day=Cost(amount=10_000_000, currency="USD"),
            principal_day=Cost(amount=10_000_000, currency="USD"))
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        child_deps = await claimed_child(runtime, child)
        grand_scope = scope.narrow(depth=2, limits=scope.limits.model_copy(update={"spend": 300}))
        async def authorize(*args):
            return AdmissionCeiling(grand_scope, 2)
        runtime._child_authorize = authorize
        prepared = prepare(child_deps.identity, DECLARATION, tool_call_id="grandchild",
            args={"spec_ref": CHILD.model_dump(mode="json"), "input": "grandchild task"})
        grand_action = action.model_copy(update={"prepared": prepared,
            "generation": child_deps.identity.generation, "idempotency_key": prepared.op_id})
        grand = await runtime.start_child(child_deps, grand_action, CHILD, "grandchild task", grand_scope)
        grand_deps = await claimed_child(runtime, grand)
        await attempt(runtime, grand_deps, "grand-first", 100, 80)
        await attempt(runtime, child_deps, "child-own", 50, 40)
        return deps.identity.run_id, child, grand

    root, child, grand = runtime_db.run(go)
    rows = {r["key"]: r for r in runtime_db.rows("budget_scopes", "1=1", {})}
    assert (rows[root]["settled"], rows[root]["held"]) == (120, 480), "root double-counted child allowance and actual usage"
    assert (rows[child]["settled"], rows[child]["held"]) == (120, 220)
    assert (rows[grand]["settled"], rows[grand]["held"]) == (80, 0)
    assert rows[root]["model_requests"] == rows[child]["model_requests"] == 2
    assert rows[grand]["model_requests"] == 1
    for row in rows.values():
        if row["kind"] in {"deployment", "principal"}:
            assert (row["settled"], row["held"]) == (120, 0)
    [grand_attempt] = runtime_db.rows("reservations", "attempt_id='grand-first'", {})
    assert len(grand_attempt["scopes"]) == 5, "one reservation must cover every ancestor and daily scope"


def test_child_limits_tool_count_and_remaining_enforce_own_allowance(runtime_db):
    from agentogami.kernel.budget import Counted, Refused
    from agentogami.kernel.policy import scope_of
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, spend=600)
        scope = scope.narrow(limits=scope.limits.model_copy(update={"tool_calls": 1}))
        async def authorize(*args):
            return AdmissionCeiling(scope, 2)
        runtime._child_authorize = authorize
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            assert isinstance(await runtime._budget.count_tool_calls(uow, child, 1), Counted)
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            assert isinstance(await runtime._budget.count_tool_calls(uow, child, 1), Refused), "child bypassed its tool sublimit"
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            remaining = await runtime._budget.remaining(uow, child)
        assert remaining.cost_left.amount == 600
        assert remaining.tool_calls_left == 0
        return deps.identity.run_id, child
    root, child = runtime_db.run(go)
    rows = {r["key"]: r for r in runtime_db.rows("budget_scopes", "1=1", {})}
    assert rows[root]["tool_calls"] == rows[child]["tool_calls"] == 1


@pytest.mark.parametrize("state", ["running", "terminal", "unknown"])
def test_child_limits_release_requires_durable_quiescence(runtime_db, state):
    from sqlalchemy import update
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, spend=600)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        child_deps = await claimed_child(runtime, child)
        if state == "unknown":
            await attempt(runtime, child_deps, "child-unknown", 100, None)
        if state != "running":
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child)
                    .values(status="completed", lease_owner=None, lease_expires_at=None))
        release = getattr(runtime._budget, "release_child", None)
        assert callable(release), "durable child allowance cannot be closed after quiescence"
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            assert await release(uow, child) is (state == "terminal")
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            assert await release(uow, child) is (state == "terminal")
        return deps.identity.run_id, child
    root, child = runtime_db.run(go)
    [row] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": root})
    assert row["held"] == (0 if state == "terminal" else 600)
    [allocation] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
    assert allocation["status"] == ("settled" if state == "terminal" else "held")
    assert allocation["actual"] == (0 if state == "terminal" else None)
    closure = [e for e in runtime_db.events(root) if e["attempt_id"] == allocation["attempt_id"]]
    assert len(closure) == (1 if state == "terminal" else 0)
    assert all(event["segment_id"] == allocation["segment_id"] for event in closure)


@pytest.mark.parametrize("attack", ["missing", "changed_replay"])
def test_child_limits_require_immutable_scope_policy_even_on_replay(runtime_db, attack):
    from agentogami.contracts import GuardViolation
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine)
        if attack == "changed_replay":
            await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async def changed(*args):
            return None if attack == "missing" else AdmissionCeiling(
                scope.narrow(limits=scope.limits.model_copy(update={"spend": 1})), 1)
        runtime._child_authorize = changed
        with pytest.raises(GuardViolation, match="scope|configuration"):
            await runtime.start_child(deps, action, CHILD, "public child task", scope)
    runtime_db.run(go)


@pytest.mark.parametrize("cap", ["slot", "allowance"])
def test_child_limits_last_slot_and_allowance_are_durable(runtime_db, cap):
    import asyncio
    from agentogami.contracts import GuardViolation, LimitReached
    from runtime_harness import Ports, make_runtime, new_id, wait_until_one_waits_on_a_lock
    async def go(engine):
        runtime, ports, deps, action, scope = await limited_parent(engine,
            spend=3_000_000 if cap == "allowance" else 1_000_000,
            max_concurrent=2 if cap == "allowance" else 1)
        held, release = asyncio.Event(), asyncio.Event()
        async def gate():
            held.set()
            await asyncio.wait_for(release.wait(), 10)
        ports.emit.gate = gate
        first = asyncio.create_task(runtime.start_child(deps, action, CHILD, "public child task", scope))
        await asyncio.wait_for(held.wait(), 10)
        tag = new_id("child-limit-contender")
        second_engine = runtime_db.engine(tag)
        other = make_runtime(second_engine, Ports())
        other._child_authorize, other._run_spec_resolver = runtime._child_authorize, runtime._run_spec_resolver
        prepared = prepare(deps.identity, DECLARATION, tool_call_id="other-child",
            args={"spec_ref": CHILD.model_dump(mode="json"), "input": "public child task"})
        second_action = action.model_copy(update={"prepared": prepared, "idempotency_key": prepared.op_id})
        second = asyncio.create_task(other.start_child(deps, second_action, CHILD, "public child task", scope))
        try:
            await wait_until_one_waits_on_a_lock(engine, tag)
        finally:
            release.set()
        try:
            results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 10)
        finally:
            await second_engine.dispose()
        assert sum(isinstance(value, str) for value in results) == 1, "two children consumed the last durable capacity"
        assert isinstance(results[1], LimitReached if cap == "allowance" else GuardViolation)
        return deps.identity.run_id
    parent = runtime_db.run(go)
    assert len(runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})) == 1
    assert len(runtime_db.rows("reservations", "purpose='child' AND root_run_id=:p", {"p": parent})) == 1


@pytest.mark.parametrize("state", ["waiting_approval", "interrupted", "needs_reconciliation", "completed"])
def test_child_limits_waiting_and_unclosed_terminal_children_keep_slot(runtime_db, state):
    from sqlalchemy import update
    from agentogami.contracts import GuardViolation
    from agentogami.kernel.state import tables
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, max_concurrent=1)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child).values(status=state))
        prepared = prepare(deps.identity, DECLARATION, tool_call_id="another-child",
            args={"spec_ref": CHILD.model_dump(mode="json"), "input": "public child task"})
        with pytest.raises(GuardViolation, match="concurrency"):
            await runtime.start_child(deps, action.model_copy(update={"prepared": prepared,
                "idempotency_key": prepared.op_id}), CHILD, "public child task", scope)
    runtime_db.run(go)


@pytest.mark.parametrize("fault", ["rollback", "lost_reply"])
def test_child_limits_release_crash_never_strands_or_releases_twice(runtime_db, monkeypatch, fault):
    from sqlalchemy import select, update
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import SqlUnitOfWork, tables
    original, observed = SqlUnitOfWork.__aexit__, []
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, spend=600)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child).values(status="completed"))
        async def end(uow, kind, error, tb):
            closed = kind is None and not observed and (await uow.session.execute(select(tables.reservations.c.status)
                .where(tables.reservations.c.attempt_id == "child-allocation:" + child))).scalar_one() == "settled"
            if closed:
                observed.append(child)
                if fault == "rollback":
                    error = RuntimeError("allocation before commit")
                    await original(uow, type(error), error, None)
                    raise error
            result = await original(uow, kind, error, tb)
            if closed:
                raise StateUnavailable(commit_unknown=True)
            return result
        monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
        with pytest.raises(RuntimeError if fault == "rollback" else StateUnavailable):
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                assert await runtime._budget.release_child(uow, child)
        monkeypatch.setattr(SqlUnitOfWork, "__aexit__", original)
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            assert await runtime._budget.release_child(uow, child)
        return deps.identity.run_id, child
    root, child = runtime_db.run(go)
    [row] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": root})
    assert row["held"] == row["settled"] == 0
    assert len([e for e in runtime_db.events(root) if e["attempt_id"] == "child-allocation:" + child]) == 1
    assert observed == [child]


def test_child_limits_unknown_and_overrun_preserve_sibling_holds(runtime_db):
    from agentogami.kernel.policy import scope_of
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, spend=600)
        first = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        prepared = prepare(deps.identity, DECLARATION, tool_call_id="sibling",
            args={"spec_ref": CHILD.model_dump(mode="json"), "input": "public child task"})
        second = await runtime.start_child(deps, action.model_copy(update={"prepared": prepared,
            "idempotency_key": prepared.op_id}), CHILD, "public child task", scope)
        child_deps = await claimed_child(runtime, first)
        await attempt(runtime, child_deps, "unknown-then-overrun", 100, None)
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            unknown = await runtime._budget.settle(uow, "unknown-then-overrun", None)
            assert unknown.held.amount == 100 and unknown.actual is None
        # Truth exceeds the entire first allowance; sibling's 600 is untouched.
        for _ in range(2):
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                await runtime._budget.settle(uow, "unknown-then-overrun", Cost(amount=700, currency="USD"))
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            with pytest.raises(ValueError, match="quiescence"):
                await runtime._budget.settle(uow, "child-allocation:" + second, Cost(amount=0, currency="USD"))
        return deps.identity.run_id, first, second
    root, first, second = runtime_db.run(go)
    rows = {r["key"]: r for r in runtime_db.rows("budget_scopes", "1=1", {})}
    assert (rows[root]["held"], rows[root]["settled"]) == (600, 700)
    assert (rows[first]["held"], rows[first]["settled"]) == (0, 700)
    assert (rows[second]["held"], rows[second]["settled"]) == (0, 0)
    allocations = {r["attempt_id"]: r for r in runtime_db.rows("reservations", "purpose='child'", {})}
    assert allocations["child-allocation:" + first]["held"] == 0 and allocations["child-allocation:" + second]["held"] == 600
    assert len([e for e in runtime_db.events(first) if e["type"] == "budget.overrun"]) == 1


@pytest.mark.parametrize("blocker", ["descendant", "operation"])
def test_child_limits_terminal_status_does_not_prove_subtree_quiescence(runtime_db, blocker):
    from sqlalchemy import update
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    async def go(engine):
        runtime, ports, deps, action, scope = await limited_parent(engine, spend=600)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        child_deps = await claimed_child(runtime, child)
        if blocker == "operation":
            from test_child_dispatch import admitted_fixture
            await admitted_fixture(engine, (runtime, ports, child_deps, None, scope))
        else:
            grand_scope = scope.narrow(depth=2, limits=scope.limits.model_copy(update={"spend": 300}))
            async def authorize(*args):
                return AdmissionCeiling(grand_scope, 2)
            runtime._child_authorize = authorize
            prepared = prepare(child_deps.identity, DECLARATION, tool_call_id="live-grandchild",
                args={"spec_ref": CHILD.model_dump(mode="json"), "input": "public child task"})
            grand = await runtime.start_child(child_deps, action.model_copy(update={"prepared": prepared,
                "generation": child_deps.identity.generation, "idempotency_key": prepared.op_id}),
                CHILD, "public child task", grand_scope)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child)
                .values(status="completed", lease_owner=None, lease_expires_at=None))
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            assert not await runtime._budget.release_child(uow, child)
        if blocker == "descendant":
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == grand).values(status="completed"))
            # Still held until the nested allocation itself is durably closed.
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                assert not await runtime._budget.release_child(uow, child)
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                assert await runtime._budget.release_child(uow, grand)
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                assert await runtime._budget.release_child(uow, child)
        return deps.identity.run_id
    root = runtime_db.run(go)
    [row] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": root})
    assert row["held"] == (0 if blocker == "descendant" else 600)


def test_child_limits_durable_admission_time_never_renews_timeout(runtime_db):
    import asyncio
    from dataclasses import replace
    from datetime import timedelta
    from agentogami.capabilities.delegation.config import DelegationConfig
    from agentogami.hosts.delegation import _Child, _DelegationPolicy
    from agentogami.kernel.compose.composer import _tool_authority
    from runtime_harness import NOW, Ports, make_runtime
    from test_child_dispatch import admitted_fixture
    async def go(engine):
        runtime, deps, action, scope, _, _ = await admitted_fixture(engine)
        tool = DECLARATION.model_copy(update={"name": "search"})
        config = DelegationConfig(allowed_specs=(CHILD,), max_concurrent=1,
            sublimit=scope.limits.model_copy(update={"spend": 1_000_000}), timeout_s=20.0)
        policy = _DelegationPolicy(runtime._spec_ref, config, 1,
            (_Child(CHILD, scope.limits, 0, 3600.0, (tool,), (_tool_authority(tool),), frozenset()),),
            frozenset(), runtime._units)
        runtime._child_authorize = replace(runtime._child_authorize, scope_policy=policy)
        chosen = await policy.scope_for(deps, CHILD, action)
        assert chosen.deadline == NOW + timedelta(seconds=20)
        first, second = await asyncio.gather(*(
            runtime.start_child(deps, action, CHILD, "public child task", chosen) for _ in range(2)))
        assert first == second
        restarted = make_runtime(engine, Ports(), clock=lambda: NOW + timedelta(seconds=10))
        restarted._child_authorize, restarted._run_spec_resolver = runtime._child_authorize, runtime._run_spec_resolver
        after_restart = await policy.scope_for(deps, CHILD, action)
        assert after_restart == chosen, "restart gave the same logical delegate call a new timeout"
        assert await restarted.start_child(deps, action, CHILD, "public child task", after_restart) == first
        restarted._clock = lambda: NOW + timedelta(seconds=20)
        from agentogami.contracts import LimitReached
        with pytest.raises(LimitReached):
            await restarted.start_child(deps, action, CHILD, "public child task", after_restart)
        return deps.identity.run_id, first
    parent, child = runtime_db.run(go)
    [root] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:p", {"p": parent})
    assert root["held"] == 1_000_000
    assert len(runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})) == 1


@pytest.mark.parametrize("kind", ["allocation", "attempt"])
def test_child_limits_fixed_reserve_and_child_bound_refuse_new_spend(runtime_db, kind):
    from agentogami.contracts import LimitReached, LimitReason
    from agentogami.kernel.budget import Refused
    from agentogami.kernel.policy import scope_of
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, spend=4_500_001 if kind == "allocation" else 600)
        if kind == "allocation":
            with pytest.raises(LimitReached):
                await runtime.start_child(deps, action, CHILD, "public child task", scope)
        else:
            child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
            child_deps = await claimed_child(runtime, child)
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                refused = await runtime._budget.admit(uow, "would-cross-child", runtime._budget.scope_keys(child_deps.identity),
                    Cost(amount=601, currency="USD"), ReservationPurpose.MAIN,
                    fence=RunFence(run_id=child, generation=child_deps.identity.generation), segment_id=child_deps.identity.segment_id)
                assert refused == Refused(LimitReason.BUDGET)
        return deps.identity.run_id
    root = runtime_db.run(go)
    assert runtime_db.rows("reservations", "attempt_id='would-cross-child'", {}) == []
    [row] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": root})
    assert row["held"] == (0 if kind == "allocation" else 600)


@pytest.mark.parametrize("first_kind", ["own_attempt", "grandchild"])
def test_child_limits_own_attempt_competes_with_nested_allocation(runtime_db, first_kind):
    import asyncio
    from agentogami.contracts import LimitReached, LimitReason
    from agentogami.kernel.budget import Refused
    from agentogami.kernel.policy import scope_of
    from runtime_harness import Ports, make_runtime, new_id, wait_until_one_waits_on_a_lock
    async def go(engine):
        runtime, ports, deps, action, scope = await limited_parent(engine, spend=600)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        child_deps = await claimed_child(runtime, child)
        grand_scope = scope.narrow(depth=2, limits=scope.limits.model_copy(update={"spend": 300}))
        async def authorize(*args):
            return AdmissionCeiling(grand_scope, 2)
        runtime._child_authorize = authorize
        prepared = prepare(child_deps.identity, DECLARATION, tool_call_id="competing-grandchild",
            args={"spec_ref": CHILD.model_dump(mode="json"), "input": "grandchild task"})
        grand_action = action.model_copy(update={"prepared": prepared,
            "generation": child_deps.identity.generation, "idempotency_key": prepared.op_id})
        held, release = asyncio.Event(), asyncio.Event()
        async def gate():
            held.set()
            await asyncio.wait_for(release.wait(), 10)
        ports.emit.gate = gate
        tag = new_id("own-versus-nested")
        second_engine = runtime_db.engine(tag)
        other = make_runtime(second_engine, Ports())
        other._budget._fence = other.fence
        other._child_authorize, other._run_spec_resolver = runtime._child_authorize, runtime._run_spec_resolver
        async def own(which):
            async with which._units(scope_of(deps.identity.principal)) as uow:
                return await which._budget.admit(uow, "competing-own", which._budget.scope_keys(child_deps.identity),
                    Cost(amount=400, currency="USD"), ReservationPurpose.MAIN,
                    fence=RunFence(run_id=child, generation=child_deps.identity.generation), segment_id=child_deps.identity.segment_id)
        async def grand(which):
            return await which.start_child(child_deps, grand_action, CHILD, "grandchild task", grand_scope)
        first_fn, second_fn = (own, grand) if first_kind == "own_attempt" else (grand, own)
        first = asyncio.create_task(first_fn(runtime))
        await asyncio.wait_for(held.wait(), 10)
        second = asyncio.create_task(second_fn(other))
        try:
            await wait_until_one_waits_on_a_lock(engine, tag)
        finally:
            release.set()
        try:
            results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 10)
        finally:
            await second_engine.dispose()
        assert isinstance(results[0], Admitted if first_kind == "own_attempt" else str)
        if first_kind == "own_attempt":
            assert isinstance(results[1], LimitReached)
        else:
            assert results[1] == Refused(LimitReason.BUDGET)
        return deps.identity.run_id, child
    root, child = runtime_db.run(go)
    rows = {r["key"]: r for r in runtime_db.rows("budget_scopes", "1=1", {})}
    assert rows[root]["held"] == 600, "nested spending reserved fresh root capacity"
    assert rows[child]["held"] == (400 if first_kind == "own_attempt" else 300)


def test_child_limits_release_waits_for_actual_settlement_commit(runtime_db):
    import asyncio
    from sqlalchemy import update
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
    from runtime_harness import new_id, wait_until_one_waits_on_a_lock
    async def go(engine):
        runtime, ports, deps, action, scope = await limited_parent(engine, spend=600)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        await attempt(runtime, await claimed_child(runtime, child), "pending-final-usage", 100, None)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child).values(status="completed"))
        held, release = asyncio.Event(), asyncio.Event()
        async def gate():
            held.set()
            await asyncio.wait_for(release.wait(), 10)
        ports.emit.gate = gate
        async def settle():
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                await runtime._budget.settle(uow, "pending-final-usage", Cost(amount=80, currency="USD"))
        tag = new_id("allocation-close")
        second_engine = runtime_db.engine(tag)
        async def close():
            async with SqlUnitOfWorkFactory(second_engine)(scope_of(deps.identity.principal)) as uow:
                return await runtime._budget.release_child(uow, child)
        first = asyncio.create_task(settle())
        await asyncio.wait_for(held.wait(), 10)
        second = asyncio.create_task(close())
        try:
            await wait_until_one_waits_on_a_lock(engine, tag)
        finally:
            release.set()
        try:
            results = await asyncio.wait_for(asyncio.gather(first, second), 10)
        finally:
            await second_engine.dispose()
        assert results == [None, True]
        return deps.identity.run_id, child
    root, child = runtime_db.run(go)
    rows = {r["key"]: r for r in runtime_db.rows("budget_scopes", "1=1", {})}
    assert (rows[root]["held"], rows[root]["settled"]) == (0, 80)
    assert (rows[child]["held"], rows[child]["settled"]) == (0, 80)
    receipts = runtime_db.rows("reservations", "root_run_id=:r", {"r": root})
    assert all(row["status"] == "settled" and row["held"] == 0 for row in receipts)
    assert sum(row["actual"] for row in receipts) == 80
