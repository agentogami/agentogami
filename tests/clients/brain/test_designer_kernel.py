"""T03.26: the real designer asks the client before its durable build."""
import hashlib
import importlib.util
import json
from uuid import uuid4
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import yaml

from brain.kernel import brain_agentspec
from clients.brain.test_asgi_brain import brain_api_db, brain_client, TOKENS, _secret_values
from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import SecretRef
from agentogami.testing.brain_build import _BindOnlyHost
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.settings import HostSettings
from agentogami.testing.brain_designer import headers, serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from kernel.compose.brain_client_writer import render


@pytest.fixture
def designer_client(brain_client):
    (brain_client / "agent.yaml").write_text(render(), encoding="utf-8")
    path = brain_client / "deploy/dev.yaml"
    deploy = yaml.safe_load(path.read_text(encoding="utf-8"))
    for entry in deploy["identity"]["tokens"]:
        entry["roles"] = ["client"]
        entry["scopes"] = ["tools.read", "workspace.propose", "workspace.build"]
    deploy["identity"]["tokens"].append({"token": {"secret": "tokens/service"}, "account": "t1", "user": "brain-service",
        "kind": "service", "roles": ["client"], "scopes": ["tools.read", "workspace.propose", "workspace.build"]})
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    return load_client(brain_client, "dev")


def _settings(schema, path, client):
    return HostSettings(database_url=schema.url.render_as_string(hide_password=False),
        client_id=f"designer-{uuid4().hex}", client_root=client.root, artifacts_dir=path / "artifacts")


SERVICE_TOKEN = "akt-brain-service-abcdef0123456789abcdef"


def _secrets():
    return EnvSecretResolver({**_secret_values(), variable_for(SecretRef(secret="tokens/service")): SERVICE_TOKEN})


@pytest.mark.postgres
def test_designer_build_waits_for_client_approval(brain_api_db, designer_client, tmp_path):
    assert brain_agentspec().profile.value == "operator", "designer requires the accepted operator stack"
    assert importlib.util.find_spec("agentogami.hosts.brain") is not None, "designer has no trusted host destination binding"
    from agentogami.hosts.brain import brain_client_services
    settings = _settings(brain_api_db, tmp_path, designer_client)
    # Windows archive staging adds a 64-byte principal owner and commit token.
    # Use an owned short test root, not pytest's long descriptive path.
    temporary = TemporaryDirectory(prefix="b0326-")
    products = ProductServices(Path(temporary.name) / "w")
    host = _BindOnlyHost()
    destination = brain_client_services(settings.client_id, products, host, budget_ceiling=designer_client.spec.budget.per_run)
    model = CensusTransport("anthropic", [])
    async def scenario():
        async with serving_designer(settings, designer_client, model, destination=destination, secrets=_secrets(), products=products) as rig:
            created = await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})
            assert created.status_code == 201, created.text
            wid = created.json()["workspace_id"]
            drafts = [{"v": 1, "toggles": {}, "system_prompt": name, "dials": {"max_cost_usd": 0.5}}
                      for name in ("First approved design", "Second design under grant")]
            digests = ["sha256:" + hashlib.sha256(json.dumps(draft, indent=2).encode()).hexdigest() for draft in drafts]
            # The transport script is set before the first model request. It is
            # a real SDK tool call, with canonical arguments from this model.
            scripted = CensusTransport("anthropic", [
                ToolCall("propose_spec", {"spec": json.dumps(drafts[0])}),
                ToolCall("brain.build_agent", {"workspace_id": wid, "spec_hash": digests[0]}), Text("built"),
                # A second design replaces the first, so it is a second turn: one proposal is applied per turn
                ToolCall("propose_spec", {"spec": json.dumps(drafts[1])}),
                ToolCall("brain.build_agent", {"workspace_id": wid, "spec_hash": digests[1]}), Text("built again")])
            model.handle_async_request = scripted.handle_async_request
            run_id = await rig.start(f"brain:{wid}", token=TOKENS["alice"], request_key="human-build")
            await rig.execute(run_id)
            assert (await rig.result(run_id, token=TOKENS["alice"]))["status"] == "waiting_approval"
            [proposal] = await rig.rows("SELECT receipt FROM operations WHERE run_id=:r AND tool='propose_spec'", r=run_id)
            proposed = json.loads(proposal["receipt"]["model_result"])
            assert (proposed["workspace_id"], proposed["spec_hash"]) == (wid, digests[0])
            assert f"Build hash: brain.build_agent builds this proposal, {digests[0]}." in proposed["note"]
            store = products.store()
            assert store.status(wid)["spec_current"] is None and not host.resident
            assert not [e for e in store._events(wid) if e["type"] == "user_confirmed"]
            [approval] = await rig.approvals(run_id, token=TOKENS["alice"])
            assert (await rig.decide(approval, token=SERVICE_TOKEN)).status_code == 404
            assert store.status(wid)["spec_current"] is None
            assert (await rig.decide(approval, token=TOKENS["alice"], decision="approve_for_session")).status_code == 200
            await rig.execute(run_id)
            assert (await rig.result(run_id, token=TOKENS["alice"]))["status"] == "completed"
            second_run = await rig.start(f"brain:{wid}", token=TOKENS["alice"], request_key="human-build-again")
            await rig.execute(second_run)
            assert (await rig.result(second_run, token=TOKENS["alice"]))["status"] == "completed", "the session grant needs no second card"
            builds = [*await rig.rows("SELECT * FROM operations WHERE run_id=:r AND tool='brain.build_agent' ORDER BY admitted_at", r=run_id),
                      *await rig.rows("SELECT * FROM operations WHERE run_id=:r AND tool='brain.build_agent' ORDER BY admitted_at", r=second_run)]
            assert len(builds) == 2 and all(op["status"] == "succeeded" for op in builds)
            assert builds[0]["approval_id"] == approval["approval_id"] and builds[0]["grant_id"] is None
            [grant] = await rig.rows("SELECT * FROM session_grants WHERE session_id=:s", s=f"brain:{wid}")
            assert builds[1]["approval_id"] is None and builds[1]["grant_id"] == grant["grant_id"]
            confirms = [e for e in store._events(wid) if e["type"] == "user_confirmed"]
            assert len(confirms) == 2
            assert confirms[0]["payload"]["request_id"] == approval["approval_id"]
            assert confirms[1]["payload"]["grant_id"] == grant["grant_id"]
            assert confirms[1]["payload"]["request_id"] == builds[1]["op_id"]
            assert len(store.status(wid)["build_keys"]) == 2
            assert store.status(wid)["client_agent_id"] in host.resident
    try:
        run_async(scenario())
    finally:
        temporary.cleanup()


def test_designer_proposal_has_a_classified_write_and_genuine_lost_reply_fixture():
    from brain import kernel
    from agentogami.contracts import EffectClass, ToolBinding
    proposal = getattr(kernel, "propose_spec", None)
    assert isinstance(proposal, ToolBinding), "designer proposal is not a governed native write"
    assert proposal.spec.effect is EffectClass.WRITE_IDEMPOTENT
    assert proposal.spec.approval.kind == "never"
    assert proposal.spec.idempotency_window_s >= 3600.0
    assert proposal.fixtures and proposal.fixtures[0].callback is proposal.fn


def test_designer_prompt_lists_each_actual_tool_once_in_its_inventory():
    from brain import kernel, prompt
    rendered = prompt.render_static_prompt(prompt_version="p10", tools=[*kernel.brain_tool_names(), *kernel.KNOWLEDGE_TOOLS])
    # brain.build_agent contains a dot; the inventory sentence ends at a dot at the end of a line.
    inventory = " ".join(rendered.split("You have: ", 1)[1].split(".\n", 1)[0].split())
    names = inventory.split(", ")
    assert names == [*kernel.brain_tool_names(), *kernel.KNOWLEDGE_TOOLS]
