"""The governed-build orchestration the lifecycle, rollback and eval tests share (moved from the deleted tests/test_p3_agent_supersession.py, 05.73).

`KernelBuilds` drives the approved build-only designer harness: the model requests the real `brain.build_agent` tool, ASGI
authenticates the human decision, and dispatch creates and consumes every operation, action and approval itself. The `host`
a caller hands in is the seam `BrainBuildDestination` calls (prepare, activate, quiesce); tests use
`agentogami.testing.brain_build._BindOnlyHost`."""

from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from dataclasses import dataclass, replace
from uuid import uuid4

import pytest

from agentogami.adapters.secrets import EnvSecretResolver
from brain.build import BrainBuildDestination
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.product import ProductServices
from agentogami.hosts.settings import HostSettings
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.brain_build import fixture_client
from agentogami.testing.brain_designer import serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import isolated_schema, run_async
from agentogami.testing.reference.act import ACT_SECRETS, REQUESTER_TOKEN, REVIEWER_TOKEN


@dataclass
class _BuildRequest:
    workspace_id: str
    request_key: str
    digest: str
    destination: BrainBuildDestination
    client: object
    model: CensusTransport
    run_id: str = ""
    approval: dict | None = None


class KernelBuilds:
    """Test-local orchestration of the approved build-only designer harness.

    Proposals are external fixtures for these supersession/rollback tests.
    The model requests the real tool; ASGI authenticates its human decision;
    dispatch creates and consumes every operation/action/approval itself.
    """

    def __init__(self, schema, root, store, host, client_id):
        self.schema, self.store, self.host = schema, store, host
        self.products = ProductServices(store.root, workspaces=store)
        self.client = fixture_client()
        self.settings = HostSettings(database_url=schema.url.render_as_string(hide_password=False),
            client_id=client_id, client_root=self.client.root, artifacts_dir=root / "artifacts")

    def _drive(self, request, step):
        async def scenario():
            async with serving_designer(self.settings, request.client, request.model,
                    destination=request.destination, secrets=EnvSecretResolver(ACT_SECRETS),
                    products=self.products) as rig:
                return await step(rig)
        return run_async(scenario())

    def prepare(self, workspace_id, spec, request_key):
        content = json.dumps(spec)
        self.store.write_file(workspace_id, "design/proposed-spec.json", content, authority="brain")
        digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        tenant = self.store.status(workspace_id)["user_id"]
        deploy = self.client.deploy.model_dump(mode="json")
        for identity in deploy["identity"]["tokens"]:
            identity["account"] = tenant
        request = _BuildRequest(workspace_id, request_key, digest,
            BrainBuildDestination(self.store, self.host, tenant_id=tenant, workspace_id=workspace_id),
            replace(self.client, deploy=DeploySpec.model_validate(deploy)),
            CensusTransport("anthropic", [ToolCall("brain.build_agent", {
                "workspace_id": workspace_id, "spec_hash": digest}), Text("built")]))
        before = self.store.status(workspace_id)
        async def pending(rig):
            request.run_id = await rig.start(f"brain:{workspace_id}", token=REQUESTER_TOKEN, request_key=request_key)
            await rig.execute(request.run_id)
            assert (await rig.result(request.run_id, token=REQUESTER_TOKEN))["status"] == "waiting_approval"
            [request.approval] = await rig.approvals(request.run_id, token=REVIEWER_TOKEN)
            [operation] = await rig.rows("SELECT * FROM operations WHERE run_id=:r", r=request.run_id)
            assert operation["status"] == "awaiting_approval"
            assert operation["approval_id"] == request.approval["approval_id"]
            assert operation["args"] == {"workspace_id": workspace_id, "spec_hash": digest}
        self._drive(request, pending)
        after = self.store.status(workspace_id)
        assert (after["spec_current"], after.get("client_agent_id")) == (before["spec_current"], before.get("client_agent_id"))
        assert len(request.model.requests) == 1
        return request

    def approve(self, request):
        async def decision(rig):
            response = await rig.decide(request.approval, token=REVIEWER_TOKEN)
            assert response.status_code == 200, response.text
        self._drive(request, decision)

    async def _observed(self, rig, request):
        [operation] = await rig.rows("SELECT * FROM operations WHERE run_id=:r", r=request.run_id)
        [approval] = await rig.rows("SELECT * FROM approvals WHERE approval_id=:a", a=request.approval["approval_id"])
        return {"run": await rig.result(request.run_id, token=REQUESTER_TOKEN),
                "operation": operation, "approval": approval}

    def finish(self, request):
        async def execute(rig):
            await rig.execute(request.run_id)
            return await self._observed(rig, request)
        return self._drive(request, execute)

    def replay(self, request):
        async def replay(rig):
            assert await rig.start(f"brain:{request.workspace_id}", token=REQUESTER_TOKEN,
                                   request_key=request.request_key) == request.run_id
            return await self._observed(rig, request)
        before = len(request.model.requests)
        observed = self._drive(request, replay)
        assert len(request.model.requests) == before
        return observed

    def succeeded(self, request, observed):
        operation, approval = observed["operation"], observed["approval"]
        assert observed["run"]["status"] == "completed", observed
        assert operation["status"] == "succeeded" and approval["status"] == "consumed", observed
        assert operation["approval_id"] == approval["approval_id"] == request.approval["approval_id"]
        receipt = self.store.status(request.workspace_id)["build_keys"][operation["idempotency_key"]]
        assert operation["receipt"] == {"version": 1, "destination": receipt, "model_result": receipt, "omitted": {}}
        assert receipt["spec_hash"] == request.digest
        confirms = [event for event in self.store._events(request.workspace_id)
                    if event["type"] == "user_confirmed" and event["payload"]["request_id"] == approval["approval_id"]]
        assert len(confirms) == 1
        return receipt

    def build(self, workspace_id, spec, request_key):
        request = self.prepare(workspace_id, spec, request_key)
        self.approve(request)
        return self.succeeded(request, self.finish(request))


@pytest.fixture
def kernel_builds(pg_schema, tmp_path, monkeypatch):
    client_id = f"supersession-{uuid4().hex}"
    create = WorkspaceStore.create

    def owned_create(store, user_id="u_local", *, principal=None):
        # Reuse the authenticated fixture binding from9843fde. Legacy HTTP
        # fixtures keep their actual account directory and tenant; only the
        # test requester identity is supplied before the real store creates it.
        if principal is None:
            principal = (client_id, user_id, "u1")
        return create(store, user_id, principal=principal)

    monkeypatch.setattr(WorkspaceStore, "create", owned_create)
    with isolated_schema(pg_schema.url) as schema, ExitStack() as fresh_schemas:
        async def migrate():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(migrate())
        def builds(store, host, *, fresh=False):
            if not fresh:
                return KernelBuilds(schema, tmp_path, store, host, client_id)
            # An independent fault scenario keeps the same authenticated file
            # owner but must not inherit an intentionally unresolved kernel run.
            independent = fresh_schemas.enter_context(isolated_schema(pg_schema.url))

            async def migrate_fresh():
                engine = independent.engine()
                try:
                    await upgrade(engine, contract=True)
                finally:
                    await engine.dispose()

            run_async(migrate_fresh())
            return KernelBuilds(independent, tmp_path, store, host, client_id)

        yield builds
