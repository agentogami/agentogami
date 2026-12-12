"""04.60 kernel delegate reaches runtime only through ordinary SDK dispatch."""
import httpx
import asyncio
import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, delegate_binding
from agentogami.kernel.state import tables
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import Authority

pytestmark = pytest.mark.postgres


def test_kernel_delegate_cannot_be_shadowed_by_client_module(monkeypatch):
    from types import ModuleType
    from agentogami.contracts import SpecRejected, ToolBinding
    from agentogami.kernel.compose.tools import collect_bindings
    import sys
    declaration, _ = delegate_binding(starter=None, lookup=None, child_scope=None)
    module = ModuleType("child_shadow_probe")
    async def body(action, context):
        raise AssertionError("client delegate must not execute")
    module.delegate = ToolBinding(spec=declaration, fn=body)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    with pytest.raises(SpecRejected, match="kernel reserves"):
        collect_bindings([module.__name__])


def test_kernel_delegate_refuses_direct_call_without_redeemed_authority(runtime_db):
    from types import SimpleNamespace
    from agentogami.contracts import GuardViolation
    from test_child_admission import parent_fixture
    calls = []
    async def starter(*args):
        calls.append(args)
        return "unauthorized-child"
    async def go(engine):
        _, _, deps, action, scope = await parent_fixture(engine)
        _, tool = delegate_binding(starter=starter, lookup=None, child_scope=lambda deps, ref, action: scope)
        ctx = SimpleNamespace(tool_call_id=action.prepared.call_key[1], deps=deps,
            _forged_action=action)  # caller-held action data is not redeemed dispatch authority
        with pytest.raises(GuardViolation, match="without an action"):
            await tool.function(ctx)
    runtime_db.run(go)
    assert calls == []


def _delegate_round(runtime_db, child_text):
    """One parent turn that calls `delegate`, the child answering `child_text`, then the parent's last turn: returns the rig,
    the parent's run id and the child's."""
    ref = None
    async def parent_turn(sent):
        return Turn(calls=(Call("delegate", {"spec_ref": ref.model_dump(mode="json"),
            "input": "child task only"}, id="spawn-1"),))
    rig = Rig(runtime_db, [parent_turn, Turn(text=child_text), Turn(text="parent checkpointed")],
        allowed_tools=frozenset({"delegate", "probe.look"}))
    authority = Authority(rig)
    async def go(engine):
        nonlocal ref
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, authority=authority)
            runtime._run_spec_resolver = resolve_run_spec
            composer = runtime._assembler
            raw = spec().model_dump(mode="json")
            raw.update(name="delegated-researcher", version="2.0.0")
            ref = await composer.register(AgentSpec.model_validate(raw))
            async def lookup(key):
                return await runtime._lookup_child(rig.client_id, key)
            def factory():
                from agentogami.kernel.budget.children import ChildAdmission
                def scope_for(deps, ref, action):
                    return deps.scope.narrow(tools={"probe.look"}, depth=deps.scope.depth + 1,
                        limits=deps.scope.limits.model_copy(update={"spend": deps.scope.limits.spend * 8 // 10}))
                async def policy(uow, parent, deps, action, ref):
                    return ChildAdmission(scope_for(deps, ref, action), 100)
                declaration, sdk_tool = delegate_binding(starter=runtime.start_child, lookup=lookup,
                    child_scope=scope_for, waiter=runtime._wait_child)
                runtime._child_authorize = ChildAdmissionAuthorization(declaration, authority,
                    allowed_specs=(ref,), max_depth=1, scope_policy=policy)
                return declaration, sdk_tool
            composer._delegate = factory  # explicit trusted fixture; no host installs it
            parent = await runtime.start(rig.principal(), rig.session_id, "private parent task", "parent-join")
            [parent_lease] = await runtime.claim("delegate-parent", 1)
            task = asyncio.create_task(runtime.execute(parent_lease))
            try:
                async def admitted():
                    while True:
                        async with runtime._units(parent_lease.scope) as uow:
                            children = (await uow.session.execute(select(tables.runs.c.run_id).where(
                                tables.runs.c.parent_run_id == parent))).scalars().all()
                        if children:
                            return children
                        if task.done():
                            await task
                            raise AssertionError("parent ended without its child")
                        await asyncio.sleep(.02)
                children = await asyncio.wait_for(admitted(), 10)
                assert len(children) == 1 and not task.done()
                [lease] = await runtime.claim("delegate-child", 1)
                assert lease.run_id == children[0]
                await runtime.execute(lease)
                await asyncio.wait_for(task, 10)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            return parent, children[0]
    return (rig, *runtime_db.run(go))


def test_kernel_delegate_dispatches_once_and_child_uses_shared_gateway(runtime_db):
    rig, parent, child = _delegate_round(runtime_db, "child result")
    assert rig.result(child).status.value == "completed"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": parent})
    assert operation["tool"] == "delegate" and operation["status"] == "succeeded"
    receipt = {"child_run_id": child, "status": "completed", "output": "child result",
        "partial": None, "limit_reason": None, "unresolved_operations": []}
    assert operation["receipt"] == {"version": 1, "omitted": {}, "destination": receipt, "model_result": receipt}
    assert "child task only" in rig.census.requests[1].body.decode()
    assert "private parent task" not in rig.census.requests[1].body.decode()
    [ledger] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": parent})
    assert ledger["model_requests"] == len(rig.census.requests) == 3


def test_both_child_tools_declare_their_result_untrusted():
    """A helper reads pages and documents the parent never sees, so the open binding and the named-helpers binding label
    their result as untrusted text, as deep search does."""
    from agentogami.contracts import SpecRef
    named = {"researcher": SpecRef(client_id="c1", name="helper", version="1.0.0", spec_hash="a" * 64)}
    for helpers in (None, named):
        declaration, _ = delegate_binding(starter=None, lookup=None, child_scope=None, helpers=helpers)
        assert declaration.untrusted


def test_a_helpers_report_is_wrapped_as_untrusted_text_in_the_parents_next_request(runtime_db):
    """Like search results: the parent's next request carries the helper's report inside the untrusted block (the label is on
    the request copy only; the stored result is unchanged)."""
    report = "Summary of what the helper read: the page lists three opening hours."
    rig, parent, _child = _delegate_round(runtime_db, report)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": parent})
    assert operation["receipt"]["model_result"]["output"] == report
    last = rig.census.requests[-1].body.decode()
    assert '<untrusted_tool_result source=\\"delegate\\">' in last
    assert report in last


def test_child_host_wires_snapshot_resolution_but_does_not_enable_spawning(pg_schema):
    from agentogami.testing.red_board import reference_kernel
    kernel = reference_kernel(pg_schema, profile="assist")
    async def inspect(live):
        assert live.runtime._run_spec_resolver is not None, "host has no child snapshot resolver"
        assert live.runtime._child_authorize is None
        tools, _ = live.composer._assembled_tools(live.spec_ref)
        assert "delegate" not in {tool.name for tool in tools}
        assert live.recovery._run_spec_resolver is not None
    kernel._drive(inspect)
