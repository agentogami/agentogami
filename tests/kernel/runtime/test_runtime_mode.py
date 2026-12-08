"""T03.23: durable mode at admission, recovery, exposure and dispatch."""

from __future__ import annotations

import json
import hashlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace

import ask_probe_tools  # noqa: F401 - compose imports the registered probe module
import httpx
import mode_probe_tools
import pytest
import runtime_probe_tools  # noqa: F401
from execute_harness import LOOK, Call, CountingBudget, FixedRootScope, Outcome, Probe, Rig, SimulatedCrash, Turn, spec
from execution_backend_harness import ExecutionCase, FakeBackend
from runtime_harness import Ports, RuntimeDb, make_runtime, principal
from task_assembly_harness import TASK_TOOLS, task_config, task_ports
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import AgentSpec, Conflict, ConflictKind, PreparedAction, RunStatus
from agentogami.kernel.compose import Composer
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.gateway.tool_names import wire_name
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.policy.root import RootScopeBinding
from agentogami.kernel.runtime.lifecycle import LEASE_S
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Denied, Minted, Ran, ToolCensus, tool_census

pytestmark = pytest.mark.postgres


def test_runtime_mode_dedupe_and_immutable_admission(runtime_db: RuntimeDb) -> None:
    who = principal(client_id=runtime_db.new_id("client"))
    session = runtime_db.new_id("session")

    async def scenario(engine):
        runtime = make_runtime(engine, Ports(), client_id=who.client_id)
        run_id = await runtime.start(who, session, "hello", "mode-key", mode="chat")
        assert await runtime.start(who, session, "hello", "mode-key", mode="chat") == run_id
        with pytest.raises(Conflict) as refused:
            await runtime.start(who, session, "hello", "mode-key", mode="work")
        assert refused.value.kind is ConflictKind.REQUEST_KEY_REUSED
        with pytest.raises((ValueError, TypeError)):
            await runtime.start(who, session, "hello", "bad-mode", mode="operator")
        return run_id

    run_id = runtime_db.run(scenario)
    assert runtime_db.run_row(run_id)["mode"] == "chat"
    assert len(runtime_db.rows("runs", "client_id = :c", {"c": who.client_id})) == 1
    assert len(runtime_db.rows("run_requests", "client_id = :c", {"c": who.client_id})) == 1


DROPPED = {"mode.workspace", "mode.verify", "run_script", *TASK_TOOLS}
FORGED = {"mode.workspace", "list_tasks", "mode.verify", "run_script"}
OWNERS = {"mode.workspace": "execution", **{name: "tasks" for name in TASK_TOOLS}, "mode.verify": "verification",
          "mode.workspace_notes": "tasks-helper", "run_script": "commands"}
WRITE = "probe.write"
SIMILAR = "mode.workspace_notes"
CHAT_TOOLS = {LOOK, WRITE, SIMILAR, "probe.blocked", "probe.retry", "probe.poll", "probe.defer",
              "read_artifact", "search_artifact"}


@dataclass
class ModeProbe(Probe):
    census: ToolCensus = field(default_factory=ToolCensus)


class ModeBackend(FakeBackend):
    async def run(self, request, limits):
        result = await super().run(request, limits)
        self.rig.probe.census.ran("run_script", authorized_action())
        return result


def mode_rig(db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[ExecutionCase, ToolCensus]:
    from agentogami.capabilities.catalog import CATALOG as SHIPPED_CATALOG
    from agentogami.capabilities.tasks.descriptor import descriptor as tasks_descriptor
    case = ExecutionCase(db, "isolated")
    rig = case.rig
    raw = spec(tools=("runtime_probe_tools", "ask_probe_tools"), profile="act").model_dump(mode="json")
    raw["audience"] = "internal"  # 04.59: this fixture exercises governed execution in both modes
    raw["capabilities"] = {name: {} for name in mode_probe_tools.CATALOG}
    raw["capabilities"]["tasks"] = task_config()
    raw["policy"]["approvals"] = {name: {"reviewers": {"role": "supervisor"}} for name in (WRITE, "run_script")}
    census = ToolCensus()
    rig.agent = AgentSpec.model_validate(raw)
    rig.allowed_tools = frozenset(CHAT_TOOLS | DROPPED)
    rig.scopes = frozenset({"tools.read", "tools.write", "tools.execute", "tasks.read", "tasks.write"})
    rig.observer = census
    rig.probe = ModeProbe(census=census)
    rig.census = type(rig.census)([
        Turn(calls=tuple(Call(name, {} if name == "list_tasks" else {"key": "forged"})
                         for name in sorted(FORGED - {"run_script"}))
             + (Call("run_script", {"name": "report"}), Call(LOOK, {"key": "allowed"}),
                Call(SIMILAR, {"key": "notes"}))),
        Turn(calls=(Call(WRITE, {"key": "resource"}),)),
    ])
    case.backend = ModeBackend(rig)
    case.binding = replace(case.binding, backend=case.backend)

    # Existing Rig injection supplies the real provider, budget, fence, authority and
    # backend. Add only the host's catalog/root and assemble-before-root ordering:
    # ownership comes from Composer, never from the expected OWNERS literal below.
    initialize, register = Composer.__init__, Composer.register

    # Observe the actual native callback, preserving every original declaration,
    # preparation hook and guarded store. No synthetic Tasks binding is issued.
    original_build = tasks_descriptor.build
    def observed_tasks(ctx):
        parts = original_build(ctx)
        original_list = next(binding.fn for binding in parts.tools if binding.spec.name == "list_tasks")
        async def listed(action, context):
            result = await original_list(action, context)
            rig.probe.looked.append((action.prepared.call_key[1], "task"))
            census.ran("list_tasks", action)
            return result
        return parts.model_copy(update={"tools": tuple(binding.model_copy(update={"fn": listed})
            if binding.spec.name == "list_tasks" else binding for binding in parts.tools)})
    monkeypatch.setattr(tasks_descriptor, "build", observed_tasks)

    def initialize_mode(composer, **kwargs):
        kwargs.update(catalog={**mode_probe_tools.CATALOG, "tasks": SHIPPED_CATALOG["tasks"]},
                      client_root=Path(__file__).parent)
        task_ports(kwargs, config=task_config(), artifact_root=tmp_path / "task-artifacts")
        initialize(composer, **kwargs)

    async def register_mode(composer, agent):
        reference = await register(composer, agent)
        assembled = await composer.assemble(reference)
        composer.check(assembled.engine)
        tools, owners = composer._assembled_tools(reference)
        assert dict(owners) == OWNERS
        case.tools = tools
        if rig.root_scope is None:
            rig.root_scope = RootScopeBinding(agent.policy, tools, rig.limits, 3600.0, capability_of=owners)
        return reference

    monkeypatch.setattr(Composer, "__init__", initialize_mode)
    monkeypatch.setattr(Composer, "register", register_mode)

    async def read(prepared: PreparedAction) -> str:
        census.record(Ran(LOOK, run_id=prepared.call_key[0], tool_call_id=prepared.call_key[1]))
        return "ordinary read result"

    rig.probe.on_look = read
    return case, census


def assert_mode_census(
    rig: Rig, outcome: Outcome, census: ToolCensus, count: int, *, execution=None,
) -> None:
    view = rig.db.run(lambda engine: tool_census(
        SqlUnitOfWorkFactory(engine), outcome.lease.scope, outcome.lease.run_id, census,
    ))
    assert len(view.connector_invocations) == count
    if execution is None:
        assert len(view.records) == count
        assert view.mismatches() == []
        return
    # The stage-2 view joins READ audits only. Keep its exact token/call checks
    # for all invocations, and join EXECUTE to its durable record instead.
    normalized = ToolCensus()
    normalized.events = list(view.events)
    assert normalized.check(view.messages) == []
    assert len(view.records) == count - 1
    for invocation in view.connector_invocations:
        [minted] = [event for event in normalized.of(Minted) if event.token == invocation.token]
        if invocation.tool == "run_script":
            assert (minted.run_id, minted.tool_call_id, minted.tool_name, minted.digest) == (
                execution["run_id"], execution["tool_call_id"], execution["tool"], execution["digest"],
            )
            assert execution["status"] == "succeeded"
        else:
            audit = view.records[invocation.token].audit
            assert (audit.run_id, audit.tool_call_id, audit.tool, audit.digest) == (
                minted.run_id, minted.tool_call_id, minted.tool_name, minted.digest,
            )


def restart_mode_run(case: ExecutionCase, run_id: str) -> Outcome:
    rig = case.rig
    async def scenario(engine: AsyncEngine) -> Outcome:
        async with httpx.AsyncClient(transport=rig.census) as client:
            # Fresh runtime with Work defaults and a broad root port: recovery must use stored Chat scope.
            rig.root_scope = FixedRootScope(rig.allowed_tools, rig.limits)
            runtime = await rig.wired(engine, client, execution=case.binding, authority=case.authority)
            rig.clock.advance(LEASE_S + 1.0)
            assert await runtime.recover(run_id) is RunStatus.INTERRUPTED
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("worker-restarted", 1)
            assert lease.run_id == run_id
            try:
                await runtime.execute(lease)
            except Exception as error:
                return Outcome(lease, error)
            return Outcome(lease, None)

    return rig.db.run(scenario)


def selected_chat_through_host(case, tmp_path, restart):
    """Real ASGI admission, file selection, native runtime and guarded composition.

    The container only holds the real dependencies built by the existing rig;
    no mode, ownership, runtime, policy or dispatch method is replaced.
    """
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.product import ProductServices

    rig = case.rig

    def forbidden_artifact(*args, **kwargs):
        pytest.fail("session mode selection invoked the artifact store")

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as model:
            runtime = await rig.wired(engine, model, budget_type=CountingBudget,
                crash_after_frontier=restart, execution=case.binding, authority=case.authority)
            token = "session-mode-host-fake-token-0530"
            auth = Authenticator([(hashlib.sha256(token.encode()).digest(), rig.principal())])
            # The one app also constructs credential/attachment routes. Mode
            # selection disables credentials and must not use the artifact store.
            # bootstrap gives the host a separate binding-lock pool (bootstrap.py:160).
            units = SqlUnitOfWorkFactory(engine)
            units._binding_units = SqlUnitOfWorkFactory(engine)
            container = SimpleNamespace(client=SimpleNamespace(deploy=SimpleNamespace(credentials=None)),
                runtime=runtime, root_scope=rig.root_scope, clock=rig.clock, _spec_routes=None, _brain_services=None,
                host=SimpleNamespace(units=units,
                    artifacts=SimpleNamespace(put=forbidden_artifact, open=forbidden_artifact,
                                              collect_unreferenced=forbidden_artifact),
                    settings=SimpleNamespace(max_body_bytes=1_048_576)))
            app = create_app(container, auth, products=ProductServices(tmp_path / "workspaces"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                headers = {"Authorization": "Bearer " + token}
                made = await api.post("/api/workspaces", json={}, headers=headers)
                assert made.status_code == 201, made.text
                workspace = made.json()["workspace_id"]
                rig.session_id = f"brain:{workspace}"
                endpoint = f"/api/workspaces/{workspace}/sessions/{rig.session_id}/mode"
                assert (await api.put(endpoint, json={"selected_mode": "chat"}, headers=headers)).status_code == 200
                started = await api.post(f"/api/sessions/{rig.session_id}/runs", headers=headers,
                    json={"input": "hello", "request_key": "selected-chat"})
                assert started.status_code == 202, started.text
                run_id = started.json()["run_id"]
                # Busy selection changes only the next run; execute must retain Chat.
                assert (await api.put(endpoint, json={"selected_mode": "work"}, headers=headers)).status_code == 200
                [lease] = await runtime.claim("mode-host-worker", 1)
                assert lease.run_id == run_id
                try:
                    await runtime.execute(lease)
                except (Exception, SimulatedCrash) as error:
                    return Outcome(lease, error)
                return Outcome(lease, None)
    return rig.db.run(scenario)


@pytest.mark.parametrize("entry", ["runtime", "host-selected"], ids=["runtime", "host-selected"])
@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart-after-frontier"])
def test_chat_run_cannot_see_or_call_execute_workspace_or_task_tool(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, restart: bool, tmp_path: Path, entry: str,
) -> None:
    """The actual offline provider forges hidden calls in an act composition with a usable backend.

    The EXECUTE owner is ordinary `commands`; three READ tools prove 's exact
    capability exclusions. A similarly named tool from `tasks-helper` stays usable.
    """
    case, census = mode_rig(runtime_db, monkeypatch, tmp_path)
    rig = case.rig
    outcome = (selected_chat_through_host(case, tmp_path, restart) if entry == "host-selected" else
        rig.execute(mode="chat", budget_type=CountingBudget, crash_after_frontier=restart,
                    execution=case.binding, authority=case.authority))
    run_id = outcome.lease.run_id
    if restart:
        assert isinstance(outcome.error, SimulatedCrash)
        assert len(rig.census.requests) == 1 and rig.probe.looked == []
        assert runtime_db.run_row(run_id)["mode"] == "chat"
        outcome = restart_mode_run(case, run_id)
        assert outcome.lease.generation > 1
    assert outcome.error is None
    assert rig.result(run_id).status is RunStatus.WAITING_APPROVAL
    assert runtime_db.run_row(run_id)["mode"] == "chat"
    assert set(runtime_db.run_row(run_id)["scope"]["allowed_tools"]) == CHAT_TOOLS
    assert sorted(value for _, value in rig.probe.looked) == ["allowed", "notes"]
    assert case.backend.calls == case.backend.before == case.backend.lookups == []
    assert len(rig.census.requests) == 2
    # 05.15/05.31: typed outputs never enter the checked dispatch tool surface.
    assert {tool.name for tool in case.tools}.isdisjoint({"final_result", "recommend_work"})
    for request in rig.census.requests:
        definitions = json.loads(request.body)["tools"]
        # W8: Chat is offered the tools Chat can use and nothing else; a call to a dropped tool is still refused (the
        # denials above), and no kernel note names tools that are not listed.
        # The request body holds the wire form of a dotted name (`probe.write` goes out as `probe_write`)
        assert {tool["name"] for tool in definitions} == {wire_name(name) for name in CHAT_TOOLS} | {"final_result", "recommend_work"}
        assert "not usable in chat mode" not in json.dumps(json.loads(request.body)["messages"])
        recommendation = next(tool for tool in definitions if tool["name"] == "recommend_work")["input_schema"]
        assert recommendation["type"] == "object" and recommendation["additionalProperties"] is False
        assert set(recommendation["properties"]) == {"required_capability"}
        assert recommendation["required"] == ["required_capability"]
        assert recommendation["properties"]["required_capability"]["enum"] == [
            "commands", "execution", "tasks", "verification",
        ]
    assert {event.tool_name for event in census.of(Denied)} == FORGED
    assert {event.tool_name for event in census.of(Minted)} == {LOOK, SIMILAR}
    assert_mode_census(rig, outcome, census, 2)
    operations = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    approvals = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert [row["tool"] for row in operations] == [WRITE]
    assert len(approvals) == 1 and approvals[0]["status"] == "pending"
    assert approvals[0]["op_id"] == operations[0]["op_id"]
    denied = [e for e in rig.events(run_id) if e["type"] == "tool.denied"]
    assert len(denied) == 4 and {e["payload"]["tool"] for e in denied} == FORGED
    assert len([e for e in rig.events(run_id) if e["type"] == "approval.requested"]) == 1
    assert not [e for e in rig.events(run_id) if e["type"] in {"operation.admitted", "operation.attempt"}]
    assert runtime_db.rows("reservations", "run_id = :r AND purpose = 'tool'", {"r": run_id}) == []


def test_work_mode_defaults_keep_real_capability_tool_controls(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    case, census = mode_rig(runtime_db, monkeypatch, tmp_path)
    rig = case.rig
    outcome = rig.execute(execution=case.binding, authority=case.authority)
    assert outcome.error is None
    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["mode"] == "work"
    assert sorted(value for _, value in rig.probe.looked) == ["allowed", "notes", "task", "verify", "workspace"]
    assert rig.result(run_id).status is RunStatus.WAITING_APPROVAL
    assert case.backend.calls == []
    [approval] = case.approvals(run_id)
    assert approval["tool"] == "run_script" and approval["status"] == "pending"

    async def approve(engine):
        async def decided(run, scope):
            pass
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), case.authority, tools=case.tools,
                                    clock=rig.clock, approvals_decided=decided)
        actor = rig.principal().model_copy(update={"subject_id": "reviewer"})
        await service.decide(approval["approval_id"], actor, "approve", approval["revision"])

    runtime_db.run(approve)
    case.resume(run_id)
    assert rig.result(run_id).status is RunStatus.WAITING_APPROVAL
    assert len(case.backend.calls) == 1
    assert case.backend.calls[0][0].argv == ("report", "report")
    [before] = case.backend.before
    assert before[0]["status"] == "admitted" and before[1]["status"] == "consumed"
    assert before[2]["status"] == "held" and before[3].prepared.tool == "run_script"
    assert sorted(value for _, value in rig.probe.looked) == ["allowed", "notes", "task", "verify", "workspace"]
    operations = {row["tool"]: row for row in case.operations(run_id)}
    assert operations["run_script"]["effect"] == "execute" and operations["run_script"]["status"] == "succeeded"
    assert operations[WRITE]["status"] == "awaiting_approval"
    assert {row["tool"]: row["status"] for row in case.approvals(run_id)} == {"run_script": "consumed", WRITE: "pending"}
    assert len(rig.census.requests) == 2
    for request in rig.census.requests:
        definitions = json.loads(request.body)["tools"]
        # 05.15 adds data-only question output alongside the exact Work function surface.
        # W8: Work lists its own tools; recommend_work is for Chat (Work already holds what it would ask for).
        # The request body holds the wire form of a dotted name (`probe.write` goes out as `probe_write`)
        assert {tool["name"] for tool in definitions} == {wire_name(name) for name in CHAT_TOOLS | DROPPED} | {"final_result"}
        question = next(tool for tool in definitions if tool["name"] == "final_result")["input_schema"]
        assert question["type"] == "object" and set(question["properties"]) == {"questions"}
    assert not census.of(Denied)
    assert {event.tool_name for event in census.of(Minted)} == {*FORGED, LOOK, SIMILAR}
    [admitted] = [event for event in rig.events(run_id) if event["type"] == "operation.admitted"]
    [attempt] = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    [finished] = [event for event in rig.events(run_id) if event["type"] == "operation.outcome"]
    assert admitted["op_id"] == attempt["op_id"] == finished["op_id"] == operations["run_script"]["op_id"]
    assert_mode_census(rig, outcome, census, 6, execution=operations["run_script"])
