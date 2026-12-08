"""04.64 sealed host composition: no production depth/profile activation."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from pydantic_ai.messages import RetryPromptPart

from agentogami.contracts import AgentSpec, Limits, RunStatus
from agentogami.hosts.worker import Worker
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.testing.census import ToolCensus
from agentogami.testing.fakes.web_http import URL, WebSecrets, web_http_fixture
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import Authority

pytestmark = pytest.mark.postgres

REPORT = {"summary": "Supported finding", "sources": [{"url": URL, "title": "Offline source"}]}
WEB = frozenset({"web_fetch", "web_search"})


async def sealed_search(engine, rig, mode, *, waiter=None, child_requests=10):
    """Actual pinned web assembly + 04.61 policy; private fixture grants depth one."""
    assert importlib.util.find_spec("agentogami.hosts.deep_search"), "governed deep-search binding is missing"
    from agentogami.hosts.deep_search import bind_deep_search
    from agentogami.hosts.delegation import _Child, _DelegationPolicy
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.delegation.config import DelegationConfig
    from agentogami.capabilities.deep_search.report import report_instructions
    from agentogami.kernel.compose.composer import _tool_authority

    async with httpx.AsyncClient(transport=rig.census) as client:
        runtime = await rig.wired(engine, client, authority=Authority(rig))
        runtime._run_spec_resolver = resolve_run_spec
        composer = runtime._assembler
        composer._catalog = CATALOG
        composer._client_root = Path(__file__).resolve().parents[3] / "examples" / "assist_minimal"
        composer._secrets = WebSecrets()
        raw = spec(tools=()).model_dump(mode="json")
        raw.update(name="fixed-web-child", version="2.0.0", capabilities={"web": {}}, instructions=report_instructions())
        child_ref = await composer.register(AgentSpec.model_validate(raw))
        child = await composer.assemble(child_ref)
        surface = composer._assembled_surface(child_ref, engine=child.engine)
        limits = Limits(model_requests=child_requests, tool_calls=10, active_time_s=60.0, policy_denials=3, spend=2_000_000)
        config = DelegationConfig(allowed_specs=(child_ref,), max_concurrent=1, sublimit=limits, timeout_s=30.0)
        # The same existing private policy as 04.61; no validation rule is removed.
        policy = _DelegationPolicy(runtime._spec_ref, config, 1,
            (_Child(child_ref, limits, 0, 30.0, surface.tools,
                    tuple(_tool_authority(tool) for tool in surface.tools), frozenset()),), frozenset(), composer._units)
        declaration, sdk, authorization = bind_deep_search(runtime, composer, child_ref,
            child_engine=child.engine, policy=policy, authority=Authority(rig), waiter=None if waiter is None else waiter(runtime))
        composer._deep_search = lambda: (declaration, sdk)
        runtime._child_authorize = authorization
        # A child retains its preassembled web-only surface. Parent gets only the
        # kernel-owned fixed-target binding via the explicit private fixture port.
        class Pinned:
            async def assemble(self, requested):
                return child if requested == child_ref else await composer.assemble(requested)
        runtime._assembler = Pinned()
        root = await runtime.start(rig.principal(), rig.session_id, "private parent history", "search-parent", mode=mode)
        worker = Worker(runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.05, drain_s=0)
        worker.start()
        try:
            async def ended():
                while True:
                    result = await runtime.result(root, rig.principal())
                    if result.status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.NEEDS_RECONCILIATION} and not worker.running:
                        return result
                    await asyncio.sleep(.02)
            result = await asyncio.wait_for(ended(), 15)
        finally:
            await worker.stop()
        if result.status is RunStatus.CANCELLED:
            # The worker fences a remotely cancelled call before outcome COMMIT.
            # Reuse the real scanner/recovery path to observe its durable child;
            # no terminal status, operation or receipt is manufactured here.
            from agentogami.hosts.scanner import Scanner
            from agentogami.kernel.dispatch.reconciliation import OperationRecovery
            recovery = OperationRecovery(runtime._units, rig.client_id,
                authority=composer._authority, bind=composer.recovery_binding,
                fence=runtime._fence_recovered, deps=runtime._recovery_deps,
                budget=rig.budget, spec_ref=runtime._spec_ref, clock=rig.clock,
                _run_spec_resolver=runtime._resolve_run_spec)
            await Scanner(runtime, reconcile=recovery.reconcile_admitted).scan_once()
        return root, result, declaration, sdk, runtime, child_ref


@pytest.mark.parametrize("mode", ["chat", "work"])
@pytest.mark.parametrize("attack", [None, "probe.write", "run_in_sandbox", "delegate"])
def test_deep_search_child_is_read_only(runtime_db, mode, attack):
    child_turns = ([Turn(calls=(Call(attack, {}, id="forbidden-child-call"),))] if attack else [])
    child_turns += [Turn(calls=(Call("web_fetch", {"url": URL}, id="web-fact"),)),
                    Turn(calls=(Call("web_search", {"query": "offline finding"}, id="web-search"),)),
                    Turn(text=json.dumps(REPORT))]
    rig = Rig(runtime_db, [Turn(calls=(Call("deep_search", {"input": "public research question"}, id="search-1"),)),
                          *child_turns, Turn(text="parent done")], tools=(), scopes=frozenset(),
              allowed_tools=WEB | {"deep_search"}, observer=ToolCensus())
    from agentogami.capabilities.web.descriptor import descriptor
    with web_http_fixture(descriptor, rig.observer):
        parent, result, declaration, sdk, _, child_ref = runtime_db.run(lambda engine: sealed_search(engine, rig, mode))
    assert result.status is RunStatus.COMPLETED
    [child] = runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})
    assert child["scope"]["allowed_tools"] == sorted(WEB) and child["scope"]["depth"] == 1
    assert child["mode"] == mode and child["spec_hash"] == child_ref.spec_hash
    assert child["session_id"] != rig.session_id and child["deadline"] <= rig.deadline
    assert runtime_db.rows("operations", "run_id=:r", {"r": child["run_id"]}) == []
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": parent})
    assert operation["tool"] == "deep_search" and operation["effect"] == "write_reconcilable"
    assert operation["args"] == {"input": "public research question"}
    assert operation["receipt"]["model_result"]["output"] == REPORT
    assert sdk.tool_def.sequential and declaration.untrusted
    requests = [request.body.decode() for request in rig.census.requests]
    assert "private parent history" not in "".join(requests[1:-1])
    for body in requests[1:-1]:
        definitions = json.loads(body).get("tools", [])
        offered = {item["name"] for item in definitions}
        # Issue #103 / the child is a customer-audience agent (the default), so it is offered no question card;
        # it retains web-only READ authority.
        assert offered == WEB
        assert "OUTPUT CONTRACT (machine-validated)" in body
    assert '<untrusted_tool_result source="deep_search">' in str(json.loads(requests[-1]))
    assert '<untrusted_tool_result source="web_fetch">' in str([json.loads(body) for body in requests[2:-1]])
    refusals = [part for message in rig.stored(child["run_id"]) for part in message.parts
                if isinstance(part, RetryPromptPart) and part.tool_call_id == "forbidden-child-call"]
    assert len(refusals) == bool(attack)
    if attack:
        assert "Unknown tool name" in str(refusals[0].content)
    [root_budget] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": parent})
    assert root_budget["model_requests"] == len(requests)
    assert runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": child["run_id"]}) == []
    from agentogami.kernel.state.namespace_schemas import namespace_translation
    tasks_schema = namespace_translation(runtime_db.schema.url)["cap_tasks"]
    assert runtime_db.execute(f'SELECT count(*) FROM "{tasks_schema}".tasks WHERE client_id=:c', {"c": rig.client_id}) == [(0,)]
    exec_schema = namespace_translation(runtime_db.schema.url)["cap_exec"]
    assert runtime_db.execute(f'SELECT count(*) FROM "{exec_schema}".journal WHERE client_id=:c', {"c": rig.client_id}) == [(0,)]


def test_deep_search_native_callback_rejects_direct_invocation_and_shadowing():
    from types import ModuleType, SimpleNamespace
    from agentogami.contracts import GuardViolation, SpecRef, SpecRejected, ToolBinding
    from agentogami.kernel.compose.tools import collect_bindings
    from agentogami.kernel.dispatch.children import deep_search_binding
    from agentogami.testing.db import run_async
    from unittest.mock import patch
    ref = SpecRef(client_id="fixture", name="web-child", version="1", spec_hash="pinned")
    declaration, sdk = deep_search_binding(spec_ref=ref, starter=None, lookup=None, child_scope=None, waiter=None)
    with pytest.raises(GuardViolation, match="without an action"):
        run_async(sdk.function(SimpleNamespace(tool_call_id="forged", deps=None)))
    module = ModuleType("deep_search_shadow_probe")
    async def forbidden(action, ctx):
        raise AssertionError("client cannot shadow the kernel binding")
    module.deep_search = ToolBinding(spec=declaration, fn=forbidden)
    with patch.dict("sys.modules", {module.__name__: module}), pytest.raises(SpecRejected, match="kernel reserves"):
        collect_bindings([module.__name__])


def test_deep_search_prepared_operation_binds_fixed_child_snapshot():
    from agentogami.contracts import Principal, RunIdentity, SpecRef
    from agentogami.kernel.dispatch.children import deep_search_binding
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    from agentogami.testing.db import run_async
    first = SpecRef(client_id="fixture", name="web-child", version="1", spec_hash="first-snapshot")
    identity = RunIdentity(principal=Principal(client_id="fixture", tenant_id="tenant", subject_id="owner",
        kind="user", scopes=frozenset()), acting_as=None, session_id="session", run_id="parent",
        segment_id="segment", root_run_id="parent", parent_run_id=None, policy_revision=1, generation=1)
    async def prepared(ref):
        declaration, _ = deep_search_binding(spec_ref=ref, starter=None, lookup=None, child_scope=None, waiter=None)
        return await prepare_write(identity, declaration, tool_call_id="same-call", args={"input": "same question"},
            context=ClientToolContext(deps=None))
    original = run_async(prepared(first))
    retargeted = run_async(prepared(first.model_copy(update={"spec_hash": "second-snapshot"})))
    assert original.resource_key != retargeted.resource_key, "hidden child snapshot is absent from committed operation binding"
    assert original.digest != retargeted.digest


@pytest.mark.parametrize("mode", ["chat", "work"])
@pytest.mark.parametrize("cancel", [False, True])
def test_deep_search_native_f3_observes_terminal_child_without_respawn(runtime_db, mode, cancel):
    from agentogami.capabilities.web.descriptor import descriptor
    from agentogami.testing.fakes.connector import ResponseLost
    physical, guard_checks = [], []
    def lose_reply(runtime):
        async def wait(deps, child_id):
            result = await runtime._wait_child(deps, child_id)
            physical.append((child_id, result["status"]))
            from agentogami.contracts import Conflict, GuardViolation
            from agentogami.kernel.dispatch.capability import authorized_action
            from agentogami.kernel.policy import scope_of
            action = authorized_action()
            assert action is not None and action.prepared.tool == "deep_search"
            async with runtime._units(scope_of(deps.identity.principal)) as uow:
                child = await uow.runs.get(child_id)
                child_ref = await runtime._resolve_run_spec(uow, child)
                parent_row = await uow.runs.get(deps.identity.run_id)
                from dataclasses import replace
                changed_ref = child_ref.model_copy(update={"spec_hash": "not-the-committed-child"})
                changed = replace(runtime._child_authorize, allowed_specs=(changed_ref,))
                with pytest.raises(GuardViolation, match="fixed child pin"):
                    await changed(uow, parent_row, deps, action, changed_ref)
            with pytest.raises(GuardViolation, match="arguments differ"):
                await runtime.start_child(deps, action, child_ref, "changed input", child.scope)
            with pytest.raises(Conflict):
                await runtime.start_child(deps, action, child_ref.model_copy(update={"version": "changed"}),
                    child.input, child.scope)
            forged = action.model_copy(update={"prepared": action.prepared.model_copy(update={
                "call_key": (deps.identity.run_id, "not-an-admitted-call")})})
            with pytest.raises(GuardViolation, match="committed dispatch admission"):
                await runtime.start_child(deps, forged, child_ref, child.input, child.scope)
            assert await runtime.start_child(deps, action, child_ref, child.input, child.scope) == child_id
            guard_checks.append(child_id)  # assertions in a tool must not be swallowed by recovery
            if cancel:
                from runtime_harness import Ports, make_runtime
                remote = make_runtime(engine_for_cancel[0], Ports(), client_id=rig.client_id)
                await remote.cancel(deps.identity.run_id, rig.principal())
            raise ResponseLost("terminal child reply lost after durable effect")
        return wait
    rig = Rig(runtime_db, [Turn(calls=(Call("deep_search", {"input": "public research question"}, id="search-1"),)),
                          Turn(calls=(Call("web_fetch", {"url": URL}),)), Turn(text=json.dumps(REPORT)),
                          Turn(text="parent done")], tools=(), scopes=frozenset(),
              allowed_tools=WEB | {"deep_search"}, observer=ToolCensus())
    engine_for_cancel = []
    async def go(engine):
        engine_for_cancel.append(engine)
        # The exact kernel callback runs; only its private child reply transport
        # loses a response, after real admission/execution/terminal checkpoint.
        parent, result, declaration, sdk, runtime, child_ref = await sealed_search(engine, rig, mode, waiter=lose_reply)
        surface = runtime._agent_check.__self__._assembled_surface(runtime._spec_ref)
        assert surface.callbacks.get("deep_search") is sdk.function, "deep-search native callback missing from checked surface"
        from agentogami.contracts import LookupFound, LookupIndeterminate
        from sqlalchemy import select
        from agentogami.kernel.state import tables
        async with engine.connect() as conn:
            op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == parent))).mappings().one()
        # Generic delegate lookup may not observe this operation. The registered
        # deep-search lookup is exact in tool/version/effect and fixed child pin.
        assert isinstance(await runtime._lookup_child(rig.client_id, op["op_id"]), LookupIndeterminate)
        assert isinstance(await runtime._lookup_child(rig.client_id, op["op_id"], tool=declaration,
            spec_ref=child_ref.model_copy(update={"version": "wrong"})), LookupIndeterminate)
        assert isinstance(await declaration.lookup_outcome(op["op_id"], None), LookupFound)
        return parent, result
    with web_http_fixture(descriptor, rig.observer):
        parent, result = runtime_db.run(go)
    assert result.status is (RunStatus.CANCELLED if cancel else RunStatus.COMPLETED)
    [child] = runtime_db.rows("runs", "parent_run_id=:p", {"p": parent})
    assert physical == [(child["run_id"], "completed")]
    assert guard_checks == [child["run_id"]], "fixed-child admission attacks did not all reach their assertions"
    [operation] = runtime_db.rows("operations", "run_id=:p", {"p": parent})
    assert operation["status"] == "succeeded" and operation["receipt"]["model_result"]["output"] == REPORT
    attempts = [row for row in runtime_db.events(parent) if row["type"] == "operation.attempt"]
    assert [row["payload"].get("purpose", "tool") for row in attempts] == ["tool", "lookup"]
    assert len({row["attempt_id"] for row in attempts}) == 2


@pytest.mark.parametrize("ending", ["invalid", "partial"])
def test_deep_search_result_withholds_invalid_text_and_keeps_typed_partial(runtime_db, ending):
    from agentogami.capabilities.web.descriptor import descriptor
    raw = json.dumps(REPORT) if ending == "partial" else "unvalidated child text with invented citations"
    child_turns = ([Turn(text=raw, calls=(Call("web_fetch", {"url": URL}),))] if ending == "partial" else
                   [Turn(calls=(Call("web_fetch", {"url": URL}),)), Turn(text=raw)])
    rig = Rig(runtime_db, [Turn(calls=(Call("deep_search", {"input": "public research question"}),)),
                          *child_turns, Turn(text="parent done")], tools=(), scopes=frozenset(),
              allowed_tools=WEB | {"deep_search"}, observer=ToolCensus())
    with web_http_fixture(descriptor, rig.observer):
        parent, result, *_ = runtime_db.run(lambda engine: sealed_search(engine, rig, "chat",
            child_requests=1 if ending == "partial" else 10))
    assert result.status is RunStatus.COMPLETED
    [operation] = runtime_db.rows("operations", "run_id=:p", {"p": parent})
    output = operation["receipt"]["model_result"]
    assert output["output"] is None
    if ending == "partial":
        assert output["status"] == "limit_reached" and output["partial"] == REPORT
        assert output["limit_reason"] == "model_requests"
    else:
        assert output["status"] == "failed" and output["partial"] is None
        assert raw not in str(output) + str(json.loads(rig.census.requests[-1].body))
