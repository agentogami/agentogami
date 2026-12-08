"""04.60 full child SpecRef is durable authority, not the parent's name/version."""
import pytest
import importlib.util
import httpx
from sqlalchemy import insert

from agentogami.contracts import GuardViolation
from agentogami.kernel.policy import scope_of
from runtime_harness import Ports, make_runtime
from test_child_admission import CHILD, parent_fixture
from agentogami.kernel.state import tables

pytestmark = pytest.mark.postgres


def test_child_full_spec_resolves_after_runtime_restart(runtime_db):
    async def go(engine):
        runtime, _, deps, action, scope = await parent_fixture(engine)
        child_id = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        new = make_runtime(engine, Ports())
        new._run_spec_resolver = runtime._run_spec_resolver
        async with new._units(scope_of(deps.identity.principal)) as uow:
            child = await uow.runs.get(child_id)
            resolve = getattr(new, "_resolve_run_spec", None)
            assert callable(resolve), "child SpecRef still substitutes deployment name/version"
            assert await resolve(uow, child) == CHILD
            new._run_spec_resolver = None
            with pytest.raises(GuardViolation):
                await resolve(uow, child)
    runtime_db.run(go)


def test_child_different_spec_executes_fresh_and_resumes_its_approval(runtime_db, monkeypatch):
    from agentogami.contracts import AgentSpec, AuthorizedAction, RunDeps, RunIdentity, RunScope, ApprovalStatus
    from agentogami.kernel.compose.run_specs import resolve_run_spec
    from agentogami.kernel.dispatch.prepare import prepare
    from agentogami.kernel.runtime.stop import RunStop
    from execute_harness import Call, StreamCensus, Turn
    from test_child_admission import DECLARATION
    from test_dispatch_admission import write_rig
    from test_runtime_approval_resume import decide
    from runtime_harness import new_id

    rig, _ = write_rig(runtime_db, monkeypatch)
    rig.census = StreamCensus([Turn(text="private-parent-answer"),
        Turn(calls=(Call("probe.write", {"key": "child-only"}),)), Turn(text="child completed")])
    first = rig.execute("private-parent-input")
    assert first.error is None

    async def spawn(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            runtime._run_spec_resolver = resolve_run_spec
            parent_id = await runtime.start(rig.principal(), rig.session_id, "parent-current-input", new_id("key"))
            [lease] = await runtime.claim("parent", 1)
            async with runtime._units(lease.scope) as uow:
                parent = await uow.runs.get(parent_id)
            raw = rig.agent.model_dump(mode="json")
            raw.update(name="child-researcher", version="2.0.0")
            ref = await runtime._assembler.register(AgentSpec.model_validate(raw))
            deps = RunDeps(identity=RunIdentity(principal=parent.principal, acting_as=None,
                session_id=parent.session_id, run_id=parent_id, segment_id=lease.segment_id,
                root_run_id=parent_id, parent_run_id=None, policy_revision=parent.policy_revision,
                generation=lease.generation), scope=parent.scope, stop=RunStop())
            scope = parent.scope.narrow(depth=1, limits=parent.scope.limits.model_copy(
                update={"spend": parent.scope.limits.spend * 8 // 10}))
            prepared = prepare(deps.identity, DECLARATION, tool_call_id="spawn",
                args={"spec_ref": ref.model_dump(mode="json"), "input": "child-only-input"})
            action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
                idempotency_key=prepared.op_id, generation=lease.generation)
            async def trusted(uow, parent, deps, action, requested):
                assert requested == ref
                from agentogami.kernel.budget.children import ChildAdmission
                return ChildAdmission(scope, 100)
            runtime._child_authorize = trusted
            child = await runtime.start_child(deps, action, ref, "child-only-input", scope)
            [lease] = await runtime.claim("child", 1)
            assert lease.run_id == child
            await runtime.execute(lease)
            return parent_id, child
    parent, child = runtime_db.run(spawn)
    assert rig.result(child).status.value == "waiting_approval"
    child_request = rig.census.requests[1].body.decode()
    assert "child-only-input" in child_request
    assert "private-parent-input" not in child_request and "private-parent-answer" not in child_request
    assert "parent-current-input" not in child_request
    decide(rig, child, ApprovalStatus.APPROVED)

    async def restart(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            runtime._run_spec_resolver = resolve_run_spec
            await runtime.resume(child, rig.principal())
            [lease] = await runtime.claim("restarted-child", 1)
            assert lease.run_id == child
            await runtime.execute(lease)
    runtime_db.run(restart)
    assert rig.result(child).status.value == "completed"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": child})
    assert operation["status"] == "succeeded"
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": child})
    assert approval["status"] == "consumed"
    [ledger] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": parent})
    assert ledger["model_requests"] == 2
    assert runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": child}) == []


def test_child_snapshot_resolution_validates_full_same_client_content(runtime_db):
    from execute_harness import Rig, Turn, spec
    from agentogami.contracts import AgentSpec, Scope, SpecRejected
    async def go(engine):
        rig = Rig(runtime_db, [Turn(text="child done")])
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            raw = spec().model_dump(mode="json")
            raw.update(name="other-child-name", version="2.0.0")
            ref = await runtime._assembler.register(AgentSpec.model_validate(raw))
            assert importlib.util.find_spec("agentogami.kernel.compose.run_specs"), "validated child snapshot resolver is missing"
            from agentogami.kernel.compose.run_specs import resolve_run_spec
            async with runtime._units(Scope.system(rig.client_id)) as uow:
                assert await resolve_run_spec(uow, rig.client_id, ref.spec_hash) == ref
                with pytest.raises(SpecRejected):
                    await resolve_run_spec(uow, "foreign-client", ref.spec_hash)
                await uow.session.execute(insert(tables.spec_snapshots).values(
                    client_id=rig.client_id, tenant_id="*", spec_hash="tampered", spec=raw,
                    report={}, core_release="test"))
                with pytest.raises(SpecRejected):
                    await resolve_run_spec(uow, rig.client_id, "tampered")
    runtime_db.run(go)
