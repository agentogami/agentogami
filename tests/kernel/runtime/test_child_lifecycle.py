"""04.62 / design 10.4: governed child outcome, wait and tree cancellation."""
import asyncio

import httpx
import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec
from agentogami.kernel.budget.children import ChildAdmission
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, delegate_binding
from agentogami.kernel.state import tables
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import Authority

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("effect", ["read", "unknown_write"])
def test_tree_cancellation_s6(runtime_db, monkeypatch, effect):
    """Actual parent delegate and child SDK read; cancellation owns both runs."""
    ref = None
    created = allow_return = entered = write_return = None
    children = []
    async def parent_turn(sent):
        return Turn(calls=(Call("delegate", {"spec_ref": ref.model_dump(mode="json"),
            "input": "child task only"}, id="s6-child"),))
    tool_name = "probe.look" if effect == "read" else "probe.write"
    child_spec = spec()
    if effect == "unknown_write":
        import ask_probe_tools
        from agentogami.contracts import ApprovalNever, ToolCost, ToolOutcome, OutcomeKind
        from agentogami.testing.reference.writes import DESTINATION
        from test_dispatch_admission import write_fixture
        async def unknown_write(action, context):
            if DESTINATION.get() is not None:
                await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
                return ToolOutcome.success(receipt={"written": True}, model_result="written")
            entered.set()
            await write_return.wait()
            return ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None, model_result="outcome unknown",
                artifact_refs=(), usage=None)
        declaration = ask_probe_tools.write.spec.model_copy(update={"approval": ApprovalNever(), "cost": ToolCost(per_call=19)})
        monkeypatch.setattr(ask_probe_tools, "write", ask_probe_tools.write.model_copy(update={
            "spec": declaration, "fn": unknown_write,
            "fixtures": (write_fixture(declaration, unknown_write, {"key": "0"}, "probe:0", {"key": "0"}),)}))
        child_spec = spec(tools=("ask_probe_tools",), profile="act")
    rig = Rig(runtime_db, [parent_turn, Turn(calls=(Call(tool_name, {"key": "child-call"}),))],
        allowed_tools=frozenset({"delegate", tool_name}), agent=spec(),
        scopes=frozenset({"tools.write"}) if effect == "unknown_write" else frozenset({"tools.read"}))
    authority = Authority(rig)
    async def blocked_read(prepared):
        entered.set()
        await asyncio.Event().wait()
    rig.probe.on_look = blocked_read

    async def go(engine):
        nonlocal ref, created, allow_return, entered, write_return
        created, allow_return, entered, write_return = (asyncio.Event() for _ in range(4))
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, authority=authority)
            runtime._run_spec_resolver = resolve_run_spec
            composer = runtime._assembler
            raw = child_spec.model_dump(mode="json")
            raw.update(name="s6-child", version="2.0.0")
            ref = await composer.register(AgentSpec.model_validate(raw))
            if effect == "unknown_write":
                # This child cannot delegate. Assemble its exact ACT snapshot
                # through all normal fixture gates before binding the parent's
                # explicit test-only native delegate. No production guard bypass.
                built_child = await composer.assemble(ref)
                class PinnedAssemblies:
                    async def assemble(self, requested):
                        return built_child if requested == ref else await composer.assemble(requested)
                runtime._assembler = PinnedAssemblies()
            async def lookup(key):
                return await runtime._lookup_child(rig.client_id, key)
            async def starter(*args):
                child = await runtime.start_child(*args)
                children.append(child)
                created.set()
                await allow_return.wait()  # pause the real admitted body, not its transaction
                return child
            def factory():
                def scope_for(deps, ref, action):
                    return deps.scope.narrow(tools={tool_name}, depth=deps.scope.depth + 1,
                        limits=deps.scope.limits.model_copy(update={"spend": deps.scope.limits.spend * 8 // 10}))
                async def policy(uow, parent, deps, action, ref):
                    return ChildAdmission(scope_for(deps, ref, action), 2)
                declaration, tool = delegate_binding(starter=starter, lookup=lookup, child_scope=scope_for,
                    waiter=runtime._wait_child)
                runtime._child_authorize = ChildAdmissionAuthorization(declaration, authority,
                    allowed_specs=(ref,), max_depth=1, scope_policy=policy)
                return declaration, tool
            composer._delegate = factory  # explicit test assembly; production remains disabled
            parent = await runtime.start(rig.principal(), rig.session_id, "parent task", "s6-parent")
            [parent_lease] = await runtime.claim("s6-parent-worker", 1)
            parent_task = asyncio.create_task(runtime.execute(parent_lease))
            child_task = None
            try:
                creation = asyncio.create_task(created.wait())
                done, _ = await asyncio.wait((creation, parent_task), timeout=10, return_when=asyncio.FIRST_COMPLETED)
                if parent_task in done:
                    await parent_task
                    raise AssertionError("parent ended before admitting its child")
                assert creation in done, "parent did not admit child"
                [child_lease] = await runtime.claim("s6-child-worker", 1)
                assert child_lease.run_id == children[0]
                child_task = asyncio.create_task(runtime.execute(child_lease))
                await asyncio.wait_for(entered.wait(), 10)
                await runtime.cancel(parent, rig.principal())
                allow_return.set()
                results = await asyncio.wait_for(asyncio.gather(parent_task, child_task, return_exceptions=True), 10)
                assert all(isinstance(result, asyncio.CancelledError) for result in results)
                if effect == "unknown_write":
                    write_return.set()
                    async def unknown_saved():
                        while True:
                            async with runtime._units(parent_lease.scope) as uow:
                                statuses = (await uow.session.execute(select(tables.operations.c.status).where(
                                    tables.operations.c.run_id == children[0]))).scalars().all()
                            if statuses == ["unknown"]:
                                return
                            await asyncio.sleep(.02)
                    await asyncio.wait_for(unknown_saved(), 5)
                await runtime.cancel(parent, rig.principal())
                async with runtime._units(parent_lease.scope) as uow:
                    saved = (await uow.session.execute(select(tables.runs.c.status, tables.runs.c.cancel_requested)
                        .where(tables.runs.c.run_id.in_((parent, children[0]))))).all()
                assert saved == [("cancelled", True), ("cancelled", True)]
            finally:
                allow_return.set()
                write_return.set()
                for task in (parent_task, child_task):
                    if task is not None and not task.done():
                        task.cancel()
                await asyncio.gather(*(task for task in (parent_task, child_task) if task is not None), return_exceptions=True)
            return parent, children[0]
    parent, child = runtime_db.run(go)
    assert len(rig.census.requests) == 2, "cancelled child or parent requested another model turn"
    for run in (parent, child):
        assert len([event for event in runtime_db.events(run) if event["type"] == "run.cancelled"]) == 1
    [allocation] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
    if effect == "read":
        assert allocation["status"] == "settled" and allocation["held"] == 0, "cancelled quiescent child stranded its allowance"
    else:
        assert allocation["status"] == "held", "cancel released uncertain child capacity"
        [operation] = runtime_db.rows("operations", "run_id=:c", {"c": child})
        assert operation["status"] == "unknown" and operation["receipt"]["destination"] is None
        [attempt] = runtime_db.rows("reservations", "run_id=:c AND purpose='tool'", {"c": child})
        assert attempt["held"] == 19 and attempt["actual"] is None and attempt["status"] != "settled"


@pytest.mark.parametrize("first", ["cancel", "spawn"])
def test_child_lifecycle_spawn_cancel_serializes_before_tree_census(runtime_db, first):
    from agentogami.contracts import Cancelled
    from test_child_admission import CHILD, parent_fixture

    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        entered, proceed = asyncio.Event(), asyncio.Event()
        original = runtime._tree if first == "cancel" else runtime._reserve
        async def pause(*args):
            result = await original(*args)
            entered.set()
            await proceed.wait()
            return result
        if first == "cancel":
            runtime._tree = pause
        else:
            runtime._reserve = pause
        def spawn():
            return runtime.start_child(deps, action, CHILD, "public child task", scope)
        def cancel():
            return runtime.cancel(deps.identity.run_id, deps.identity.principal)
        leading = asyncio.create_task(cancel() if first == "cancel" else spawn())
        await asyncio.wait_for(entered.wait(), 5)
        trailing = asyncio.create_task(spawn() if first == "cancel" else cancel())
        try:
            await asyncio.sleep(.1)
            assert not trailing.done(), "spawn/cancel passed the root barrier while its peer owned the tree"
        finally:
            proceed.set()
            results = await asyncio.wait_for(asyncio.gather(leading, trailing, return_exceptions=True), 5)
        if first == "cancel":
            assert results[0] is None and isinstance(results[1], Cancelled)
        else:
            assert isinstance(results[0], str) and results[1] is None
        return deps.identity.run_id
    root = runtime_db.run(go)
    assert all(row["cancel_requested"] for row in runtime_db.rows("runs", "root_run_id=:r", {"r": root}))


def test_child_lifecycle_scanner_releases_after_terminal_commit_crash(runtime_db):
    from sqlalchemy import update
    from agentogami.hosts.scanner import Scanner
    from test_child_limits import limited_parent
    from test_child_admission import CHILD
    from runtime_harness import Ports, make_runtime

    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        # Process dies after the terminal commit and before its post-commit close.
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child).values(status="cancelled"))
        restarted = make_runtime(engine, Ports())
        await Scanner(restarted).scan_once()
        await Scanner(restarted).scan_once()
        return child, deps.identity.run_id
    child, parent = runtime_db.run(go)
    [receipt] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
    assert receipt["status"] == "settled" and receipt["held"] == 0, "scanner stranded a terminal allocation after restart"
    assert len([e for e in runtime_db.events(parent) if e["attempt_id"] == receipt["attempt_id"]]) == 1


@pytest.mark.parametrize("ending", ["complete", "nested", "cancel", "shutdown", "lease_loss", "timeout", "timeout_retry", "routed-complete", "routed-nested"])
def test_child_lifecycle_native_mixed_batch_hands_one_slot_back_before_parent_work(runtime_db, monkeypatch, ending):
    from agentogami.hosts.worker import Worker
    from agentogami.contracts import RunStatus
    routed = ending.startswith("routed-")
    ending = ending.removeprefix("routed-")
    ref = None
    entered = finish = None
    trace, children, failures = [], [], []
    worker = None
    timed = ending.startswith("timeout")
    if ending == "timeout_retry":
        from pydantic_ai import ModelRetry
        from pydantic_ai.capabilities import AbstractCapability
        from agentogami.contracts import CapabilityParts
        from agentogami.kernel.compose import Composer
        from compose_harness import EXAMPLE
        from test_capability_assembly import PartsDescriptor, _catalog
        class RetryAfterDelegate(AbstractCapability):
            async def after_tool_execute(self, ctx, *, call, tool_def, args, result):
                if call.tool_name == "delegate":
                    trace.append("inner-retry")
                    assert finish.is_set(), "inner SDK retry hook ran while child owned the parent slot"
                    raise ModelRetry("test retry from inner after hook")
                return result
        catalog = _catalog(monkeypatch, retry=PartsDescriptor("retry", lambda ctx:
            CapabilityParts(sdk_capabilities=(RetryAfterDelegate(),))))
        init = Composer.__init__
        def with_retry(self, **kwargs):
            return init(self, **kwargs, catalog=catalog, client_root=EXAMPLE)
        monkeypatch.setattr(Composer, "__init__", with_retry)
    from agentogami.kernel.dispatch.capability import KernelToolCapability
    wrap = KernelToolCapability.wrap_tool_execute
    async def observed_wrap(self, ctx, *, call, **kwargs):
        if timed and call.tool_call_id == "after" and entered.is_set() and not finish.is_set():
            trace.append("after-dispatch-without-slot")
        return await wrap(self, ctx, call=call, **kwargs)
    monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", observed_wrap)
    async def parent_turn(sent):
        return Turn(calls=(Call("probe.look", {"key": "before"}, id="before"),
            Call("delegate", {"spec_ref": ref.model_dump(mode="json"), "input": "child only"}, id="join"),
            Call("probe.look", {"key": "after"}, id="after")))
    async def parent_final(sent):
        trace.append("parent-model")
        return Turn(text="parent complete")
    async def child_delegates(sent):
        from agentogami.kernel.dispatch.capability import authorized_action
        from contextvars import copy_context
        assert authorized_action() is None, "child inherited the parent's redeemed tool authority"
        assert not {key.name for key in copy_context()} & {"capability_store_authority", "capability_store_call"}
        return Turn(calls=(Call("delegate", {"spec_ref": ref.model_dump(mode="json"),
            "input": "grandchild only"}, id="grand-join"),))
    agent = spec()
    if ending == "timeout_retry":
        agent = AgentSpec.model_validate({**agent.model_dump(mode="json"), "capabilities": {"retry": {}}})
    rig = Rig(runtime_db, [parent_turn, *([child_delegates] if ending == "nested" else []),
        Turn(calls=(Call("probe.look", {"key": "child"}, id="child-read"),)),
        Turn(text="child complete"), *([Turn(text="joined grandchild")] if ending == "nested" else []),
        parent_final], allowed_tools=frozenset({"delegate", "probe.look"}), agent=agent)
    authority = Authority(rig)
    async def read(prepared):
        key = prepared.model_dump(mode="json")["args"]["key"]
        trace.append(key)
        if key == "child":
            entered.set()
            await finish.wait()
        if key == "after":
            assert all(owner[0] not in children for owner in worker._slot_owners.values()), "parent tool ran before reclaiming its permit"
        return key
    rig.probe.on_look = read
    async def go(engine):
        nonlocal ref, entered, finish, worker
        entered, finish = asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, authority=authority)
            runtime._run_spec_resolver = resolve_run_spec
            composer = runtime._assembler
            raw = spec().model_dump(mode="json")
            raw.update(name="joined-child", version="2.0.0")
            ref = await composer.register(AgentSpec.model_validate(raw))
            async def starter(*args):
                child = await runtime.start_child(*args)
                children.append(child)
                return child
            async def lookup(key):
                return await runtime._lookup_child(rig.client_id, key)
            def factory():
                def scope_for(deps, ref, action):
                    tools = {"delegate", "probe.look"} if ending == "nested" and deps.scope.depth == 0 else {"probe.look"}
                    return deps.scope.narrow(tools=tools, depth=deps.scope.depth + 1,
                        limits=deps.scope.limits.model_copy(update={"spend": deps.scope.limits.spend * 8 // 10}))
                async def policy(uow, parent, deps, action, ref):
                    return ChildAdmission(scope_for(deps, ref, action), 2)
                declaration, tool = delegate_binding(starter=starter, lookup=lookup, child_scope=scope_for,
                    waiter=runtime._wait_child)
                if timed:
                    declaration = declaration.model_copy(update={"timeout_s": 3.0})
                runtime._child_authorize = ChildAdmissionAuthorization(declaration, authority,
                    allowed_specs=(ref,), max_depth=2 if ending == "nested" else 1, scope_policy=policy)
                return declaration, tool
            composer._delegate = factory
            fail = runtime._fail
            async def record_failure(step, error):
                failures.append((step.lease.run_id, repr(error)))
                return await fail(step, error)
            runtime._fail = record_failure
            parent = await runtime.start(rig.principal(), rig.session_id, "parent", "joined-parent")
            assert callable(getattr(runtime, "_wait_child", None)), "runtime has no governed child-result join"
            checkpoint = runtime._checkpoint
            async def checked_checkpoint(step, *args, **kwargs):
                if timed and step.lease.run_id == parent and entered.is_set() and not finish.is_set():
                    trace.append("parent-checkpoint-without-slot")
                return await checkpoint(step, *args, **kwargs)
            runtime._checkpoint = checked_checkpoint
            worker_runtime = runtime
            if routed:
                from agentogami.hosts.spec_routing import _SpecRoutes
                worker_runtime = _SpecRoutes(runtime, composer, agent, runtime._units)
            worker = Worker(worker_runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.05, drain_s=0)
            worker.start()
            try:
                await asyncio.wait_for(entered.wait(), 10)
                assert trace == ["before", "child"], ("SDK ran a sibling while delegate donated its permit", trace, failures,
                    [((await runtime.result(child, rig.principal())).status.value,
                      (await runtime.result(child, rig.principal())).output) for child in children])
                assert len(children) == (2 if ending == "nested" else 1)
                assert worker.running == {parent, *children}
                assert len(worker._slot_owners) == 1
                assert next(iter(worker._slot_owners.values()))[0] == children[-1]
                assert (await runtime.result(parent, rig.principal())).status is RunStatus.RUNNING
                async def stopped():
                    while worker.running:
                        await asyncio.sleep(.02)
                if ending == "cancel":
                    await runtime.cancel(parent, rig.principal())
                    await asyncio.wait_for(stopped(), 5)
                    assert not worker._slot_owners and not worker._slots
                    assert trace == ["before", "child"]
                    return parent
                if ending == "shutdown":
                    await worker.stop()
                    assert not worker._slot_owners and not worker._slots and not worker.running
                    assert trace == ["before", "child"]
                    return parent
                if ending == "lease_loss":
                    lease = next(item for item in worker._runs.values() if item.run_id == parent)
                    await runtime.release(lease)
                    async def parent_lost():
                        while parent in worker.running:
                            await asyncio.sleep(.02)
                    await asyncio.wait_for(parent_lost(), 5)
                    assert worker.running == {children[0]} and len(worker._slot_owners) == 1
                    finish.set()
                    await asyncio.wait_for(stopped(), 5)
                    assert not worker._slot_owners and trace == ["before", "child"]
                    return parent
                if timed:
                    async def timed_out():
                        while True:
                            async with runtime._units(next(iter(worker._runs.values())).scope) as uow:
                                status = (await uow.session.execute(select(tables.operations.c.status).where(
                                    tables.operations.c.run_id == parent, tables.operations.c.tool == "delegate"))).scalar_one()
                            if status == "unknown":
                                return
                            await asyncio.sleep(.02)
                    await asyncio.wait_for(timed_out(), 8)
                    await asyncio.sleep(1.5)
                    assert trace == ["before", "child"], "timed-out delegate resumed parent work without its slot"
                finish.set()
                async def done():
                    expected = RunStatus.NEEDS_RECONCILIATION if timed else RunStatus.COMPLETED
                    while (await runtime.result(parent, rig.principal())).status is not expected:
                        await asyncio.sleep(.02)
                await asyncio.wait_for(done(), 10)
            finally:
                finish.set()
                await worker.stop()
            return parent
    parent = runtime_db.run(go)
    if ending == "timeout_retry":
        assert "inner-retry" in trace
    if ending not in {"complete", "nested"}:
        assert "parent-model" not in trace
        return
    assert trace == ["before", "child", "after", "parent-model"]
    output = "joined grandchild" if ending == "nested" else "child complete"
    assert runtime_db.run_row(children[0])["result"] == output
    [operation] = runtime_db.rows("operations", "run_id=:p AND tool='delegate'", {"p": parent})
    assert operation["receipt"]["destination"]["status"] == "completed"
    assert operation["receipt"]["destination"]["output"] == output


@pytest.mark.parametrize("status", ["admitted", "interrupted", "waiting_approval", "needs_reconciliation",
    "completed", "failed", "cancelled", "limit_reached"])
def test_child_lifecycle_reconciliation_waits_for_typed_terminal_outcome(runtime_db, status):
    from sqlalchemy import update
    from agentogami.contracts import LookupFound, LookupIndeterminate
    from test_child_dispatch import admitted_fixture
    from test_child_admission import CHILD
    async def go(engine):
        runtime, deps, action, scope, _, _ = await admitted_fixture(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        if status != "admitted":
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child).values(
                    status=status, result="child output", limit_reason="deadline" if status == "limit_reached" else None))
        answer = await runtime._lookup_child(CHILD.client_id, action.idempotency_key)
        if status in {"admitted", "interrupted", "waiting_approval", "needs_reconciliation"}:
            assert isinstance(answer, LookupIndeterminate), "child identity is not a finished tool outcome"
        else:
            assert isinstance(answer, LookupFound)
            assert answer.model_dump(mode="json")["receipt"] == {"child_run_id": child, "status": status, "output": "child output",
                "partial": None if status == "completed" else "child output",
                "limit_reason": "deadline" if status == "limit_reached" else None, "unresolved_operations": []}
    runtime_db.run(go)


@pytest.mark.parametrize("nested", [False, True])
def test_child_lifecycle_terminal_parent_waits_live_descendant_outside_transaction(runtime_db, nested):
    from sqlalchemy import update
    from agentogami.contracts import RunStatus
    from agentogami.kernel.runtime.lifecycle import _Step
    from agentogami.kernel.runtime.lease import RunLease
    from agentogami.kernel.policy import scope_of
    from test_child_limits import limited_parent, claimed_child, AdmissionCeiling
    from test_child_admission import CHILD, DECLARATION
    from agentogami.kernel.dispatch.prepare import prepare
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        live = child
        if nested:
            child_deps = await claimed_child(runtime, child)
            grand_scope = scope.narrow(depth=2, limits=scope.limits.model_copy(update={"spend": 300}))
            async def authorize(*args):
                return AdmissionCeiling(grand_scope, 2)
            runtime._child_authorize = authorize
            prepared = prepare(child_deps.identity, DECLARATION, tool_call_id="wait-grandchild",
                args={"spec_ref": CHILD.model_dump(mode="json"), "input": "grandchild"})
            live = await runtime.start_child(child_deps, action.model_copy(update={"prepared": prepared,
                "generation": child_deps.identity.generation, "idempotency_key": prepared.op_id}),
                CHILD, "grandchild", grand_scope)
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child).values(status="completed"))
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            run = await uow.runs.get(deps.identity.run_id)
        lease = RunLease(run_id=run.run_id, client_id=run.client_id, tenant_id=run.tenant_id,
            generation=run.generation, segment_id=deps.identity.segment_id, worker_id=run.lease_owner,
            lease_expires_at=run.lease_expires_at, cancel_requested=False)
        step = _Step(lease=lease, session_id=run.session_id, sdk_version="test", next_idx=0, deps=deps)
        ending = asyncio.create_task(runtime._end(step, RunStatus.COMPLETED, "parent answer"))
        try:
            try:
                await asyncio.wait_for(asyncio.shield(ending), 3)
            except asyncio.TimeoutError:
                pass
            else:
                raise AssertionError("parent completed while its child was nonterminal")
            # This independent writer must not be blocked by the parent's join.
            async def terminalize():
                async with engine.begin() as conn:
                    await conn.execute(update(tables.runs).where(tables.runs.c.run_id == live).values(status="completed"))
            await asyncio.wait_for(terminalize(), 3)
            await asyncio.wait_for(ending, 5)
        finally:
            if not ending.done():
                ending.cancel()
            await asyncio.gather(ending, return_exceptions=True)
        return run.run_id, {child, live}
    parent, children = runtime_db.run(go)
    assert runtime_db.run_row(parent)["status"] == "completed"
    for child in children:
        [receipt] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
        assert receipt["status"] == "settled" and receipt["held"] == receipt["actual"] == 0


@pytest.mark.parametrize("stop", ["remote_cancel", "active_time", "deadline"])
def test_child_lifecycle_execute_preserves_stop_during_final_join(runtime_db, stop):
    """A parent's actual answer waits for a child; join brakes remain stops."""
    from datetime import timedelta
    from sqlalchemy import update
    from agentogami.contracts import AuthorizedAction
    from agentogami.kernel.dispatch.prepare import prepare
    from runtime_harness import Ports, make_runtime
    from test_child_admission import DECLARATION

    answer = "Parent answer before joining the child."
    rig = Rig(runtime_db, [Turn(text=answer)])

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            parent = await runtime.start(rig.principal(), rig.session_id, "parent task", "completion-stop")
            [lease] = await runtime.claim("completion-stop-worker", 1)
            async with runtime._units(lease.scope) as uow:
                row = await uow.runs.get(parent)
            deps = runtime._recovery_deps(row, lease.segment_id)
            scope = deps.scope.narrow(tools=frozenset(), depth=1,
                limits=deps.scope.limits.model_copy(update={"spend": 1_000}))
            ref = runtime._spec_ref
            prepared = prepare(deps.identity, DECLARATION, tool_call_id="completion-stop-child",
                args={"spec_ref": ref.model_dump(mode="json"), "input": "public child task"})
            action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
                idempotency_key=prepared.op_id, generation=lease.generation)

            async def authorize(*args):
                return ChildAdmission(scope, 2)

            runtime._child_authorize = authorize
            runtime._run_spec_resolver = resolve_run_spec
            child = await runtime.start_child(deps, action, ref, "public child task", scope)
            entered, proceed = asyncio.Event(), asyncio.Event()
            wait = runtime._wait_child

            async def observed_wait(current, child_id):
                assert child_id == child
                entered.set()
                await proceed.wait()
                return await wait(current, child_id)

            runtime._wait_child = observed_wait
            task = asyncio.create_task(runtime.execute(lease))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                assert not task.done(), "parent ended before its admitted child"
                if stop == "remote_cancel":
                    # A different runtime cannot signal this process's held task.
                    remote = make_runtime(engine, Ports(), client_id=rig.client_id, clock=rig.clock)
                    await remote.cancel(parent, rig.principal())
                else:
                    values = {"active_time_s": deps.scope.limits.active_time_s}
                    if stop == "deadline":
                        rig.clock.advance((row.deadline - rig.clock()).total_seconds() + 1)
                        # Keep the worker fence live so deadline, not lease loss,
                        # is the observed brake during the final descendant join.
                        values = {"lease_expires_at": rig.clock() + timedelta(seconds=30)}
                    async with engine.begin() as conn:
                        await conn.execute(update(tables.runs).where(tables.runs.c.run_id == parent).values(**values))
                proceed.set()
                [error] = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
            finally:
                proceed.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            return parent, child, error

    parent, child, error = runtime_db.run(go)
    expected = "cancelled" if stop == "remote_cancel" else "limit_reached"
    reason = None if stop == "remote_cancel" else stop
    row = runtime_db.run_row(parent)
    assert (row["status"], row["limit_reason"], row["result"]) == (expected, reason, answer)
    assert error is None, f"completion wait leaked {type(error).__name__}"
    assert len(rig.census.requests) == 1, "completion stop sent another model request"
    assert row["lease_owner"] is None and row["lease_expires_at"] is None and row["active_since"] is None
    [segment] = runtime_db.segments(parent)
    assert segment["end_reason"] == expected
    events = runtime_db.events(parent)
    assert len([event for event in events if event["type"] == "run." + expected]) == 1
    assert not any(event["type"] in {"run.failed", "run.completed"} for event in events)
    if reason is not None:
        [ended] = [event for event in events if event["type"] == "run.limit_reached"]
        assert ended["payload"]["limit_reason"] == reason
    child_row = runtime_db.run_row(child)
    assert child_row["status"] == "cancelled" and child_row["cancel_requested"]
    [allocation] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
    assert allocation["status"] == "settled" and allocation["held"] == allocation["actual"] == 0


@pytest.mark.parametrize("mode", ["recovery", "remote", "resume_batch", "resume_after_selection"])
def test_child_lifecycle_ordinary_claim_does_not_steal_live_parent_slot(runtime_db, mode):
    from agentogami.contracts import RunFence
    from agentogami.kernel.runtime.lease import RunLease
    from agentogami.kernel.policy import scope_of
    from test_child_limits import limited_parent
    from test_child_admission import CHILD
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        assert await runtime._claim_for_worker("ordinary", 10) == [], "child consumed a second ordinary slot before donation"
        if mode == "remote":
            [remote] = await runtime.claim("explicit-remote", 1)
            assert remote.run_id == child
            assert await runtime._claim_child("waiting-parent", deps, child) is None
            async with runtime._units(remote.scope) as uow:
                row = await uow.runs.get(child)
            assert row.lease_owner == "explicit-remote" and row.generation == remote.generation
        else:
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                row = await runtime.fence(uow, RunFence(run_id=deps.identity.run_id, generation=deps.identity.generation))
            lease = RunLease(run_id=row.run_id, client_id=row.client_id, tenant_id=row.tenant_id,
                generation=row.generation, segment_id=deps.identity.segment_id, worker_id=row.lease_owner,
                lease_expires_at=row.lease_expires_at, cancel_requested=False)
            assert await runtime.release(lease)
            await runtime.recover(row.run_id)
            if mode.startswith("resume_"):
                resolve = runtime._run_spec_resolver
                async def pinned_parent(uow, client, spec_hash):
                    if (client, spec_hash) == (runtime._spec_ref.client_id, runtime._spec_ref.spec_hash):
                        return runtime._spec_ref
                    return await resolve(uow, client, spec_hash)
                runtime._run_spec_resolver = pinned_parent
                if mode == "resume_batch":
                    await runtime.resume(row.run_id, deps.identity.principal)
                else:
                    select_candidates = runtime._claimable
                    async def resume_after_selection(*args, **kwargs):
                        candidates = await select_candidates(*args, **kwargs)
                        assert [item.run_id for item in candidates] == [child]
                        await runtime.resume(row.run_id, deps.identity.principal)
                        return candidates
                    runtime._claimable = resume_after_selection
                recovered = await runtime._claim_for_worker("ordinary-recovery", 10)
                expected = [row.run_id] if mode == "resume_batch" else []
                assert [item.run_id for item in recovered] == expected, "ordinary claim ignored the parent's committed resume intent"
            else:
                [recovered] = await runtime._claim_for_worker("ordinary-recovery", 10)
                assert recovered.run_id == child
    runtime_db.run(go)


@pytest.mark.parametrize("error", ["ordinary", "stale", "task_cancel"])
def test_child_lifecycle_outer_exception_resume_boundary(runtime_db, error):
    """The narrow outer-port unit covers raised errors, separately from native timeout/S6."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from agentogami.contracts import StaleGeneration
    from agentogami.kernel.dispatch.capability import KernelToolCapability
    from agentogami.kernel.dispatch.child_execution import execution_slot
    from test_child_admission import parent_fixture

    @asynccontextmanager
    async def turn_slot(ctx, call):  # H1-06: the per-run cap on parallel calls is not under test here
        yield
    async def go(engine):
        _, _, deps, _, _ = await parent_fixture(engine)
        entered, release = asyncio.Event(), asyncio.Event()
        failure = {"ordinary": RuntimeError, "stale": StaleGeneration, "task_cancel": asyncio.CancelledError}[error]()
        async def dispatch(*args, **kwargs):
            raise failure
        async def resume(actual):
            assert actual is deps
            entered.set()
            await release.wait()
        with execution_slot(resume):
            task = asyncio.create_task(KernelToolCapability.wrap_tool_execute(
                SimpleNamespace(_dispatch_tool_execute=dispatch, _turn_slot=turn_slot), SimpleNamespace(deps=deps),
                call=None, tool_def=None, args=None, handler=None))
            try:
                if error == "task_cancel":
                    result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
                    assert isinstance(result[0], asyncio.CancelledError) and not entered.is_set()
                else:
                    await asyncio.wait_for(entered.wait(), 1)
                    assert not task.done(), "ordinary SDK error escaped before resuming its slot"
                    release.set()
                    [result] = await asyncio.gather(task, return_exceptions=True)
                    assert result is failure
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
    runtime_db.run(go)


@pytest.mark.parametrize("path", ["wait", "claim"])
def test_child_lifecycle_parent_active_brake_precedes_join_or_claim(runtime_db, path):
    from sqlalchemy import update
    from agentogami.contracts import LimitReached, LimitReason
    from test_child_limits import limited_parent
    from test_child_admission import CHILD
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == deps.identity.run_id)
                .values(active_time_s=deps.scope.limits.active_time_s))
            if path == "wait":
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child).values(status="completed"))
        with pytest.raises(LimitReached) as stopped:
            if path == "wait":
                await runtime._wait_child(deps, child)
            else:
                await runtime._claim_child("late-child", deps, child)
        assert stopped.value.reason is LimitReason.ACTIVE_TIME
        return child
    child = runtime_db.run(go)
    assert runtime_db.run_row(child)["generation"] == 0


def test_child_lifecycle_abandoned_join_cannot_clear_new_marker(runtime_db):
    from agentogami.hosts.worker import Worker
    from test_child_admission import parent_fixture
    async def go(engine):
        runtime, _, deps, _, _ = await parent_fixture(engine)
        worker = Worker(runtime)
        identity = deps.identity
        key = (identity.run_id, identity.generation, identity.segment_id)
        old, current, slot = object(), object(), object()
        worker._slots[key] = slot
        worker._slot_owners[slot] = key
        worker._waiting[key] = current
        await worker._resume_slot(deps, marker=old)
        assert worker._waiting[key] is current
        await worker._resume_slot(deps.model_copy(update={"identity": identity.model_copy(update={
            "generation": identity.generation + 1})}))
        assert worker._waiting[key] is current
        await worker._resume_slot(deps, marker=current)
        assert key not in worker._waiting and worker._slot_owners[slot] == key
    runtime_db.run(go)


@pytest.mark.parametrize("ending", ["failed", "limit_reached", "supersede", "overdue"])
def test_child_lifecycle_terminal_intent_tears_down_after_commit(runtime_db, ending):
    from agentogami.contracts import RunStatus, LimitReason
    from agentogami.kernel.runtime.lifecycle import _Step
    from agentogami.kernel.runtime.lease import RunLease
    from agentogami.kernel.policy import scope_of
    from test_child_limits import limited_parent
    from test_child_admission import CHILD
    async def go(engine):
        runtime, ports, deps, action, scope = await limited_parent(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            row = await uow.runs.get(deps.identity.run_id)
        lease = RunLease(run_id=row.run_id, client_id=row.client_id, tenant_id=row.tenant_id,
            generation=row.generation, segment_id=deps.identity.segment_id, worker_id=row.lease_owner,
            lease_expires_at=row.lease_expires_at, cancel_requested=False)
        if ending == "supersede":
            assert await runtime.release(lease)
            await runtime.recover(row.run_id)
            await runtime.start(deps.identity.principal, row.session_id, "replacement", "replacement-key", supersede=True)
        elif ending == "overdue":
            assert await runtime.release(lease)
            await runtime.recover(row.run_id)
            from datetime import timedelta
            now = runtime.clock() + timedelta(seconds=3601)
            runtime._clock = lambda: now
            await runtime.sweep_deadlines()
        else:
            step = _Step(lease=lease, session_id=row.session_id, sdk_version="test", next_idx=0, deps=deps)
            await runtime._end(step, RunStatus(ending), "partial", **(
                {"limit_reason": LimitReason.DEADLINE} if ending == "limit_reached" else {"error": "TestFailure"}))
        return row.run_id, child
    root, child = runtime_db.run(go)
    assert runtime_db.run_row(child)["status"] == "cancelled"
    assert runtime_db.run_row(child)["cancel_requested"]
    assert len([event for event in runtime_db.events(child) if event["type"] == "run.cancelled"]) == 1
    [receipt] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
    assert receipt["status"] == "settled" and receipt["held"] == 0


def test_child_lifecycle_scanner_catches_spawn_after_terminal_ancestor_crash(runtime_db):
    from sqlalchemy import update
    from agentogami.contracts import RunStatus
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.dispatch.prepare import prepare
    from agentogami.kernel.policy import scope_of
    from test_child_limits import limited_parent, claimed_child, AdmissionCeiling
    from test_child_admission import CHILD, DECLARATION
    async def go(engine):
        runtime, _, deps, action, scope = await limited_parent(engine, spend=600)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        child_deps = await claimed_child(runtime, child)
        # Terminal commit is the durable eventual-teardown intent. Simulate a
        # crash before its after_commit callback; the live child's spawn wins
        # this documented window, so the scanner MUST take a fresh census.
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == deps.identity.run_id)
                .values(status="failed", lease_owner=None, lease_expires_at=None, active_since=None))
        grand_scope = scope.narrow(depth=2, limits=scope.limits.model_copy(update={"spend": 300}))
        async def authorize(*args):
            return AdmissionCeiling(grand_scope, 2)
        runtime._child_authorize = authorize
        prepared = prepare(child_deps.identity, DECLARATION, tool_call_id="window-grandchild",
            args={"spec_ref": CHILD.model_dump(mode="json"), "input": "grandchild"})
        grand = await runtime.start_child(child_deps, action.model_copy(update={"prepared": prepared,
            "generation": child_deps.identity.generation, "idempotency_key": prepared.op_id}),
            CHILD, "grandchild", grand_scope)
        await Scanner(runtime).scan_once()
        async with runtime._units(scope_of(deps.identity.principal)) as uow:
            rows = (await uow.session.execute(select(tables.runs.c.cancel_requested).where(
                tables.runs.c.run_id.in_((child, grand))))).scalars().all()
        assert rows == [True, True], "terminal ancestor recovery missed the newly spawned grandchild"
        assert (await runtime.result(grand, deps.identity.principal)).status is RunStatus.CANCELLED
        return deps.identity.run_id, child, grand
    root, child, grand = runtime_db.run(go)
    assert runtime_db.run_row(root)["status"] == "failed"
    [allocation] = runtime_db.rows("reservations", "attempt_id=:a", {"a": "child-allocation:" + child})
    assert allocation["status"] == "held", "live child's held capacity was refunded during eventual teardown"
