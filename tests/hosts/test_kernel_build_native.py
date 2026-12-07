"""05.18 actual designer approval -> durable build -> designed kernel run."""

import hashlib
import json

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who
from test_api import no_network
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize("person_chose_act,decision,designed_tool", [
    (False, "approve", False), (True, "approve", False), (True, "approve_for_session", False), (True, "approve", True)],
    ids=["default-assist-built-as-act", "explicit-person-act", "explicit-person-act-session", "designed-tool-approval"])
def test_t0518_consumed_native_approval_builds_and_executes_registered_agent(brain_api_db, brain_client, tmp_path_factory, person_chose_act, decision, designed_tool):
    tmp_path = tmp_path_factory.mktemp("n")
    deploy_path = brain_client / "deploy" / "dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"].append("workspace.build")
    if designed_tool:
        deploy["identity"]["tokens"][0]["scopes"].append("orders.write")
        spec_path = brain_client / "agent.yaml"
        raw = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
        raw["policy"]["roles"]["client"].append("orders.write")
        raw["policy"]["approvals"]["refund_order"] = {"reviewers": {"role": "client", "not_requester": True}}  # A designed write; bob reviews
        spec_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "native-build-workspaces")
    captured = {}
    proposal = {"v": 1, "toggles": {}, "system_prompt": "You are the built kernel agent.",
                "dials": {"max_cost_usd": 0.5}}
    if designed_tool:
        proposal["registered_tools"] = [{"name": "refund_order", "version": 1}]
    content = json.dumps(proposal)
    wid = captured["wid"] = products.create(_who(settings.client_id))
    products.store().write_file(wid, "design/proposed-spec.json", content, authority="brain")

    async def build_request(_):
        return ToolCall("brain.build_agent", {"workspace_id": captured["wid"],
            "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()})

    model = CensusTransport("anthropic", [build_request, Text("Build complete"),
        *([ToolCall("refund_order", {"order_id": "owned-order"})] if designed_tool else []), Text("Designed answer")])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        if designed_tool:
            from agentogami.buildspec_compile import CompileMeta
            from agentogami.hosts.buildspec_destination import _KernelBrainServices
            # The injected metadata supplies only this fixture's module pin.
            # Its default ASSIST must not override the saved human ACT choice.
            chosen = CompileMeta(name=wid, version=hashlib.sha256(content.encode()).hexdigest(),
                model=client.spec.models["main"].model, max_output_tokens=8192,
                tool_modules={ ("refund_order", 1): "agentogami.testing.reference.refund_tools" })
            deps = _KernelBrainServices(settings.client_id, client, products, compile_meta={wid: chosen})
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                if not person_chose_act:
                    # D5 (e2e golden bakery): the deployment's approval rules are about its own tools, so this read-only
                    # design builds under the untouched default `assist`; the stored record stays untouched.
                    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
                    manifest = _KernelBuildDestination(products, kernel._spec_routes, _who(settings.client_id), wid,
                        client=client).preconditions(wid)["build_manifest"]
                    assert manifest["spec"]["profile"] == "assist"
                    assert (manifest["build_profile"]["revision"], manifest["build_profile"]["actor"]) == (0, None)
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    profile_path = f"/api/workspaces/{wid}/composition/profile"
                    default = await api.get(profile_path, headers=_headers())
                    assert default.status_code == 200, default.text
                    assert default.json()["profile"] == "assist" and default.json()["revision"] == 0
                    if person_chose_act:
                        selected = await api.put(profile_path, headers=_headers(),
                            json={"profile": "act", "expected_revision": 0})
                        assert selected.status_code == 200, selected.text
                        from agentogami.hosts.buildspec_destination import _KernelBuildDestination
                        destination = _KernelBuildDestination(products, kernel._spec_routes,
                            _who(settings.client_id), wid, client=client,
                            compile_meta=chosen if designed_tool else None)
                        manifest = destination.preconditions(wid)["build_manifest"]
                        assert manifest["build_profile"] == selected.json()
                        assert manifest["metadata"]["profile"] == manifest["spec"]["profile"] == "act"
                        if not designed_tool:
                            report = await api.get(f"/api/workspaces/{wid}/composition", headers=_headers())
                            assert report.status_code == 200, report.text
                            assert report.json()["build_profile"] == selected.json()
                            assert report.json()["spec_hash"] == manifest["spec_ref"]["spec_hash"]
                    started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                        json={"input": "Build the proposal", "request_key": "native-build"})
                    assert started.status_code == 202, started.text
                    run_id = started.json()["run_id"]
                    [lease] = await kernel.runtime._claim_for_worker("native-builder", 1)
                    await kernel.runtime.execute(lease)
                    assert products.store().status(wid).get("spec_ref") is None
                    pending = await api.get("/api/approvals", headers=_headers())
                    assert pending.status_code == 200, pending.text
                    if not person_chose_act:
                        # D5: the card shows assist as the default (the design needs nothing more), for the client to switch.
                        [card] = pending.json()
                        assert json.loads(card["description"])["card"]["profile"] == {
                            "value": "assist", "allowed": ["assist", "act"], "default": True, "revision": 0,
                            "needed_by_design": False, "rule": None, "needs_client_choice": False}
                        assert products.store().status(wid).get("spec_ref") is None
                        return
                    if not pending.json():
                        from sqlalchemy import select
                        from agentogami.kernel.state import tables
                        from agentogami.contracts import Scope
                        async with host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
                            rows = (await uow.session.execute(select(tables.messages.c.payload).where(
                                tables.messages.c.run_id == run_id))).scalars().all()
                        pytest.fail(f"build produced no pending approval; stored messages: {rows!r}")
                    [approval] = pending.json()
                    assert json.loads(approval["description"])["build_profile"] == selected.json()
                    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                        json={"decision": decision, "revision": approval["revision"]})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker("native-builder", 1)
                    await kernel.runtime.execute(lease)
                    result = await api.get(f"/api/runs/{run_id}", headers=_headers())
                    assert result.json()["status"] == "completed", result.text
                    binding = products.store().status(wid)["spec_ref"]
                    confirmed = products.store().recall_result(wid, approval["approval_id"])
                    assert confirmed["built"] is True and confirmed["spec_ref"] == binding
                    assert "_pending" not in confirmed
                    designed = await api.post(f"/api/workspaces/{wid}/agent/runs", headers=_headers(),
                        json={"input": "Answer me", "request_key": "native-designed"})
                    assert designed.status_code == 202, designed.text
                    [lease] = await kernel.runtime._claim_for_worker("native-designed", 1)
                    assert lease.run_id == designed.json()["run_id"]
                    await kernel.runtime.execute(lease)
                    if designed_tool:
                        assert all(tool.name != "refund_order" for tool in kernel.root_scope.tools)
                        pending_designed = await api.get("/api/approvals?limit=1", headers=_headers("bob"))
                        assert pending_designed.status_code == 200, pending_designed.text
                        [designed_approval] = pending_designed.json()
                        assert designed_approval["tool"] == "refund_order"
                        assert (await api.get("/api/approvals?limit=1", headers=_headers("carol"))).json() == []
                        denied = await api.post(f"/api/approvals/{designed_approval['approval_id']}", headers=_headers("bob"),
                            json={"decision": "deny", "revision": designed_approval["revision"]})
                        assert denied.status_code == 200, denied.text
                        [lease] = await kernel.runtime._claim_for_worker("designed-approval", 1)
                        await kernel.runtime.execute(lease)
                    response = await api.get(f"/api/workspaces/{wid}/agent/runs/{lease.run_id}", headers=_headers())
                    assert response.status_code == 200 and response.json()["status"] == "completed", response.text
                    async with host.units(lease.scope) as uow:
                        stored = await uow.runs.get(lease.run_id)
                        from agentogami.kernel.state import tables
                        from sqlalchemy import select
                        status = (await uow.session.execute(select(tables.approvals.c.status).where(
                            tables.approvals.c.approval_id == approval["approval_id"]))).scalar_one()
                        grants = (await uow.session.execute(select(tables.session_grants).where(
                            tables.session_grants.c.session_id == f"brain:{wid}"))).mappings().all()
                    assert stored.spec_hash == binding["spec_hash"] != kernel.spec_ref.spec_hash
                    assert status == "consumed"
                    if decision == "approve_for_session":
                        assert len(grants) == 1 and grants[0]["ended_at"] is None
                        assert grants[0]["approval_id"] == approval["approval_id"]
                    else:
                        assert grants == []
                    assert len(products.store().status(wid)["build_keys"]) == 1
                    assert b"You are the built kernel agent." in model.requests[-1].body

    run_async(scenario())
