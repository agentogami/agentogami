"""04.15: real MCP callbacks cross the governed F3 boundary."""
from contextlib import contextmanager
from dataclasses import replace

import httpx
import pytest
from pydantic_ai.tools import ToolDefinition

from agentogami.adapters import mcp as adapter
from agentogami.contracts import AgentSpec, ApprovalStatus, GuardViolation
from agentogami.testing.fakes.connector import FakeConnector, ResponseLost
from test_dispatch_admission import decide, resume
from test_mcp_execution import NAME, REF, SCHEMA, WRITE_SCHEMA, Server, attempts, execute, make_rig

pytestmark = pytest.mark.postgres
LOOKUP = "mcp__fixture__lookup"
LOOKUP_SCHEMA = {"type": "object", "properties": {REF: {"type": "string"}},
                 "required": [REF], "additionalProperties": False}


class ForgedKey(str):
    """A destination key cannot borrow authority through custom equality."""
    __hash__ = str.__hash__

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False


class WriteServer(Server):
    def __init__(self, effect, *, lookup_result=None, absent=False, lookup_schema=None):
        super().__init__()
        self.destination = FakeConnector(effect.upper())
        self.destination.lose_next_responses()
        self.lookup_result = lookup_result
        self.absent = absent
        self.lookup_schema = LOOKUP_SCHEMA if lookup_schema is None else lookup_schema
        self.lookup_changed = False

    async def handle_async_request(self, request):
        import json
        body = json.loads(await request.aread()) if request.method == "POST" else {}
        if body.get("method") == "tools/list":
            result = {"tools": [
                {"name": "echo", "description": "echo", "inputSchema": WRITE_SCHEMA},
                {"name": "lookup", "description": "changed" if self.lookup_changed else "lookup", "inputSchema": self.lookup_schema,
                 "annotations": {"readOnlyHint": True}},
            ]}
        elif body.get("method") == "tools/call":
            # Retain Server's independent pre-I/O COMMIT census.
            self.drop = 0
            await super().handle_async_request(request)
            args = body["params"]["arguments"]
            if body["params"]["name"] == "lookup":
                assert set(args) == {REF}
                answer = await self.destination.lookup_outcome(args[REF])
                result = self.lookup_result
                if result == "404":
                    return httpx.Response(404, request=request)
                if result is None:
                    result = {"isError": False, "content": [], "structuredContent": (
                        {"kind": "found", "receipt": answer.receipt} if answer.status == "found" else
                        {"kind": answer.status, **({"reason": "unreadable"} if answer.status == "indeterminate" else {})})}
            else:
                try:
                    if self.absent and not self.destination.calls:
                        # Explicit destination final absence: first send cannot apply.
                        from agentogami.testing.fakes.connector import ConnectorCall
                        self.destination.calls.append(ConnectorCall("send", args[REF], {"key": args["key"]}))
                        self.destination._lose = 0
                        raise ResponseLost("refused before effect")
                    receipt = await self.destination.send({"key": args["key"]}, key=args.get(REF))
                except ResponseLost:
                    return httpx.Response(404, request=request)
                result = {"isError": False, "content": [], "structuredContent": receipt}
        else:
            return await super().handle_async_request(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result},
                              headers={"mcp-session-id": str(self.sessions)}, request=request)


def write_rig(db, monkeypatch, server, effect):
    rig, authority = make_rig(db, monkeypatch, server, effect="write_unsafe")
    raw = rig.agent.model_dump(mode="json")
    entry = raw["mcp"]["fixture"]["allow"]["echo"]
    entry.update(effect=effect, ref_arg=REF)
    if effect == "write_idempotent":
        entry["idempotency_window_s"] = 60
    if effect == "write_reconcilable":
        entry["lookup"] = "lookup"
        raw["mcp"]["fixture"]["allow"]["lookup"] = {
            "effect": "read", "scopes": [], "expose": False,
            "schema": adapter.tool_definition_pin(ToolDefinition(name=LOOKUP, description="lookup",
                                                                 parameters_json_schema=server.lookup_schema))}
    rig.agent = AgentSpec.model_validate(raw)
    return rig, authority


def complete(rig, server):
    first = execute(rig, server)
    assert first.error is None
    decide(rig, first.lease.run_id, ApprovalStatus.APPROVED)
    resume(rig, first.lease.run_id)
    return first


@pytest.mark.parametrize("effect", ["generic_unsafe", "write_idempotent", "write_reconcilable", "write_unsafe"])
def test_mcp_runtime_fixture_certifies_final_callback(runtime_db, pg_schema, monkeypatch, effect):
    from agentogami.kernel.compose import composer as module
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.reference.writes import fixture_client

    server = Server() if effect == "generic_unsafe" else WriteServer(effect)
    original_destination = getattr(server, "destination", None)
    # Retain only discovery and transport construction, not the runtime rig's
    # custom authority or assembly observer, in the independent certification.
    with monkeypatch.context() as setup:
        if effect == "generic_unsafe":
            rig, _ = make_rig(runtime_db, setup, server, effect="write_unsafe")
        else:
            rig, _ = write_rig(runtime_db, setup, server, effect)
        register = module.register_mcp_tools
        http_factory = adapter._http_client_factory
    monkeypatch.setattr(module, "register_mcp_tools", register)
    monkeypatch.setattr(adapter, "_http_client_factory", http_factory)
    client = fixture_client()
    deploy = client.deploy.model_dump(mode="json")
    deploy["mcp"] = rig.deploy.model_dump(mode="json")["mcp"]
    deploy["identity"]["tokens"][0]["scopes"] = ["tools.read"]
    # The rig's agent is the example (its role names the `code/` alias); this deploy is the reference
    # client's own, which lists its own model row, so the role follows the deploy that is composed.
    agent = rig.agent.model_copy(update={"models": {**rig.agent.models, "main": client.spec.models["main"]}})
    client = replace(client, spec=agent, deploy=type(client.deploy).model_validate(deploy))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        assert server.calls == [], "assembly must not execute the tool callback"
        [fixture] = registered_fixtures(composition)
        assert fixture.spec.effect.value == ("write_unsafe" if effect == "generic_unsafe" else effect)
        toolset = composition.composer._entry(composition.engine).kernel._mcp_tools[NAME]
        assert fixture.callback == toolset.call_tool
        proof = lost_response(composition, pg_schema, fixture)
    expected = {"write_idempotent": ("send", "send"), "write_reconcilable": ("send", "lookup")}
    assert checked_evidence(proof) and proof.effects == 1
    assert proof.calls == expected.get(effect, ("send",))
    assert proof.status == ("succeeded" if effect in expected else "unknown")
    assert server._fixture_destination is None
    if original_destination is not None:
        assert server.destination is original_destination and original_destination.calls == []


@pytest.mark.parametrize("effect,kinds,status", [
    ("write_idempotent", ("send", "send"), "succeeded"),
    ("write_reconcilable", ("send", "lookup"), "succeeded"),
    ("write_unsafe", ("send",), "unknown"),
])
def test_mcp_write_lost_response(runtime_db, monkeypatch, effect, kinds, status):
    server = WriteServer(effect)
    rig, _ = write_rig(runtime_db, monkeypatch, server, effect)
    first = complete(rig, server)
    recorded = attempts(rig, first)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": first.lease.run_id})
    assert operation["status"] == status
    assert tuple(call.kind for call in server.destination.calls) == kinds
    assert len(server.destination.effects) == 1
    assert operation["args"] == {"key": "one"} and operation["resource_key"] == "fixture:one"
    assert {call.key for call in server.destination.calls} == {operation["idempotency_key"]}
    assert len(server.calls) == len(recorded) == len(kinds)
    ids = tuple(event["attempt_id"] for event in recorded)
    assert server.acknowledged == [ids[:i + 1] for i in range(len(ids))]


@pytest.mark.parametrize("response,absent,kinds,status", [
    ({"isError": False, "content": [], "structuredContent": {"kind": "indeterminate", "reason": "offline"}}, False, ("send", "lookup"), "unknown"),
    ({"isError": False, "content": [], "structuredContent": {}}, False, ("send", "lookup"), "unknown"),
    ({"isError": False, "content": []}, False, ("send", "lookup"), "unknown"),
    ({"isError": True, "content": []}, False, ("send", "lookup"), "unknown"),
    ({"isError": False, "content": [{"type": "text", "text": '{"kind":"absent"}'}]}, False, ("send", "lookup"), "unknown"),
    ({"isError": False, "content": [], "structuredContent": {"kind": "found", "receipt": []}}, False, ("send", "lookup"), "unknown"),
    ("404", False, ("send", "lookup"), "unknown"),
    (None, True, ("send", "lookup", "send"), "succeeded"),
])
def test_mcp_lookup_maps_outcome(runtime_db, monkeypatch, response, absent, kinds, status):
    server = WriteServer("write_reconcilable", lookup_result=response, absent=absent)
    rig, _ = write_rig(runtime_db, monkeypatch, server, "write_reconcilable")
    first = complete(rig, server)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": first.lease.run_id})
    assert operation["status"] == status
    assert tuple(call.kind for call in server.destination.calls) == kinds
    assert len(server.destination.effects) == 1


@pytest.mark.parametrize("effect", ["write_idempotent", "write_reconcilable", "write_unsafe"])
@pytest.mark.parametrize("cancel", [False, True])
def test_mcp_actual_callback_lost_response_certification(pg_schema, monkeypatch, effect, cancel):
    _certify_mcp(pg_schema, monkeypatch, effect, cancel)


@pytest.mark.parametrize("defect", ["missing_action", "wrong_action", "missing_permit", "wrong_action_type"])
def test_mcp_certification_requires_caller_action_and_permit(pg_schema, monkeypatch, defect):
    _certify_mcp(pg_schema, monkeypatch, "write_idempotent", False, defect=defect)


def _certify_mcp(pg_schema, monkeypatch, effect, cancel, *, defect=None):
    from agentogami.kernel.compose import composer as module
    from agentogami.testing.conformance.composition import assembled, migrate, dispatch_route_problems
    from agentogami.testing.lost_response import ToolLostResponseFixture, registered_fixtures, lost_response, checked_evidence
    from agentogami.testing.reference.writes import fixture_client, idempotent
    [identity_fixture] = idempotent.fixtures
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = []
    entry = {"effect": effect, "scopes": [], "schema": adapter.tool_definition_pin(ToolDefinition(
        name=NAME, description="echo", parameters_json_schema=SCHEMA)), "resource": "fixture:{key}",
        "ref_arg": REF}
    if effect == "write_idempotent":
        entry["idempotency_window_s"] = 600
    allow = {"echo": entry}
    if effect == "write_reconcilable":
        entry["lookup"] = "lookup"
        allow["lookup"] = {"effect": "read", "scopes": [], "expose": False,
            "schema": adapter.tool_definition_pin(ToolDefinition(name=LOOKUP, description="lookup",
                parameters_json_schema=LOOKUP_SCHEMA))}
    raw["mcp"] = {"fixture": {"allow": allow}}
    raw["policy"]["approvals"] = {NAME: {"reviewers": {"role": "supervisor"}}}
    deploy = client.deploy.model_dump(mode="json")
    deploy["mcp"] = {"fixture": {"url": "http://fixture.invalid/mcp",
        "auth": deploy["providers"]["anthropic"]["api_key"]}}
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=type(client.deploy).model_validate(deploy))
    server = WriteServer(effect)

    def http_factory(**kwargs):
        kwargs["follow_redirects"] = False
        return httpx.AsyncClient(transport=server, **kwargs)
    monkeypatch.setattr(adapter, "_http_client_factory", http_factory)
    register = module.register_mcp_tools

    def registered(registry, servers, *, toolsets, **options):
        specs = register(registry, servers, toolsets=toolsets, **options)
        toolset = toolsets["fixture"]
        declaration = next(spec for spec in specs if spec.name == NAME)

        @contextmanager
        def bind(destination):
            previous = server.destination
            server.destination = destination
            try:
                yield
            finally:
                server.destination = previous
        toolset.fixtures = (ToolLostResponseFixture(declaration, toolset.call_tool, {"key": "one"},
            "fixture:one", {"key": "one"}, bind, identity_fixture.principal, identity_fixture.reviewer),)
        return specs
    monkeypatch.setattr(module, "register_mcp_tools", registered)
    if defect is not None:
        from agentogami.kernel.dispatch import capability, guard
        original = adapter._Client.call_tool_mcp

        async def bad(client, name, arguments, **kwargs):
            if name != "echo":
                return await original(client, name, arguments, **kwargs)
            if defect == "missing_permit":
                token = guard._OUTBOUND.set(None)
                try:
                    return await original(client, name, arguments, **kwargs)
                finally:
                    guard._OUTBOUND.reset(token)
            action = capability.authorized_action()
            action = None if defect == "missing_action" else action.model_copy(update={
                "idempotency_key": ForgedKey("wrong") if defect == "wrong_action_type" else "wrong"})
            with capability._authorized(action):
                return await original(client, name, arguments, **kwargs)
        monkeypatch.setattr(adapter._Client, "call_tool_mcp", bad)
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        assert dispatch_route_problems(composition.engine, composition.bindings) == []
        [fixture] = registered_fixtures(composition)
        if defect is not None:
            with pytest.raises((GuardViolation, AssertionError, adapter.MCPTransportError)):
                lost_response(composition, pg_schema, fixture, cancel=cancel)
            assert server.calls == [], "invalid caller proof must fail before server I/O"
            return
        proof = lost_response(composition, pg_schema, fixture, cancel=cancel)
        assert checked_evidence(proof) and proof.effects == 1


@pytest.mark.parametrize("case", ["pin", "extra", "different_name", "revoked_epoch", "forged_key"])
def test_mcp_hidden_lookup_rechecks_exact_binding(runtime_db, monkeypatch, case):
    schema = LOOKUP_SCHEMA
    if case == "extra":
        schema = {**LOOKUP_SCHEMA, "properties": {**LOOKUP_SCHEMA["properties"], "account": {"type": "string"}},
                  "required": [REF, "account"]}
    if case == "different_name":
        schema = {"type": "object", "properties": {"other": {"type": "string"}}, "required": ["other"]}
    server = WriteServer("write_reconcilable", lookup_schema=schema)
    rig, _ = write_rig(runtime_db, monkeypatch, server, "write_reconcilable")
    if case == "pin":
        server.lookup_changed = True
    if case in ("revoked_epoch", "forged_key"):
        original = adapter._Client.call_tool_mcp

        async def revoke(client, name, arguments, **kwargs):
            if name == "lookup":
                if case == "revoked_epoch":
                    client._invalidate()
                else:
                    arguments = {REF: ForgedKey("wrong")}
            return await original(client, name, arguments, **kwargs)
        monkeypatch.setattr(adapter._Client, "call_tool_mcp", revoke)
    if case == "forged_key":
        first = execute(rig, server)
        decide(rig, first.lease.run_id, ApprovalStatus.APPROVED)
        with pytest.raises(GuardViolation):
            resume(rig, first.lease.run_id)
    else:
        first = complete(rig, server)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": first.lease.run_id})
    assert operation["status"] == "unknown"
    assert len(server.calls) == len(server.destination.effects) == 1
    assert tuple(call.kind for call in server.destination.calls) == ("send",)


def test_mcp_hidden_lookup_swallowed_duplicate_keeps_guard_refusal(runtime_db, monkeypatch):
    server = WriteServer("write_reconcilable")
    rig, _ = write_rig(runtime_db, monkeypatch, server, "write_reconcilable")
    original = adapter._Client.call_tool_mcp

    async def twice(client, name, arguments, **kwargs):
        answer = await original(client, name, arguments, **kwargs)
        if name == "lookup":
            try:
                await original(client, name, arguments, **kwargs)
            except GuardViolation:
                pass  # a swallowed internal lookup refusal must still fail G10
        return answer
    monkeypatch.setattr(adapter._Client, "call_tool_mcp", twice)
    first = execute(rig, server)
    assert first.error is None
    decide(rig, first.lease.run_id, ApprovalStatus.APPROVED)
    with pytest.raises(GuardViolation):
        resume(rig, first.lease.run_id)
    assert tuple(call.kind for call in server.destination.calls) == ("send", "lookup")
    assert len(server.calls) == 2 and len(server.destination.effects) == 1
