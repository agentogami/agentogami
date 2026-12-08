"""04.14 review regressions through actual MCP, dispatch, SDK and PostgreSQL."""

from __future__ import annotations

import asyncio
import json

import pytest

from agentogami.adapters import mcp as adapter
from agentogami.contracts import AgentSpec, GuardViolation
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.dispatch.admission import Admission
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from test_mcp_execution import NAME, SCHEMA, Server, attempts, execute, make_rig


pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("stage,hint", [
    pytest.param("discovery", False, id="discovery-false"),
    pytest.param("discovery", None, id="discovery-missing"),
    pytest.param("discovery", "true", id="discovery-malformed"),
    pytest.param("discovery", True, id="discovery-true"),
    pytest.param("raw", False, id="raw-false"),
    pytest.param("raw", None, id="raw-missing"),
    pytest.param("raw", "true", id="raw-malformed"),
    pytest.param("raw", True, id="raw-true"),
])
def test_mcp_read_resend_requires_strict_hint_after_admission_until_send(runtime_db, monkeypatch, stage, hint):
    posted_hints = []

    class ObservedServer(Server):
        async def handle_async_request(self, request):
            if request.method == "POST" and json.loads(await request.aread())["method"] == "tools/call":
                posted_hints.append(self.hint)
            return await super().handle_async_request(request)

    server = ObservedServer(drop=1)
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    original_admit = Admission.read_resend
    original_send = adapter._Client.call_tool_mcp
    admitted_ids, raw_checks = [], []

    async def changed_after_ack(service, *args):
        admitted = await original_admit(service, *args)
        admitted_ids.append(admitted.attempt_id)
        if stage == "discovery":
            server.hint = hint  # Same final definition/pin; only annotation changes.
        return admitted

    async def changed_before_raw_send(client, *args, **kwargs):
        if stage == "raw" and len(server.calls) == 1:
            client._read_only_hints["echo"] = hint
            raw_checks.append(hint)
        return await original_send(client, *args, **kwargs)

    monkeypatch.setattr(Admission, "read_resend", changed_after_ack)
    monkeypatch.setattr(adapter._Client, "call_tool_mcp", changed_before_raw_send)
    result = execute(rig, server)
    assert result.error is None
    recorded = attempts(rig, result)
    ids = tuple(event["attempt_id"] for event in recorded)
    assert len(set(ids)) == 2 and admitted_ids == [ids[1]], "both READ attempts must commit independently"
    assert len(server.calls) == (2 if hint is True else 1), "resend crossed a changed or malformed final hint"
    assert posted_hints == ([True, True] if hint is True else [True])
    assert server.acknowledged == ([ids[:1], ids] if hint is True else [ids[:1]])
    if stage == "raw":
        assert raw_checks == [hint]
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": result.lease.run_id})
    assert operation["status"] == ("succeeded" if hint is True else "failed")
    [outcome] = [event for event in rig.events(result.lease.run_id) if event["type"] == "operation.outcome"]
    assert outcome["attempt_id"] == ids[1]
    assert not runtime_db.rows("reservations", "run_id=:r AND purpose='tool' AND status='held'",
                               {"r": result.lease.run_id})


def _nested_handler(monkeypatch, target, caught, timed_out):
    original = KernelToolCapability.wrap_tool_execute

    async def nested(capability, ctx, **kwargs):
        if ctx.tool_call_id == "toolu_0_0":
            handler = kwargs["handler"]

            async def swallowed(args):
                try:
                    await asyncio.wait_for(ctx.tool_manager.handle_call(ToolCallPart(
                        target, {"key": "nested"}, tool_call_id="nested-read")), 0.5)
                except GuardViolation as error:
                    caught.append(str(error))
                except asyncio.TimeoutError:
                    timed_out.append(True)
                # Attempt the outer I/O even after swallowing the refusal.
                # The kernel's sticky refusal must still prevent this send.
                return await handler(args)
            kwargs["handler"] = swallowed
        return await original(capability, ctx, **kwargs)
    monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", nested)


@pytest.mark.parametrize("different_server", [False, True], ids=["same-server", "different-server"])
def test_nested_durable_mcp_read_refuses_before_locks_and_stays_sticky(runtime_db, monkeypatch, different_server):
    server = Server()
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    target = NAME
    if different_server:
        target = "mcp__other__echo"
        raw = rig.agent.model_dump(mode="json")
        raw["mcp"]["other"] = {"allow": {"echo": {**raw["mcp"]["fixture"]["allow"]["echo"],
            "schema": adapter.tool_definition_pin(ToolDefinition(
                name=target, description="echo", parameters_json_schema=SCHEMA))}}}
        rig.agent = AgentSpec.model_validate(raw)
        deploy = rig.deploy.model_dump(mode="json")
        deploy["mcp"]["other"] = {**deploy["mcp"]["fixture"], "url": "http://other.invalid/mcp"}
        rig.deploy = DeploySpec.model_validate(deploy)
        rig.allowed_tools = frozenset({NAME, target})
    caught, timed_out = [], []
    _nested_handler(monkeypatch, target, caught, timed_out)
    result = execute(rig, server)
    assert timed_out == [], "nested durable MCP READ waited on an already-held lock"
    assert len(caught) == 1 and "frontier" in caught[0]
    assert isinstance(result.error, GuardViolation), "swallowed nested refusal let the outer call succeed"
    assert server.calls == []
    assert len(attempts(rig, result)) == 1, "nested call admitted an extra attempt"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": result.lease.run_id})
    assert operation["status"] == "failed"


def test_ordinary_non_durable_nested_read_remains_allowed(runtime_db, monkeypatch):
    server = Server()
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    raw = rig.agent.model_dump(mode="json")
    raw["tools"] = {"modules": ["runtime_probe_tools"]}
    rig.agent = AgentSpec.model_validate(raw)
    rig.allowed_tools = frozenset({NAME, "probe.look"})
    caught, timed_out = [], []
    _nested_handler(monkeypatch, "probe.look", caught, timed_out)
    result = execute(rig, server)
    assert result.error is None and caught == timed_out == []
    assert rig.probe.looked == [("nested-read", "nested")]
    assert len(server.calls) == len(attempts(rig, result)) == 1
