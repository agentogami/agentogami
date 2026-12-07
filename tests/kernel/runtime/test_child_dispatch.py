"""04.60 real committed dispatch admission is required for a child effect."""
import importlib.util
from dataclasses import replace
from importlib.metadata import version

import pytest
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelResponse, ToolCallPart
from sqlalchemy import insert, update

from agentogami.contracts import AuthorizedAction, GuardViolation, PolicySpec, RunScope
from agentogami.contracts import LookupFound, LookupIndeterminate
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import CurrentIdentity, PolicyRefusal
from agentogami.kernel.policy.revisions import record_revision
from agentogami.kernel.state import tables
from runtime_harness import NOW
from test_child_admission import CHILD, parent_fixture

pytestmark = pytest.mark.postgres


async def admitted_fixture(engine, parent_data=None):
    runtime, ports, deps, _, scope = await parent_fixture(engine) if parent_data is None else parent_data
    scope = scope.model_copy(update={"allowed_tools": frozenset({"search"})})
    assert importlib.util.find_spec("agentogami.kernel.dispatch.children"), "kernel delegate admission binding is missing"
    from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, delegate_binding
    async def lookup(key):
        return await runtime._lookup_child(CHILD.client_id, key)
    declaration, tool = delegate_binding(starter=runtime.start_child, lookup=lookup,
        child_scope=lambda deps, ref, action: scope)
    parent_scope = RunScope(**{**deps.scope.model_dump(), "allowed_tools": {"search", "delegate"}})
    deps = deps.model_copy(update={"scope": parent_scope})
    async with runtime._units(scope_of(deps.identity.principal)) as uow:
        await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == deps.identity.run_id)
            .values(scope=parent_scope.model_dump(mode="json")))
    async with runtime._units(scope_of(deps.identity.principal)) as uow:
        await record_revision(uow, CHILD.client_id, PolicySpec(), author="child-test", effective_at=NOW)
    args = {"spec_ref": CHILD.model_dump(mode="json"),
        "input": "public child task" if parent_data is None else "new task from the child"}
    prepared = await prepare_write(deps.identity, declaration, tool_call_id="child-call", args=args,
        context=ClientToolContext(deps=None))
    message = ModelResponse(parts=[ToolCallPart("delegate", args, "child-call")])
    [payload] = ModelMessagesTypeAdapter.dump_python([message], mode="json")
    async with runtime._units(scope_of(deps.identity.principal)) as uow:
        await uow.session.execute(insert(tables.messages).values(client_id=CHILD.client_id,
            tenant_id=deps.identity.principal.tenant_id, run_id=deps.identity.run_id, idx=0,
            session_id=deps.identity.session_id, segment_id=deps.identity.segment_id,
            payload=payload, sdk_version=version("pydantic-ai-slim")))
        await uow.session.execute(insert(tables.message_tool_calls).values(client_id=CHILD.client_id,
            tenant_id=deps.identity.principal.tenant_id, run_id=deps.identity.run_id,
            tool_call_id="child-call", message_idx=0, tool_name="delegate"))
    class Authority:
        missing = False
        async def current(self, client_id, tenant_id, subject_id):
            return None if self.missing else CurrentIdentity(deps.identity.principal, frozenset())
    authority = Authority()
    admission = Admission(units=runtime._units, fence=runtime.fence, budget=runtime._budget,
        authority=authority, clock=runtime.clock, locks={})
    admitted = await admission.admit(deps, prepared, declaration, lambda: None)
    action = AuthorizedAction(prepared=prepared, approval_id=admitted.operation.approval_id,
        reservation_id=None, idempotency_key=admitted.operation.idempotency_key,
        generation=deps.identity.generation)
    from agentogami.kernel.budget.children import ChildAdmission
    async def scope_policy(*args):
        return ChildAdmission(scope, 100)
    runtime._child_authorize = ChildAdmissionAuthorization(declaration, authority,
        allowed_specs=(CHILD,), max_depth=1, scope_policy=scope_policy)
    return runtime, deps, action, scope, authority, tool


@pytest.mark.parametrize("attack", [None, "revoked", "operation", "frontier", "disabled", "not_allowed"])
def test_child_effect_requires_live_admitted_call_authority(runtime_db, attack):
    async def go(engine):
        runtime, deps, action, scope, authority, tool = await admitted_fixture(engine)
        if attack == "revoked":
            authority.missing = True
        elif attack == "disabled":
            runtime._child_authorize = replace(runtime._child_authorize, max_depth=0)
        elif attack == "not_allowed":
            runtime._child_authorize = replace(runtime._child_authorize, allowed_specs=())
        elif attack in {"operation", "frontier"}:
            async with engine.begin() as conn:
                table = tables.operations if attack == "operation" else tables.message_tool_calls
                values = {"generation": 0} if attack == "operation" else {"tool_name": "search"}
                await conn.execute(update(table).where(table.c.run_id == deps.identity.run_id).values(**values))
        if attack is None:
            child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        else:
            with pytest.raises((GuardViolation, PolicyRefusal)):
                await runtime.start_child(deps, action, CHILD, "public child task", scope)
            child = None
        return deps.identity.run_id, child
    parent, child = runtime_db.run(go)
    assert len(runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})) == (1 if child else 0)


@pytest.mark.parametrize("state", ["committed", "missing", "corrupt", "tenant_id", "deadline", "policy_revision", "session_id"])
def test_child_reconciliation_observes_mapping_without_respawn(runtime_db, state):
    async def go(engine):
        runtime, deps, action, scope, _, _ = await admitted_fixture(engine)
        child = None
        if state != "missing":
            child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        if state in {"corrupt", "tenant_id", "deadline", "policy_revision", "session_id"}:
            from datetime import timedelta
            changes = {"corrupt": {"input": "changed"}, "tenant_id": {"tenant_id": "another-tenant"},
                "deadline": {"deadline": scope.deadline - timedelta(seconds=1)},
                "policy_revision": {"policy_revision": 999}, "session_id": {"session_id": "substituted-session"}}[state]
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child)
                    .values(status="failed", **changes))
        lookup = getattr(runtime, "_lookup_child", None)
        assert callable(lookup), "child outcome reconciliation is missing"
        answer = await lookup(CHILD.client_id, action.idempotency_key)
        assert isinstance(answer, LookupIndeterminate), "identity or absence is not a terminal child outcome"
        assert isinstance(await lookup("another-client", action.idempotency_key), LookupIndeterminate)
        return deps.identity.run_id
    parent = runtime_db.run(go)
    assert len(runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})) == (0 if state == "missing" else 1)


def test_child_lookup_narrowed_parent_tools_is_indeterminate_without_new_effect(runtime_db):
    async def go(engine):
        runtime, deps, action, scope, _, _ = await admitted_fixture(engine)
        scope = scope.model_copy(update={"allowed_tools": frozenset({"search"})})
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == child)
                .values(status="completed", result="finished child"))
        assert await runtime._lookup_child(CHILD.client_id, action.idempotency_key) == LookupFound(
            receipt={"child_run_id": child, "status": "completed", "output": "finished child",
                "partial": None, "limit_reason": None, "unresolved_operations": []})
        narrowed = deps.scope.narrow(tools={"delegate"})
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == deps.identity.run_id)
                .values(scope=narrowed.model_dump(mode="json")))
        answer = await runtime._lookup_child(CHILD.client_id, action.idempotency_key)
        assert isinstance(answer, LookupIndeterminate), "invalid stored scope binding must never report absence"
        assert isinstance(await runtime._lookup_child("another-client", action.idempotency_key), LookupIndeterminate)
        return deps.identity.run_id, child
    parent, child = runtime_db.run(go)
    assert [row["run_id"] for row in runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})] == [child]
    assert len(runtime_db.rows("run_requests", "run_id=:c", {"c": child})) == 1
    assert [event["type"] for event in runtime_db.events(child)] == ["run.admitted"]
    [operation] = runtime_db.rows("operations", "run_id=:p", {"p": parent})
    assert operation["status"] == "admitted"
    assert operation["receipt"] is None and operation["completed_at"] is None


def test_child_lost_commit_reply_is_observed_after_restart_without_respawn(runtime_db, monkeypatch):
    from sqlalchemy import select
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.state import SqlUnitOfWork
    from runtime_harness import Ports, make_runtime
    original = SqlUnitOfWork.__aexit__
    committed = []
    async def go(engine):
        runtime, deps, action, scope, _, _ = await admitted_fixture(engine)
        async def lost_reply(uow, kind, error, tb):
            child = None
            if kind is None and not committed:
                child = (await uow.session.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.parent_run_id == deps.identity.run_id))).scalar_one_or_none()
            result = await original(uow, kind, error, tb)
            if child:
                committed.append(child)
                raise StateUnavailable(commit_unknown=True)
            return result
        monkeypatch.setattr(SqlUnitOfWork, "__aexit__", lost_reply)
        with pytest.raises(StateUnavailable) as caught:
            await runtime.start_child(deps, action, CHILD, "public child task", scope)
        assert caught.value.commit_unknown and len(committed) == 1
        restarted = make_runtime(engine, Ports())
        restarted._run_spec_resolver = runtime._run_spec_resolver
        assert restarted._child_authorize is None  # observation needs no spawn authority
        assert isinstance(await restarted._lookup_child(CHILD.client_id, action.idempotency_key), LookupIndeterminate)
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == committed[0])
                .values(status="completed", result="recovered child output"))
        answer = await restarted._lookup_child(CHILD.client_id, action.idempotency_key)
        assert isinstance(answer, LookupFound)
        assert answer.receipt["child_run_id"] == committed[0]
        assert answer.receipt["status"] == "completed" and answer.receipt["output"] == "recovered child output"
        return deps.identity.run_id
    parent = runtime_db.run(go)
    assert [row["run_id"] for row in runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})] == committed
    assert len(runtime_db.events(committed[0])) == 1
    [operation] = runtime_db.rows("operations", "run_id=:p", {"p": parent})
    assert operation["status"] == "admitted"  # no invented parent tool return/checkpoint


def test_child_recovery_binds_full_child_spec_before_any_attempt(runtime_db):
    from contextlib import asynccontextmanager
    from datetime import timedelta
    from agentogami.kernel.dispatch.reconciliation import OperationRecovery
    from agentogami.kernel.state.repositories import OperationRepository
    class Observed(Exception):
        pass
    async def go(engine):
        runtime, deps, action, scope, _, _ = await admitted_fixture(engine)
        child = await runtime.start_child(deps, action, CHILD, "public child task", scope)
        leases = await runtime.claim("child-recovery", 100)
        lease = next(each for each in leases if each.run_id == child)
        async with runtime._units(lease.scope) as uow:
            row = await uow.runs.get(child)
        child_deps = runtime._recovery_deps(row, lease.segment_id)
        runtime, _, child_action, _, authority, _ = await admitted_fixture(engine,
            (runtime, None, child_deps, None, scope))
        runtime._clock = lambda: NOW + timedelta(seconds=31)
        await runtime.recover(child)
        async with runtime._units(lease.scope) as uow:
            row = await uow.runs.get(child)
            operation = await OperationRepository(uow.session, uow.scope).get(child_action.prepared.op_id)
        @asynccontextmanager
        async def binding(ref, run, operation, deps):
            assert ref == CHILD, "recovery substituted the deployment SpecRef for the child's"
            raise Observed()
            yield  # pragma: no cover
        recovery = OperationRecovery(runtime._units, CHILD.client_id, authority=authority,
            bind=binding, fence=runtime._fence_recovered, deps=runtime._recovery_deps,
            budget=runtime._budget, spec_ref=runtime._spec_ref, clock=runtime.clock)
        recovery._run_spec_resolver = runtime._resolve_run_spec
        with pytest.raises(Observed):
            await recovery._operation(row, operation)
    runtime_db.run(go)
