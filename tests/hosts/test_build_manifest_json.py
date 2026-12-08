"""05.18 manifest fidelity through real preparation, JSON storage and build CAS.

The compiler emits the actual top-level MCP declaration/pin; no capability
alias or injected descriptor is involved. The adapter, Composer and CAS are real.
"""
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from pydantic_ai.tools import ToolDefinition
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import edit_yaml, settings_for

from agentogami.adapters import mcp as adapter
from agentogami.buildspec_compile import CompileMeta, McpToolRecord
from agentogami.contracts import AuthorizedAction, EffectClass, McpAllowEntry, OutcomeKind, PreparedAction, RunIdentity, Scope, SpecRef
from brain.build import build_agent
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.product import ProductServices
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


@pytest.mark.postgres
@pytest.mark.parametrize("changed", ["none", "scopes", "schema", "deployment-none"])
def test_t0518_mcp_manifest_survives_prepared_json_and_still_rejects_changed_metadata(api_db, tmp_path, monkeypatch, changed):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "kernel/runtime"))
    from test_mcp_execution import NAME, SCHEMA, Server

    endpoint = Server()
    monkeypatch.setattr(adapter, "_http_client_factory", lambda **kwargs: httpx.AsyncClient(transport=endpoint, **kwargs))
    pin = adapter.tool_definition_pin(ToolDefinition(name=NAME, description="echo", parameters_json_schema=SCHEMA))
    root = api_client(tmp_path)
    complete = McpAllowEntry(effect='read', schema=pin, scopes=('text.read',), approval='never',
                             expose=True, timeout_s=8.0, max_result_tokens=123)
    if changed == 'deployment-none':
        edit_yaml(root / 'agent.yaml', lambda spec: spec.update(mcp={
            'fixture': {'allow': {'echo': complete.model_dump(mode='json')}}}))
    edit_yaml(root / "deploy/dev.yaml", lambda deploy: deploy.update(mcp={"fixture": {
        "url": "http://fixture.invalid/mcp", "auth": {"secret": "assist-minimal/dev/anthropic"}}}))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        model = CensusTransport("anthropic", [ToolCall(NAME, {"key": "manifest-read"}), Text("Reviewed MCP read complete.")])
        async with serving(settings, root, model=model) as api:
            response = await api.client.post("/api/sessions/manifest-owner/runs", headers=ALICE,
                json={"input": "prepare build", "request_key": "manifest-owner"})
            assert response.status_code == 202, response.text
            async with api.host.units(Scope.system(settings.client_id)) as uow:
                run = await uow.runs.get(response.json()["run_id"])
            await api.kernel.runtime.cancel(run.run_id, run.principal)
            products = ProductServices(tmp_path / "manifest-workspaces")
            wid = products.create(run.principal)
            store = products.owned(run.principal, wid)
            content = json.dumps({"v": 1, "toggles": {"mcp_auth": True}, "system_prompt": "Read the reviewed MCP tool.",
                "mcp": {"servers": [{"name": "fixture", "kind": "streamableHttp", "url": "http://fixture.invalid/mcp"}]}})
            store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
            source = hashlib.sha256(content.encode()).hexdigest()
            record = McpToolRecord(schema=pin, scopes=("text.read",), effect=EffectClass.READ)
            meta = CompileMeta(name=wid, version=source, model=api.kernel.spec.models["main"].model,
                max_output_tokens=api.kernel.spec.models["main"].max_output_tokens,
                mcp_tools={"fixture": {"echo": record}})
            destination = _KernelBuildDestination(products, api.kernel._spec_routes,
                run.principal, wid, client=api.kernel.client, compile_meta=None if changed == 'deployment-none' else meta)
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                run_id=run.run_id, root_run_id=run.run_id, parent_run_id=None, segment_id="manifest-build",
                generation=run.generation, policy_revision=run.policy_revision)
            prepared = await prepare_write(identity, build_agent.spec, tool_call_id="manifest-build",
                args={"workspace_id": wid, "spec_hash": "sha256:" + source}, context=ClientToolContext(destination))
            # Exercise the real public JSON representation, just as the durable
            # approval boundary does; do not replace a record with hand-made data.
            restored = PreparedAction.model_validate_json(prepared.model_dump_json())
            approved = restored.model_dump(mode="json")["preconditions"]["build_manifest"]
            expected = (complete.model_dump(mode='json') if changed == 'deployment-none' else
                        {"schema": pin, "scopes": ["text.read"], "effect": "read"})
            assert approved["metadata"]["mcp_tools"] == {"fixture": {"echo": expected}}
            assert approved["spec"]["mcp"]["fixture"]["allow"]["echo"]["schema"] == pin
            assert approved["mapping"]["tools"][0]["tool"] == "echo"
            if changed in {"scopes", "schema"}:
                replacement = replace(record, **({"scopes": ("text.read", "other.read")} if changed == "scopes"
                    else {"schema": "sha256:" + "0" * 64}))
                destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid,
                    client=api.kernel.client, compile_meta=replace(meta, mcp_tools={"fixture": {"echo": replacement}}))
            result = await destination.execute_async(AuthorizedAction(prepared=restored,
                approval_id="existing-destination-boundary-fixture", reservation_id=None,
                generation=run.generation, idempotency_key="manifest-json-build"))
            if changed in {"scopes", "schema"}:
                assert result.kind is OutcomeKind.NO_EFFECT_FAILURE, result
                assert result.model_result == "approved build manifest changed"
                assert store.status(wid).get("spec_ref") is None
                assert endpoint.sessions == 0 and endpoint.calls == [], "stale metadata must fail before adapter assembly"
                return
            assert result.kind is OutcomeKind.SUCCESS, result
            again = destination._manifest(content)[0]
            # review HIGH-1: a fixture approval id is no verified owner card, so no shown choice was recorded
            for name, field in (("build_profile", "profile"), ("build_audience", "audience")):
                assert (again[name][field], again[name]["revision"]) == (approved[name][field], 0)
            assert {key: value for key, value in again.items() if key not in {"build_profile", "build_audience"}} == {
                key: value for key, value in approved.items() if key not in {"build_profile", "build_audience"}}, \
                "the complete manifest must have one JSON representation"
            ref = SpecRef.model_validate(store.status(wid)["spec_ref"])
            registered = await api.kernel.composer._snapshot(ref)
            entry = registered.mcp["fixture"].allow["echo"]
            assert entry.schema_hash == pin
            assert entry.scopes == ("text.read",) and entry.effect is EffectClass.READ
            if changed == 'deployment-none':
                assert entry == complete
            assert result.receipt["spec_ref"] == ref.model_dump(mode="json")
            # MCP discovery is lazy. Execute the built, owned agent once to
            # prove the nonempty metadata/pin describes a real usable tool.
            app = create_app(api.kernel, await authenticator_for(api.kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as native:
                started = await native.post(f"/api/workspaces/{wid}/agent/runs", headers=ALICE,
                    json={"input": "Read the reviewed tool", "request_key": "manifest-native-read"})
                assert started.status_code == 202, started.text
                [lease] = await api.kernel.runtime._claim_for_worker("manifest-mcp-worker", 1)
                assert lease.run_id == started.json()["run_id"]
                await api.kernel.runtime.execute(lease)
                response = await native.get(f"/api/workspaces/{wid}/agent/runs/{lease.run_id}", headers=ALICE)
                assert response.json()["status"] == "completed", response.text
                assert response.json()["output"] == "Reviewed MCP read complete."
            assert endpoint.sessions > 0 and len(endpoint.calls) == 1
            assert endpoint.calls[0]["params"]["name"] == "echo"
            assert endpoint.calls[0]["params"]["arguments"] == {"key": "manifest-read"}
            assert len(model.requests) == 2
    on_the_host(root, scenario())
