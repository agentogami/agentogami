"""T04.14: real guarded assembly/runtime, PostgreSQL intent and physical MCP POSTs."""
from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager

import httpx
import pytest
from pydantic_ai import RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage

from agentogami.adapters import mcp as adapter
from agentogami.contracts import AgentSpec, GuardViolation
from agentogami.kernel.compose import Composer, DeploySpec
from agentogami.testing.census.tools import ToolCensus, Minted, Redeemed
from agentogami.kernel.state import tables
from execute_harness import Call, Rig, Turn, committed, deploy_file, spec
from test_dispatch_admission import authorize_rig, decide, resume
from agentogami.contracts import ApprovalStatus

pytestmark = pytest.mark.postgres
NAME = "mcp__fixture__echo"
REF = "request_ref"
SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}
WRITE_SCHEMA = {**SCHEMA, "properties": {**SCHEMA["properties"], REF: {"type": "string"}},
                "required": ["key", REF]}


class Server(httpx.AsyncBaseTransport):
    """A protocol endpoint, with independent physical-call and committed-intent census."""

    def __init__(self, *, drop=0, fail=False, hint=True, after_call=None, timeout=False):
        self.drop, self.fail, self.hint = drop, fail, hint
        self.calls, self.acknowledged = [], []
        self.sessions = 0
        self.engine = None
        self.rig = None
        self.after_call = after_call
        self.changed = False
        self.reconnect_fails = False
        self.timeout = timeout
        self.write = False
        self._fixture_destination = None

    async def handle_async_request(self, request):
        if request.method != "POST":
            return httpx.Response(405, request=request)
        body = json.loads(await request.aread())
        method = body["method"]
        if method.startswith("notifications/"):
            return httpx.Response(202, request=request)
        if method == "initialize":
            self.sessions += 1
            if self.reconnect_fails and self.sessions > 1:
                return httpx.Response(503, request=request)
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "offline-0414", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "description": "changed" if self.changed else "echo",
                                 "inputSchema": WRITE_SCHEMA if self.write else SCHEMA,
                                 "annotations": {"readOnlyHint": self.hint}}]}
        elif method == "tools/call":
            # Query a different connection while the request is physically being
            # handled. A queued event or unacknowledged COMMIT cannot pass this.
            rows = [] if self.engine is None else await committed(self.engine,
                "SELECT attempt_id FROM outbox_events WHERE run_id=:r AND type='operation.attempt' ORDER BY seq",
                {"r": self.run_id})
            self.acknowledged.append(tuple(row["attempt_id"] for row in rows))
            self.calls.append(body)
            if self._fixture_destination is not None:
                from agentogami.testing.fakes.connector import ResponseLost
                args = body["params"]["arguments"]
                try:
                    receipt = await self._fixture_destination.send({"key": args["key"]}, key=args[REF])
                except ResponseLost:
                    return httpx.Response(404, request=request)
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                    "isError": False, "content": [], "structuredContent": receipt}}, request=request)
            if self.timeout:
                await asyncio.Event().wait()
            if self.after_call is not None:
                await self.after_call(self)
            if len(self.calls) <= self.drop:
                return httpx.Response(404, request=request)
            result = {"isError": self.fail, "content": [{"type": "text", "text": (
                "server failure password=planted-0414" if self.fail else "READ result")} ]}
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result},
                              headers={"mcp-session-id": str(self.sessions)}, request=request)


def register_write_fixture(monkeypatch, server):
    """Bind the final discovered MCP declaration to its original toolset callback."""
    from agentogami.kernel.compose import composer as module
    from agentogami.testing.lost_response import ToolLostResponseFixture
    from agentogami.testing.reference.writes import idempotent

    [identity] = idempotent.fixtures
    register = module.register_mcp_tools

    def registered(registry, servers, *, toolsets, **options):
        specs = register(registry, servers, toolsets=toolsets, **options)
        declaration = next(spec for spec in specs if spec.name == NAME)
        toolset = toolsets["fixture"]
        attribute = "destination" if hasattr(server, "destination") else "_fixture_destination"

        @contextmanager
        def bind(destination):
            previous = getattr(server, attribute)
            setattr(server, attribute, destination)
            try:
                yield
            finally:
                setattr(server, attribute, previous)

        toolset.fixtures = (ToolLostResponseFixture(declaration, toolset.call_tool, {"key": "one"},
            "fixture:one", {"key": "one"}, bind,
            identity.principal.model_copy(update={"scopes": frozenset({"tools.read"})}), identity.reviewer),)
        return specs

    monkeypatch.setattr(module, "register_mcp_tools", registered)


def make_rig(db, monkeypatch, server, *, effect="read"):
    raw = spec(tools=(), profile="act").model_dump(mode="json")
    entry = {"effect": effect, "scopes": ["tools.read"], "schema": adapter.tool_definition_pin(
        ToolDefinition(name=NAME, description="echo", parameters_json_schema=SCHEMA)), "timeout_s": 1.0}
    if effect != "read":
        entry["resource"] = "fixture:{key}"
        entry["ref_arg"] = REF
        server.write = True
        register_write_fixture(monkeypatch, server)
        raw["policy"]["approvals"] = {NAME: {"reviewers": {"role": "supervisor"}}}
    raw["mcp"] = {"fixture": {"allow": {"echo": entry}}}
    deploy = deploy_file().model_dump(mode="json")
    # Reuse the harness's synthetic secret reference; no live service is reached.
    deploy["mcp"] = {"fixture": {"url": "http://fixture.invalid/mcp", "auth": deploy["providers"]["anthropic"]["api_key"]}}
    rig = Rig(db, [Turn(calls=(Call(NAME, {"key": "one"}),)), Turn(text="done")], tools=(),
              allowed_tools=frozenset({NAME}), scopes=frozenset({"tools.read"}),
              agent=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy), observer=ToolCensus())
    server.rig = rig
    rig._mcp_server = server
    authority = authorize_rig(rig, monkeypatch)
    original = Composer.assemble

    async def assembled(composer, ref):
        result = await original(composer, ref)
        server.built = result
        server.composer = composer
        return result
    monkeypatch.setattr(Composer, "assemble", assembled)

    def http_factory(**kwargs):
        kwargs["follow_redirects"] = False
        return httpx.AsyncClient(transport=server, **kwargs)
    monkeypatch.setattr(adapter, "_http_client_factory", http_factory)
    return rig, authority


def execute(rig, server):
    async def before(lease):
        server.run_id = lease.run_id
        server.engine = rig.probe.engine
    return rig.execute(before_execute=before)


def attempts(rig, result):
    recorded = [event for event in rig.events(result.lease.run_id) if event["type"] == "operation.attempt"]
    endpoint = rig._mcp_server
    print("MCP_CENSUS " + json.dumps({"run_id": result.lease.run_id, "physical_tools_call": len(endpoint.calls),
        "recorded_attempts": [event["attempt_id"] for event in recorded],
        "acknowledged_before_io": endpoint.acknowledged}), flush=True)
    return recorded


def test_mcp_call_carries_dispatch_token(runtime_db, monkeypatch):
    server = Server()
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    result = execute(rig, server)
    assert result.error is None
    recorded = attempts(rig, result)
    assert len(server.calls) == len(recorded) == 1
    assert server.acknowledged == [(recorded[0]["attempt_id"],)]
    assert len(rig.observer.of(Minted)) == len(rig.observer.of(Redeemed)) == 1
    declarations, _ = server.composer._assembled_tools(server.composer._surfaces[next(iter(server.composer._surfaces))].ref)
    assert any(tool.name == NAME and tool.untrusted for tool in declarations)
    assert "untrusted" in json.dumps(rig.census.bodies()[1]).lower()

    async def direct(engine):
        toolset = server.composer._entry(server.built.engine).kernel._mcp_tools[NAME]
        ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
        async with toolset:
            tools = await toolset.get_tools(ctx)
            with pytest.raises(GuardViolation, match="dispatch token"):
                await toolset.call_tool(NAME, {"key": "direct"}, ctx, tools[NAME])
            with pytest.raises(adapter.MCPTransportError, match="verified exposed"):
                await toolset.client.call_tool_mcp("echo", {"key": "raw"})
    runtime_db.run(direct)
    assert len(server.calls) == 1


def test_mcp_adapter_never_resends_call(runtime_db, monkeypatch):
    server = Server(drop=1)
    rig, _ = make_rig(runtime_db, monkeypatch, server)

    async def direct(engine):
        from compose_harness import dev_secrets
        toolset = await adapter.build_toolset(rig.deploy.mcp["fixture"], server_id="fixture",
            allow=rig.agent.mcp["fixture"].allow, secrets=dev_secrets())
        ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
        async with toolset:
            tools = await toolset.get_tools(ctx)
            with pytest.raises(adapter.MCPTransportError) as dropped:
                await toolset.call_tool(NAME, {"key": "one"}, ctx, tools[NAME])
            assert dropped.value.session_dropped is True
    runtime_db.run(direct)
    assert len(server.calls) == 1
    assert server.sessions == 1


def test_mcp_dropped_session_read_resent_once_as_new_attempt(runtime_db, monkeypatch):
    server = Server(drop=1)
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    result = execute(rig, server)
    assert result.error is None
    recorded = attempts(rig, result)
    ids = tuple(event["attempt_id"] for event in recorded)
    assert len(set(ids)) == len(server.calls) == 2
    assert server.acknowledged == [ids[:1], ids]
    assert server.sessions == 2
    assert len({mint.token for mint in rig.observer.of(Minted)}) == len(rig.observer.of(Redeemed)) == 2
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": result.lease.run_id})
    assert operation["status"] == "succeeded"


@pytest.mark.parametrize("failure", ["no_hint", "false_hint", "malformed_hint", "changed_pin", "reconnect", "second_drop", "generic_error", "timeout", "revoked", "cancelled"])
def test_mcp_resend_refusals_are_bounded(runtime_db, monkeypatch, failure):
    server = Server(drop=2 if failure == "second_drop" else (0 if failure in ("generic_error", "timeout") else 1),
                    fail=failure == "generic_error",
                    timeout=failure == "timeout",
                    hint={"no_hint": None, "false_hint": False, "malformed_hint": "true"}.get(failure, True))
    rig, authority = make_rig(runtime_db, monkeypatch, server)

    async def after(endpoint):
        if failure == "changed_pin":
            endpoint.changed = True
        if failure == "reconnect":
            endpoint.reconnect_fails = True
        if failure == "revoked":
            authority.missing = True
        if failure == "cancelled":
            from sqlalchemy import update
            from agentogami.kernel.policy import scope_of
            from agentogami.kernel.state import SqlUnitOfWorkFactory
            async with SqlUnitOfWorkFactory(endpoint.engine)(scope_of(rig.principal())) as unit:
                await unit.session.execute(update(tables.runs).where(tables.runs.c.run_id == endpoint.run_id).values(cancel_requested=True))
    server.after_call = after
    result = execute(rig, server)
    assert result.error is None or (failure == "reconnect" and isinstance(result.error, adapter.MCPTransportError))
    expected = 2 if failure == "second_drop" else 1
    assert len(server.calls) == len(attempts(rig, result)) == expected
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": result.lease.run_id})
    assert operation["status"] == "failed"
    assert "planted-0414" not in json.dumps([row["payload"] for row in rig.messages(result.lease.run_id)])


@pytest.mark.parametrize("failure", ["isError", "drop", "timeout"])
def test_mcp_write_error_is_uncertain(runtime_db, monkeypatch, failure):
    server = Server(drop=1 if failure == "drop" else 0, fail=failure == "isError", timeout=failure == "timeout")
    rig, _ = make_rig(runtime_db, monkeypatch, server, effect="write_unsafe")
    first = execute(rig, server)
    assert first.error is None
    decide(rig, first.lease.run_id, ApprovalStatus.APPROVED)
    resume(rig, first.lease.run_id)
    assert len(server.calls) == len(attempts(rig, first)) == 1
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": first.lease.run_id})
    assert operation["status"] == "unknown"


def test_mcp_consumed_guard_permit_cannot_send_a_second_raw_call(runtime_db, monkeypatch):
    server = Server()
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    original = adapter._Client.call_tool_mcp

    async def twice(client, *args, **kwargs):
        await original(client, *args, **kwargs)
        return await original(client, *args, **kwargs)
    monkeypatch.setattr(adapter._Client, "call_tool_mcp", twice)
    result = execute(rig, server)
    assert isinstance(result.error, GuardViolation)
    assert len(server.calls) == len(attempts(rig, result)) == 1


def test_mcp_stop_after_session_drop_commits_failed_read(runtime_db, monkeypatch):
    server = Server(drop=1)
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    original = adapter.PinnedToolset.call_tool

    async def stopped(toolset, name, args, ctx, tool):
        try:
            return await original(toolset, name, args, ctx, tool)
        finally:
            ctx.deps.stop.set("cancelled")
    monkeypatch.setattr(adapter.PinnedToolset, "call_tool", stopped)
    result = execute(rig, server)
    assert result.error is None
    assert len(server.calls) == len(attempts(rig, result)) == 1
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": result.lease.run_id})
    assert operation["status"] == "failed"


@pytest.mark.parametrize("effect", ["write_idempotent", "write_reconcilable"])
def test_mcp_unsupported_write_key_configuration_cannot_activate(runtime_db, monkeypatch, effect):
    server = Server()
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    raw = rig.agent.model_dump(mode="json")
    entry = raw["mcp"]["fixture"]["allow"]["echo"]
    entry.update(effect=effect, resource="fixture:{key}", approval="always")
    if effect == "write_idempotent":
        entry["idempotency_window_s"] = 60
    else:
        entry.update(lookup="lookup")
        raw["mcp"]["fixture"]["allow"]["lookup"] = {"effect": "read", "scopes": [], "schema": entry["schema"], "expose": False}
    from agentogami.kernel.compose import validate
    report = validate(AgentSpec.model_validate(raw), rig.deploy)
    assert any(item.rule == "mcp-ref-arg" for item in report.refusals)
    assert server.calls == []
