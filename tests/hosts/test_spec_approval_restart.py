"""05.18: bootstrap's real approval sweep uses each persisted run's own spec.

Two real pending frontiers have disjoint native registries: the default designer
has brain.build_agent; the saved designed agent has refund_order. Reopening the
host must not supersede either approval against the other registry.
"""
from contextlib import asynccontextmanager
import hashlib
import json

import httpx
import pytest
import yaml
from sqlalchemy import select
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who
from test_api import Clock, no_network
from wiring_harness import settings_for

from agentogami.buildspec_compile import CompileMeta
from agentogami.contracts import Profile, Scope, SpecRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.buildspec_destination import _KernelBrainServices
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.fakes.connector import FakeConnector
from agentogami.testing.reference import refund_tools


@pytest.mark.postgres
def test_t0518_native_disjoint_spec_approvals_survive_restart_sweep_and_resume_own_pin(brain_api_db, brain_client, tmp_path):
    # Explicit human ACT choice below; grants still come from the
    # deployment's live role and token records, never the proposed BuildSpec.
    deploy_path = brain_client / "deploy/dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"].extend(["workspace.build", "orders.write"])
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    spec_path = brain_client / "agent.yaml"
    raw = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    raw["policy"]["roles"]["client"].append("orders.write")
    raw["policy"]["approvals"]["refund_order"] = {"reviewers": {"role": "client", "not_requester": True}}  # A designed write; bob reviews
    spec_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "restart-approval-workspaces")
    wid = products.create(_who(settings.client_id))
    content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Designed refund agent.",
        "dials": {"max_cost_usd": 0.5}, "registered_tools": [{"name": "refund_order", "version": 1}]})
    products.store().write_file(wid, "design/proposed-spec.json", content, authority="brain")
    args = {"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()}
    chosen = CompileMeta(name=wid, version=args["spec_hash"][7:], model=client.spec.models["main"].model,
        max_output_tokens=8192, profile=Profile.ASSIST,
        tool_modules={("refund_order", 1): "agentogami.testing.reference.refund_tools"})
    clock = Clock()
    destination = FakeConnector("WRITE_UNSAFE")

    @asynccontextmanager
    async def native(model):
        deps = _KernelBrainServices(settings.client_id, client, products, compile_meta={wid: chosen})
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, clock=clock, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    yield api, kernel, host

    async def execute(kernel, run_id):
        [lease] = await kernel.runtime._claim_for_worker("isolated-approval-worker", 1)
        assert lease.run_id == run_id
        await kernel.runtime.execute(lease)

    async def pending_rows(host):
        async with host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
            return {row["approval_id"]: dict(row) for row in (await uow.session.execute(
                select(tables.approvals).where(tables.approvals.c.client_id == settings.client_id,
                    tables.approvals.c.status == "pending"))).mappings()}

    async def scenario():
        initial_model = CensusTransport("anthropic", [ToolCall("brain.build_agent", args), Text("Built."),
            ToolCall("refund_order", {"order_id": "restart-owned-order"}), ToolCall("brain.build_agent", args)])
        async with native(initial_model) as (api, kernel, host):
            selected = await api.put(f"/api/workspaces/{wid}/composition/profile", headers=_headers(),
                json={"profile": "act", "expected_revision": 0})
            assert selected.status_code == 200, selected.text
            source = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                json={"input": "Build it", "request_key": "restart-first-build"})
            assert source.status_code == 202, source.text
            await execute(kernel, source.json()["run_id"])
            [approval] = (await api.get("/api/approvals", headers=_headers())).json()
            response = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                json={"decision": "approve", "revision": approval["revision"]})
            assert response.status_code == 200, response.text
            await execute(kernel, source.json()["run_id"])
            binding = products.store().status(wid)["spec_ref"]
            designed = await api.post(f"/api/workspaces/{wid}/agent/runs", headers=_headers(),
                json={"input": "Refund the owned order", "request_key": "restart-designed"})
            assert designed.status_code == 202, designed.text
            designed_id = designed.json()["run_id"]
            await execute(kernel, designed_id)
            # P8: building the committed design again is a no-op with no card, so the second build card is a real change
            # of the build: the client chooses the internal audience (the first card's approval recorded the shown default).
            audience = await api.put(f"/api/workspaces/{wid}/composition/audience", headers=_headers(),
                json={"audience": "internal", "expected_revision": 1})
            assert audience.status_code == 200, audience.text
            default = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                json={"input": "Build again", "request_key": "restart-default-pending"})
            assert default.status_code == 202, default.text
            default_id = default.json()["run_id"]
            await execute(kernel, default_id)
            before = await pending_rows(host)
            assert len(before) == 2
            assert {row["run_id"] for row in before.values()} == {default_id, designed_id}
            assert {row["tool"] for row in before.values()} == {"brain.build_agent", "refund_order"}
            assert {row["tool_version"] for row in before.values()} == {"1"}
            default_ref = kernel.spec_ref
            async with host.units(Scope.system(settings.client_id)) as uow:
                stored = {run_id: await uow.runs.get(run_id) for run_id in (default_id, designed_id)}
            assert stored[default_id].spec_hash == default_ref.spec_hash
            assert stored[designed_id].spec_hash == binding["spec_hash"] != default_ref.spec_hash
            # The same person; in the try-out of their own agent they also hold what its own actions need (hosts/builder_runs.py)
            person = stored[default_id].principal
            assert stored[designed_id].principal == person.model_copy(update={"scopes": person.scopes | {"connectors.write", "visitor.read"}})
            assert {"workspace.build", "orders.write"} <= stored[designed_id].principal.scopes
            assert len(initial_model.requests) == 4 and destination.effects == []

        # New bootstrap, Composer, authority and private runtime cache. Its actual
        # startup sweep must select persisted run_specs before checking versions.
        resumed_model = CensusTransport("anthropic", [Text("Continued."), Text("Continued.")])
        with refund_tools.bind(destination):
            async with native(resumed_model) as (api, kernel, host):
                assert await pending_rows(host) == before, "another spec's absent tool must not supersede a valid approval"
                default_registry = kernel.composer._assembled_surface(kernel.spec_ref).registry
                # A committed designed build is admitted under _approved (spec_routing.py:280); the
                # public runtime_for alone refuses a pre-task ACT surface now that the operator has tasks.
                designed_ref = SpecRef.model_validate(binding)
                with kernel._spec_routes._approved(designed_ref):
                    designed_runtime = await kernel._spec_routes.runtime_for(designed_ref)
                designed_registry = kernel.composer._assembled_surface(designed_runtime._spec_ref).registry
                assert default_registry.resolve("brain.build_agent").version == "1"
                assert default_registry.resolve("refund_order") is None
                assert designed_registry.resolve("refund_order").version == "1"
                assert designed_registry.resolve("brain.build_agent") is None
                assert resumed_model.requests == [] and destination.effects == []
                # The designed refund excludes its requester, so another person of the client (bob) decides it.
                pending = [*(await api.get("/api/approvals", headers=_headers())).json(),
                           *(await api.get("/api/approvals", headers=_headers("bob"))).json()]
                pending = list({row["approval_id"]: row for row in pending}.values())
                assert {row["approval_id"] for row in pending} == set(before)
                assert (await api.get("/api/approvals", headers=_headers("carol"))).json() == []
                for approval in pending:
                    path = f"/api/approvals/{approval['approval_id']}"
                    decision = "approve" if approval["run_id"] == designed_id else "deny"
                    reviewer = _headers("bob") if approval["run_id"] == designed_id else _headers()
                    body = {"decision": decision, "revision": approval["revision"]}
                    assert (await api.post(path, headers=_headers("carol"), json=body)).status_code == 404
                    assert (await api.post(path, headers=reviewer, json={**body, "revision": body["revision"] + 1})).status_code == 409
                    response = await api.post(path, headers=reviewer, json=body)
                    assert response.status_code == 200, response.text
                leases = await kernel.runtime._claim_for_worker("restart-resume-worker", 2)
                assert {lease.run_id for lease in leases} == {default_id, designed_id}
                for lease in leases:
                    await kernel.runtime.execute(lease)
                    response = await api.get(f"/api/runs/{lease.run_id}", headers=_headers())
                    assert response.json()["status"] == "completed", response.text
                    async with host.units(lease.scope) as uow:
                        after = await uow.runs.get(lease.run_id)
                    assert after.spec_hash == stored[lease.run_id].spec_hash
                    assert after.principal == stored[lease.run_id].principal
                assert len(destination.effects) == 1
                assert destination.effects[0].payload == {"order_id": "restart-owned-order"}
                assert len(resumed_model.requests) == 2
                assert products.store().status(wid)["spec_ref"] == binding
                async with host.units(Scope.system(settings.client_id)) as uow:
                    ended = (await uow.session.execute(select(tables.approvals).where(
                        tables.approvals.c.approval_id.in_(before)))).mappings().all()
                assert {row["status"] for row in ended} == {"consumed", "denied"}
                for row in ended:
                    original = before[row["approval_id"]]
                    assert row["revision"] > original["revision"]
                    assert all(row[key] == original[key] for key in (
                        "run_id", "tool", "tool_version", "digest", "policy_revision", "reviewers", "requested_by"))
    run_async(scenario())
