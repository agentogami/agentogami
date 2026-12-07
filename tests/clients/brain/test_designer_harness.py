"""03.26 shared-helper smoke over the already shipped 03.25 native path.

This moves existing approval behavior behind reusable orchestration; it does
not establish the generated designer's new act/proposal configuration.
"""
import hashlib
import json
from uuid import uuid4

import pytest

from agentogami.adapters.secrets import EnvSecretResolver
from brain.build import BrainBuildDestination
from agentogami.testing.brain_build import _BindOnlyHost
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.product import ProductServices
from agentogami.hosts.settings import HostSettings
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.brain_build import fixture_client
from agentogami.testing.brain_designer import serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import isolated_schema, run_async
from agentogami.testing.reference.act import ACT_SECRETS, REQUESTER_TOKEN, REVIEWER_TOKEN


@pytest.mark.postgres
def test_designer_shared_harness_observes_real_approval_consumption_and_destination(pg_schema, tmp_path):
    client_id = f"designer-{uuid4().hex}"
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("t1", principal=(client_id, "t1", "u1"))
    products = ProductServices(tmp_path / "workspaces", workspaces=store)
    content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Shared real destination"})
    store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
    digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    agent_host = _BindOnlyHost()
    destination = BrainBuildDestination(store, agent_host, tenant_id="t1", workspace_id=wid)
    model = CensusTransport("anthropic", [
        ToolCall("brain.build_agent", {"workspace_id": wid, "spec_hash": digest}), Text("built")])
    client = fixture_client()
    with isolated_schema(pg_schema.url) as schema:
        settings = HostSettings(database_url=schema.url.render_as_string(hide_password=False),
            client_id=client_id, client_root=client.root, artifacts_dir=tmp_path / "artifacts")
        async def scenario():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
            async with serving_designer(settings, client, model, destination=destination,
                                         secrets=EnvSecretResolver(ACT_SECRETS), products=products) as rig:
                run_id = await rig.start(f"brain:{wid}", token=REQUESTER_TOKEN, request_key="build-once")
                await rig.execute(run_id)
                assert (await rig.result(run_id, token=REQUESTER_TOKEN))["status"] == "waiting_approval"
                assert store.status(wid)["spec_current"] is None and not agent_host.resident
                [approval] = await rig.approvals(run_id, token=REVIEWER_TOKEN)
                assert approval["tool"] == "brain.build_agent"
                response = await rig.decide(approval, token=REVIEWER_TOKEN)
                assert response.status_code == 200, response.text
                await rig.execute(run_id)
                assert (await rig.result(run_id, token=REQUESTER_TOKEN))["status"] == "completed"
                [operation] = await rig.rows("SELECT * FROM operations WHERE run_id=:r", r=run_id)
                assert operation["status"] == "succeeded"
                assert operation["approval_id"] == approval["approval_id"]
                [consumed] = await rig.rows("SELECT status FROM approvals WHERE approval_id=:a",
                                            a=approval["approval_id"])
                assert consumed["status"] == "consumed"
                receipt = store.status(wid)["build_keys"][operation["idempotency_key"]]
                assert receipt["spec_hash"] == digest and receipt["agent_id"] in agent_host.resident
                confirms = [event for event in store._events(wid) if event["type"] == "user_confirmed"]
                assert len(confirms) == 1 and confirms[0]["payload"]["request_id"] == approval["approval_id"]
        run_async(scenario())
    assert len(model.requests) == 2
