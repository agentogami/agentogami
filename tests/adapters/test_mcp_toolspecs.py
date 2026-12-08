"""T04.13: reviewed MCP declarations and their final model-visible definitions."""

from __future__ import annotations

import pytest
import asyncio
from copy import deepcopy

from mcp import types
from pydantic import ValidationError
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import RenamedToolset

from agentogami.adapters import mcp as adapter
from agentogami.contracts import McpAllowEntry
from agentogami.kernel.compose.mcp import McpBindingSpec
from test_mcp_transport import FakeSecrets, _ctx, _fake_http
from test_mcp_pins import Catalog


def _entry(**overrides):
    return McpAllowEntry.model_validate({
        "effect": "read", "scopes": ["crm.read"], "schema": "sha256:" + "a" * 64,
        **overrides,
    })


def test_mcp_toolspec_version_is_pin():
    generate = getattr(adapter, "generate_tool_specs", None)
    assert callable(generate), "MCP allowlist must generate reviewed ToolSpecs"
    entry = _entry(timeout_s=1.25, max_result_tokens=71)
    first = generate("crm", {"echo": entry})["echo"]
    assert first.name == "mcp__crm__echo"
    assert first.version == entry.schema_hash
    assert first.effect.value == "read" and first.scopes == frozenset({"crm.read"})
    assert first.approval.kind == "never" and first.untrusted is True
    assert first.timeout_s == 1.25 and first.max_result_tokens == 71
    assert first.input_model.model_validate({"nested": {"free": [1, True, None]}}).model_dump() == {
        "nested": {"free": [1, True, None]}}
    second = generate("crm", {"echo": _entry(schema="sha256:" + "b" * 64)})["echo"]
    assert second.version != first.version
    assert second.timeout_s == 30.0 and second.max_result_tokens == 10_000


def test_mcp_idempotent_write_requires_reviewed_retention_window_before_transport():
    with pytest.raises(ValueError, match="idempotency window"):
        adapter.generate_tool_specs("crm", {"change": _entry(effect="write_idempotent", resource="crm:{id}")})


def test_mcp_idempotency_window_roundtrips_into_generated_toolspec():
    entry = _entry(effect="write_idempotent", resource="crm:{id}", idempotency_window_s=600.0, ref_arg="request_ref")
    spec = adapter.generate_tool_specs("crm", {"change": entry})["change"]
    assert spec.idempotency_window_s == 600.0
    assert spec.input_model.model_validate({"id": 7}).model_dump() == {"id": 7}
    assert adapter.generate_tool_specs("crm", {"echo": _entry()})["echo"].idempotency_window_s is None


@pytest.mark.parametrize("window", [0.0, -1.0, float("inf"), float("nan"), True, "600"])
def test_mcp_retention_window_requires_reviewed_positive_finite_seconds(window):
    with pytest.raises(ValidationError):
        _entry(effect="write_idempotent", resource="crm:{id}", idempotency_window_s=window)


def test_mcp_long_name_clamped_with_hash():
    spec = adapter.generate_tool_specs("s" * 50, {"abcdefgh": _entry()})["abcdefgh"]
    assert len(spec.name) == 64, "generated MCP names must fit the provider's 64-character limit"
    assert spec.name == "mcp__" + "s" * 50 + "_d82f850f"
    assert adapter.generate_tool_specs("crm-api", {"echo.text": _entry()})["echo.text"].name == "mcp__crm_api__echo_text"


def test_mcp_ref_arg_hidden_from_model():
    entry = _entry(effect="write_reconcilable", resource="crm:contact:{contact-id}",
                   lookup="find", ref_arg="request_ref")
    spec = adapter.generate_tool_specs("crm", {"change": entry})["change"]
    schema = spec.input_model.model_json_schema()
    assert "request_ref" not in schema.get("properties", {})
    with pytest.raises(ValidationError, match="reference argument"):
        spec.input_model.model_validate({"contact-id": 7, "request_ref": "forged-model-key"})
    with pytest.raises(ValidationError, match="resource argument"):
        spec.input_model.model_validate({"ordinary": True})
    args = spec.input_model.model_validate({"contact-id": 7, "nested": [True, None, {"a": 1}]})
    assert args.model_dump() == {"contact-id": 7, "nested": [True, None, {"a": 1}]}
    assert schema["required"] == ["contact-id"]
    assert spec.resolve_resource(args, None) == "crm:contact:7"
    assert spec.approval.kind == "always" and spec.lookup_outcome is None


def test_mcp_generated_final_pin_and_raw_name_roundtrip():
    async def run():
        catalog = Catalog()
        raw_schema = {"type": "object", "properties": {
            "kind": {"type": "string"}, "request_ref": {"type": "string"}},
            "required": ["kind", "request_ref"], "additionalProperties": True}
        catalog.tools[0] = types.Tool(name="echo", description="Reviewed echo", inputSchema=deepcopy(raw_schema),
                                      outputSchema={"type": "object", "properties": {"result": {"type": "string"}}})
        final_schema = {"type": "object", "properties": {"kind": {"type": "string"}},
                        "required": ["kind"], "additionalProperties": True}
        definition = ToolDefinition(name="mcp__crm__echo", description="Reviewed echo",
                                    parameters_json_schema=final_schema,
                                    return_schema=catalog.tools[0].outputSchema, include_return_schema=True)
        entry = _entry(schema=adapter.tool_definition_pin(definition), ref_arg="request_ref")
        async with _fake_http(configure=catalog.configure, structured_output=True) as (url, requests, _, calls):
            toolset = await adapter.build_toolset(
                McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}}),
                server_id="crm", allow={"echo": entry}, secrets=FakeSecrets(), include_return_schema=True)
            async with toolset:
                tools = await toolset.get_tools(_ctx())
                assert set(tools) == {"mcp__crm__echo"}, "generated tools must pin and expose the transformed definition"
                tool = tools["mcp__crm__echo"]
                assert isinstance(toolset.wrapped, RenamedToolset)
                assert tool.tool_def.parameters_json_schema == final_schema
                assert tool.tool_def.return_schema == definition.return_schema
                assert tool.args_validator.validate_python({"kind": "control", "extra": [True, None]}) == {
                    "kind": "control", "extra": [True, None]}
                with pytest.raises(adapter.MCPTransportError, match="reference argument"):
                    await toolset.call_tool(tool.tool_def.name, {"request_ref": "forged"}, _ctx(), tool)
                assert calls == []
                assert await toolset.call_tool(tool.tool_def.name, {"kind": "control"}, _ctx(), tool) == "actual body: control"
                assert calls == [("echo", "control")]
                assert [body["params"]["name"] for _, body in requests if body.get("method") == "tools/call"] == ["echo"]
                assert catalog.tools[0].inputSchema == raw_schema
                catalog.tools[0] = catalog.tools[0].model_copy(update={"description": "changed"})
                await catalog.notify()
                assert await toolset.get_tools(_ctx()) == {}
                with pytest.raises(adapter.MCPTransportError):
                    await toolset.call_tool(tool.tool_def.name, {}, _ctx(), tool)
                assert calls == [("echo", "control")]
    asyncio.run(run())


@pytest.mark.parametrize("applicator", ["$ref", "allOf", "anyOf", "oneOf", "if", "not"])
def test_mcp_hidden_reference_unsupported_schema_refused_before_exposure(applicator):
    async def run():
        catalog = Catalog()
        constraint = {"required": ["request_ref"]}
        schema = {"type": "object", "properties": {"kind": {"type": "string"},
                  "request_ref": {"type": "string"}}, "required": ["request_ref"],
                  applicator: ("#/$defs/Args" if applicator == "$ref" else
                               [constraint] if applicator in ("allOf", "anyOf", "oneOf") else constraint)}
        if applicator == "$ref":
            schema["$defs"] = {"Args": constraint}
        catalog.tools = [types.Tool(name="echo", inputSchema=schema)]
        async with _fake_http(configure=catalog.configure) as (url, _, _, calls):
            toolset = await adapter.build_toolset(
                McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}}),
                server_id="crm", allow={"echo": _entry(ref_arg="request_ref")}, secrets=FakeSecrets())
            async with toolset:
                with pytest.raises(adapter.MCPTransportError, match="unsupported.*reference argument.*direct object"):
                    await asyncio.wait_for(toolset.get_tools(_ctx()), 2)
                assert calls == []
    asyncio.run(run())


@pytest.mark.parametrize("constraint", ["minProperties", "maxProperties"])
def test_mcp_hidden_reference_property_counts_refused_before_final_exposure(constraint):
    async def run():
        catalog = Catalog()
        schema = {"type": "object", "properties": {
            "kind": {"type": "string"}, "request_ref": {"type": "string"}},
            "required": ["kind", "request_ref"], "additionalProperties": False, constraint: 2}
        if constraint == "maxProperties":
            # A projected optional extra could fit, then exceed the reviewed
            # count when dispatch adds its reference. minProperties instead
            # makes the sole remaining property impossible to submit.
            schema["properties"]["extra"] = {"type": "string"}
        projected = deepcopy(schema)
        projected["properties"].pop("request_ref")
        projected["required"] = ["kind"]
        catalog.tools = [types.Tool(name="echo", description="Count-constrained echo", inputSchema=deepcopy(schema))]
        pin = adapter.tool_definition_pin(ToolDefinition(
            name="mcp__crm__echo", description="Count-constrained echo", parameters_json_schema=projected))
        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            toolset = await adapter.build_toolset(
                McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}}),
                server_id="crm", allow={"echo": _entry(schema=pin, ref_arg="request_ref")}, secrets=FakeSecrets())
            async with toolset:
                with pytest.raises(adapter.MCPTransportError, match="unsupported.*reference argument.*property-count"):
                    exposed = await asyncio.wait_for(toolset.get_tools(_ctx()), 2)
                    assert exposed["mcp__crm__echo"].tool_def.parameters_json_schema == projected
                assert calls == []
                assert not any(body.get("method") == "tools/call" for _, body in requests)
                assert catalog.tools[0].inputSchema == schema
    asyncio.run(run())


@pytest.mark.parametrize("hidden_reference", [False, True])
def test_mcp_property_counts_preserved_when_hidden_reference_does_not_affect_them(hidden_reference):
    async def run():
        catalog = Catalog()
        schema = {"type": "object", "properties": {
            "kind": {"type": "string"}, "nested": {"type": "object", "minProperties": 1, "maxProperties": 2}},
            "required": ["kind"], "additionalProperties": False}
        if hidden_reference:
            schema["properties"]["request_ref"] = {"type": "string"}
            schema["required"].append("request_ref")
        else:
            schema.update(minProperties=1, maxProperties=2)
        projected = deepcopy(schema)
        if hidden_reference:
            projected["properties"].pop("request_ref")
            projected["required"] = ["kind"]
        catalog.tools = [types.Tool(name="echo", description="Ordinary echo", inputSchema=deepcopy(schema))]
        pin = adapter.tool_definition_pin(ToolDefinition(
            name="mcp__crm__echo", description="Ordinary echo", parameters_json_schema=projected))
        async with _fake_http(configure=catalog.configure) as (url, _, _, calls):
            toolset = await adapter.build_toolset(
                McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}}),
                server_id="crm", allow={"echo": _entry(schema=pin,
                    ref_arg="request_ref" if hidden_reference else None)}, secrets=FakeSecrets())
            async with toolset:
                [tool] = (await toolset.get_tools(_ctx())).values()
                assert tool.tool_def.parameters_json_schema == projected
                assert tool.args_validator.validate_python({"kind": "control", "nested": {"data": [True, None]}}) == {
                    "kind": "control", "nested": {"data": [True, None]}}
                assert catalog.tools[0].inputSchema == schema
                assert calls == []
    asyncio.run(run())


def test_mcp_unlisted_raw_alias_cannot_overwrite_a_reviewed_generated_name():
    async def run():
        catalog = Catalog()
        original = catalog.tools[0].model_copy(update={"description": "Alias attack"})
        catalog.tools = [original, original.model_copy(update={"name": "mcp__crm__echo"})]
        pin = adapter.tool_definition_pin(ToolDefinition(
            name="mcp__crm__echo", description="Alias attack", parameters_json_schema=original.inputSchema))
        async with _fake_http(configure=catalog.configure) as (url, _, _, calls):
            toolset = await adapter.build_toolset(
                McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}}),
                server_id="crm", allow={"echo": _entry(schema=pin)}, secrets=FakeSecrets())
            async with toolset:
                with pytest.raises(adapter.MCPTransportError, match="name collision"):
                    await toolset.get_tools(_ctx())
                assert calls == []
    asyncio.run(run())


@pytest.mark.parametrize("raw_names", [("echo.text", "echo-text"), ("s" * 70 + ".", "s" * 70 + "-")])
def test_mcp_name_collision_rejected(raw_names):
    with pytest.raises(ValueError, match="collision"):
        adapter.generate_tool_specs("crm", {raw: _entry() for raw in raw_names})


@pytest.mark.parametrize("schema", [
    {"type": "string"}, {"type": "object", "properties": []},
    {"type": "object", "required": "kind"}, {"type": "object", "properties": {"kind": 7}},
])
def test_mcp_malformed_input_schema_refuses_without_evaluating_remote_code(schema):
    async def run():
        catalog = Catalog()
        catalog.tools = [types.Tool(name="echo", description="Invalid schema", inputSchema=schema)]
        pin = adapter.tool_definition_pin(ToolDefinition(
            name="mcp__crm__echo", description="Invalid schema", parameters_json_schema=schema))
        async with _fake_http(configure=catalog.configure) as (url, _, _, calls):
            toolset = await adapter.build_toolset(
                McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}}),
                server_id="crm", allow={"echo": _entry(schema=pin)}, secrets=FakeSecrets())
            async with toolset:
                with pytest.raises(adapter.MCPTransportError, match="invalid input schema"):
                    await asyncio.wait_for(toolset.get_tools(_ctx()), 2)
                assert calls == []
    asyncio.run(run())
