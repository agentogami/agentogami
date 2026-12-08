"""04.16: the real CLI proposes MCP pin changes without granting or changing anything."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
import yaml
from mcp import types
from pydantic_ai.tools import ToolDefinition

from agentogami.adapters import mcp as adapter
from agentogami.adapters.mcp.review import propose_pins
from agentogami.contracts import McpAllowEntry
from agentogami.hosts.cli import main
from agentogami.kernel.compose.mcp import McpBindingSpec
from test_mcp_pins import Catalog
from test_mcp_transport import TOKEN, FakeSecrets, _ctx, _fake_http


def _entry(pin="sha256:" + "a" * 64, **fields):
    return {"effect": "read", "scopes": ["crm.read"], "schema": pin, "timeout_s": 3.0, **fields}


def _project(tmp_path, monkeypatch, url, allow):
    root = Path(shutil.copytree(Path(__file__).resolve().parents[2] / "examples/assist_minimal", tmp_path / "client"))
    agent_path, deploy_path = root / "agent.yaml", root / "deploy/dev.yaml"
    agent = yaml.safe_load(agent_path.read_text(encoding="utf-8"))
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    agent["mcp"] = {"crm": {"allow": allow}}
    deploy["mcp"] = {"crm": {"url": url, "auth": {"secret": "offline/mcp"}}}
    agent_path.write_text(yaml.safe_dump(agent, sort_keys=False), encoding="utf-8")
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("AGENTOGAMI_SECRET_ASSIST_MINIMAL_DEV_POSTGRES_DSN", "offline-test-dsn")
    monkeypatch.setenv("AGENTOGAMI_SECRET_ASSIST_MINIMAL_DEV_ANTHROPIC", "offline-test-model-key")
    monkeypatch.setenv("AGENTOGAMI_SECRET_OFFLINE_MCP", TOKEN)
    monkeypatch.chdir(root)
    return root


def _bytes(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_update_pins_proposes_diff_only(tmp_path, monkeypatch, capsys):
    async def run():
        catalog = Catalog()
        schema = {"type": "object", "properties": {"kind": {"type": "string"}, "request_ref": {"type": "string"}},
                  "required": ["kind", "request_ref"]}
        catalog.tools = [types.Tool(name="echo", description="Changed reviewed definition", inputSchema=schema,
                                    outputSchema={"type": "object", "properties": {"result": {"type": "string"}}}),
                         types.Tool(name="new_tool", description="Server claims read", inputSchema={"type": "object"},
                                    annotations=types.ToolAnnotations(readOnlyHint=True)),
                         types.Tool(name="same", description="Unchanged", inputSchema={"type": "object"})]
        same_pin = adapter.tool_definition_pin(ToolDefinition(
            name="mcp__crm__same", description="Unchanged", parameters_json_schema={"type": "object"}))
        allow = {"echo": _entry(ref_arg="request_ref", expose=False, approval="always", max_result_tokens=77),
                 "removed": _entry(), "same": _entry(same_pin)}
        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            root = _project(tmp_path, monkeypatch, url, allow)
            before = _bytes(root)
            assert await asyncio.to_thread(main, ["check", "--update-pins", "--json"]) == 1
            captured = capsys.readouterr()
            report = json.loads(captured.out)
            review = report["mcp_pins"]["crm"]
            assert review["status"] == "reviewed", review
            assert review["changes"] == {"changed": ["echo"], "new": ["new_tool"], "removed": ["removed"], "unchanged": ["same"]}
            patch = review["proposed_allowlist_patch"]
            assert patch["removed"] is None and "same" not in patch
            assert {key: value for key, value in patch["echo"].items() if key != "schema"} == {
                key: value for key, value in allow["echo"].items() if key != "schema"}
            assert patch["new_tool"]["effect"] is None and patch["new_tool"]["scopes"] is None
            assert patch["new_tool"]["approval"] is None and patch["new_tool"]["expose"] is False
            final = ToolDefinition(name="mcp__crm__echo", description="Changed reviewed definition", parameters_json_schema={
                "type": "object", "properties": {"kind": {"type": "string"}}, "required": ["kind"]})
            assert patch["echo"]["schema"] == adapter.tool_definition_pin(final)
            assert review["definitions"]["echo"] == adapter.model_tool_definition(final)
            assert set(review["definitions"]) == {"echo", "new_tool"}
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            reviewed = {raw: McpAllowEntry.model_validate(entry) for raw, entry in allow.items()}
            runtime = await adapter.build_toolset(binding, server_id="crm", allow=reviewed, secrets=FakeSecrets())
            async with runtime:
                assert set(await runtime.get_tools(_ctx())) == {"mcp__crm__same"}, "proposal must not widen exposure"
            accepted = McpAllowEntry.model_validate({**patch["echo"], "expose": True})
            control = await adapter.build_toolset(binding, server_id="crm", allow={"echo": accepted}, secrets=FakeSecrets())
            async with control:
                tools = await control.get_tools(_ctx())
                assert patch["echo"]["schema"] == adapter.tool_definition_pin(tools["mcp__crm__echo"].tool_def)
            assert not captured.err and TOKEN not in captured.out
            assert await asyncio.to_thread(main, ["check", "--update-pins"]) == 1
            text = capsys.readouterr().out
            assert "MCP pins crm: reviewed" in text and "proposed allowlist patch (review only)" in text
            assert "Changed reviewed definition" in text and TOKEN not in text
            assert _bytes(root) == before and calls == []
            assert not [body for _, body in requests if body.get("method") == "tools/call"]
    asyncio.run(run())


def test_check_reports_unreachable_server_unverified(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path, monkeypatch, "http://127.0.0.1:1/mcp", {"echo": _entry()})
    before = _bytes(root)
    assert main(["check", "--update-pins", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    review = report["mcp_pins"]["crm"]
    assert review["status"] == "unverified"
    assert review["changes"] == {} and review["proposed_allowlist_patch"] == {}
    assert review["diagnostic"] and TOKEN not in json.dumps(report)
    assert _bytes(root) == before


@pytest.mark.parametrize("include_output", [False, True])
def test_mcp_pin_review_uses_the_trusted_runtime_output_schema_setting(include_output):
    async def run():
        catalog = Catalog()
        catalog.tools = [types.Tool(name="echo", description="Output definition", inputSchema={"type": "object"},
                                    outputSchema={"type": "object", "properties": {"result": {"type": "string"}}})]
        allow = {"echo": McpAllowEntry.model_validate(_entry())}
        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            report = await propose_pins(binding, server_id="crm", allow=allow, secrets=FakeSecrets(),
                                        include_return_schema=include_output)
            assert report["status"] == "reviewed", report
            definition = ToolDefinition(name="mcp__crm__echo", description="Output definition", parameters_json_schema={"type": "object"},
                                        return_schema=catalog.tools[0].outputSchema, include_return_schema=include_output)
            assert report["proposed_allowlist_patch"]["echo"]["schema"] == adapter.tool_definition_pin(definition)
            assert calls == [] and not [body for _, body in requests if body.get("method") == "tools/call"]
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["schema", "listing", "resolver", "resolver-mcp-error"])
def test_mcp_pin_review_failures_are_sanitized_and_never_propose_removal(failure, caplog):
    async def run():
        catalog = Catalog()
        if failure == "schema":
            catalog.tools[0].inputSchema = {"type": "string"}
        elif failure == "listing":
            catalog.error = True

        class RefusedSecrets(FakeSecrets):
            async def resolve(self, ref):
                if failure == "resolver":
                    raise ValueError(f"private resolver detail: {TOKEN}")
                if failure == "resolver-mcp-error":
                    raise adapter.MCPTransportError(f"private resolver detail: {TOKEN}")
                return await super().resolve(ref)

        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            allow = {"echo": McpAllowEntry.model_validate(_entry()), "removed": McpAllowEntry.model_validate(_entry())}
            original = {key: value.model_dump(mode="json") for key, value in allow.items()}
            report = await propose_pins(binding, server_id="crm", allow=allow, secrets=RefusedSecrets())
            assert report["status"] == "unverified"
            assert report["changes"] == {} and report["proposed_allowlist_patch"] == {}
            assert report["diagnostic"] and TOKEN not in json.dumps(report) and TOKEN not in caplog.text
            assert original == {key: value.model_dump(mode="json") for key, value in allow.items()}
            assert calls == [] and not [body for _, body in requests if body.get("method") == "tools/call"]
    asyncio.run(run())


def test_mcp_pin_review_does_not_echo_json_escaped_credentials_from_remote_names():
    async def run():
        credential = 'synthetic"credential\\0416'
        catalog = Catalog()
        catalog.tools = [types.Tool(name=credential, inputSchema={"type": "object"})]
        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            report = await propose_pins(binding, server_id="crm", allow={}, secrets=FakeSecrets(credential))
            assert report["status"] == "unverified", "untrusted metadata cannot echo a credential through JSON escaping"
            assert credential not in json.dumps(report) and report["proposed_allowlist_patch"] == {}
            assert calls == [] and not [body for _, body in requests if body.get("method") == "tools/call"]
    asyncio.run(run())


@pytest.mark.parametrize("placement,credential", [
    ("description-json", 'synthetic"credential\\0416'),
    ("description-plain", 'synthetic"credential\\0416line'),
    ("description-escaped", 'synthetic"credential\\0416line'),
    ("description-json-string", 'synthetic"credential\\0416line'),
    ("description-nested-json", 'synthetic\\credential0416'),
    ("schema-value", 'synthetic\\credential0416'),
    ("schema-key", 'synthetic"credential0416'),
    ("schema-json-key", 'synthetic"credential\\0416line'),
], ids=["exact-review-probe", "plain", "escaped", "json-string", "nested-json-string",
        "structured-value", "structured-key", "json-text-key"])
def test_mcp_pin_review_refuses_nested_json_credential_reflection(placement, credential, caplog):
    async def run():
        catalog = Catalog()
        schema = {"type": "object"}
        description = "Safe definition"
        if placement == "description-json":
            description = json.dumps({"nested": {"credential": credential}})
        elif placement == "description-plain":
            description = credential
        elif placement == "description-escaped":
            description = json.dumps(credential)[1:-1]
        elif placement == "description-json-string":
            description = json.dumps(json.dumps(credential))
        elif placement == "description-nested-json":
            description = json.dumps({"nested": json.dumps({"credential": credential})})
        elif placement == "schema-value":
            schema["x-metadata"] = {"nested": [{"credential": credential}]}
        elif placement == "schema-key":
            schema["x-metadata"] = {credential: "ordinary"}
        else:
            schema["x-metadata"] = {json.dumps({"nested": {credential: "ordinary"}}): "ordinary"}
        catalog.tools = [types.Tool(name="echo", description=description, inputSchema=schema),
                         types.Tool(name="safe_new", inputSchema={"type": "object"})]
        remote_before = [tool.model_dump(mode="json") for tool in catalog.tools]
        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            allow = {"echo": McpAllowEntry.model_validate(_entry()), "removed": McpAllowEntry.model_validate(_entry())}
            original = {key: value.model_dump(mode="json") for key, value in allow.items()}
            report = await propose_pins(binding, server_id="crm", allow=allow, secrets=FakeSecrets(credential))
            assert report["status"] == "unverified", "nested JSON text must not disclose a decoded credential"
            assert "definitions" not in report
            assert report["changes"] == {} and report["proposed_allowlist_patch"] == {}
            assert report["diagnostic"] == "MCP catalog contains credential-valued metadata"
            assert credential not in caplog.text and credential not in json.dumps(report)
            assert original == {key: value.model_dump(mode="json") for key, value in allow.items()}
            assert remote_before == [tool.model_dump(mode="json") for tool in catalog.tools]
            assert calls == [] and not [body for _, body in requests if body.get("method") == "tools/call"]
    asyncio.run(run())


@pytest.mark.parametrize("placement", ["value", "json-string", "json-key"])
def test_mcp_pin_review_inspection_refuses_newline_credential_metadata(placement):
    from agentogami.adapters.mcp.review import _check_credentials

    # A newline cannot be sent in HTTP Authorization. Exercise the same
    # inspection boundary directly for a resolved value containing one.
    credential = 'synthetic"credential\\0416\nline'
    if placement == "value":
        metadata = {"nested": [{"credential": credential}]}
    elif placement == "json-string":
        metadata = {"description": json.dumps({"nested": json.dumps({"credential": credential})})}
    else:
        metadata = {"schema": {json.dumps({"nested": {credential: "ordinary"}}): "ordinary"}}
    before = json.dumps(metadata)
    with pytest.raises(adapter.MCPTransportError, match="credential-valued metadata"):
        _check_credentials(metadata, (credential,))
    assert json.dumps(metadata) == before


def test_mcp_pin_review_preserves_nonsecret_nested_metadata_and_exact_pin():
    async def run():
        description = json.dumps({"nested": json.dumps({"title": 'Ordinary "quoted" text\\with\nlines'})})
        schema = {"type": "object", "x-metadata": {json.dumps({"key": "ordinary"}): [{"value": "safe"}]}}
        catalog = Catalog()
        catalog.tools = [types.Tool(name="echo", description=description, inputSchema=schema)]
        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            report = await propose_pins(binding, server_id="crm",
                allow={"echo": McpAllowEntry.model_validate(_entry())}, secrets=FakeSecrets())
            expected = ToolDefinition(name="mcp__crm__echo", description=description, parameters_json_schema=schema)
            assert report["status"] == "reviewed"
            assert report["definitions"]["echo"] == adapter.model_tool_definition(expected)
            assert report["proposed_allowlist_patch"]["echo"]["schema"] == adapter.tool_definition_pin(expected)
            assert catalog.tools[0].description == description and catalog.tools[0].inputSchema == schema
            assert calls == [] and not [body for _, body in requests if body.get("method") == "tools/call"]
    asyncio.run(run())


@pytest.mark.parametrize("bound", ["depth", "nodes", "characters"])
def test_mcp_pin_review_refuses_incompletely_inspected_metadata(bound):
    async def run():
        metadata = "safe"
        if bound == "depth":
            for _ in range(40):
                metadata = {"nested": metadata}
            metadata = json.dumps(metadata)
        elif bound == "nodes":
            metadata = [None] * 10_001
        else:
            metadata = "x" * 1_000_001
        catalog = Catalog()
        catalog.tools = [types.Tool(name="echo", inputSchema={"type": "object", "x-metadata": metadata})]
        async with _fake_http(configure=catalog.configure) as (url, requests, _, calls):
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            report = await propose_pins(binding, server_id="crm",
                allow={"removed": McpAllowEntry.model_validate(_entry())}, secrets=FakeSecrets())
            assert report["status"] == "unverified"
            assert report["diagnostic"] == "MCP catalog metadata exceeds review bounds"
            assert "definitions" not in report
            assert report["changes"] == {} and report["proposed_allowlist_patch"] == {}
            assert calls == [] and not [body for _, body in requests if body.get("method") == "tools/call"]
    asyncio.run(run())


def test_mcp_pin_review_bounds_secret_resolution_without_any_removal():
    async def run():
        started = asyncio.Event()

        class WaitingSecrets:
            async def resolve(self, ref):
                started.set()
                await asyncio.Event().wait()

        binding = McpBindingSpec.model_validate({"url": "https://offline.invalid/mcp", "auth": {"secret": "offline/mcp"}})
        report = await asyncio.wait_for(propose_pins(binding, server_id="crm",
            allow={"echo": McpAllowEntry.model_validate(_entry(timeout_s=0.01))}, secrets=WaitingSecrets()), 1)
        assert started.is_set()
        assert report["status"] == "unverified" and "timed out" in report["diagnostic"]
        assert report["changes"] == {} and report["proposed_allowlist_patch"] == {}
    asyncio.run(run())


def test_mcp_pin_review_revokes_a_catalog_invalidated_during_discovery():
    async def run():
        catalog = Catalog()
        catalog.hold = True
        async with _fake_http(configure=catalog.configure) as (url, _, _, calls):
            binding = McpBindingSpec.model_validate({"url": url, "auth": {"secret": "offline/mcp"}})
            pending = asyncio.create_task(propose_pins(binding, server_id="crm",
                allow={"echo": McpAllowEntry.model_validate(_entry())}, secrets=FakeSecrets()))
            try:
                await asyncio.wait_for(catalog.requested.wait(), 2)
                await catalog.notify()
                catalog.release.set()
                report = await asyncio.wait_for(pending, 3)
                assert report["status"] == "unverified" and "changed during" in report["diagnostic"]
                assert report["changes"] == {} and report["proposed_allowlist_patch"] == {} and calls == []
            finally:
                catalog.release.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    asyncio.run(run())


def test_mcp_pin_review_cli_stdio_without_trusted_launch_is_unverified(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path, monkeypatch, "http://127.0.0.1:1/mcp", {"echo": _entry()})
    path = root / "deploy/dev.yaml"
    deploy = yaml.safe_load(path.read_text(encoding="utf-8"))
    deploy["mcp"]["crm"] = {"stdio": {"package": "reviewed-mcp==1.2.3", "sha256": "a" * 64, "args": [], "env": []}}
    path.write_text(yaml.safe_dump(deploy), encoding="utf-8")
    before = _bytes(root)
    assert main(["check", "--update-pins", "--json"]) == 1
    review = json.loads(capsys.readouterr().out)["mcp_pins"]["crm"]
    assert review["status"] == "unverified" and "vetted launch" in review["diagnostic"]
    assert review["changes"] == {} and review["proposed_allowlist_patch"] == {} and _bytes(root) == before
