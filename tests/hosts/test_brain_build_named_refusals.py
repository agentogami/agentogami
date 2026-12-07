"""Live defect D2: brain.build_agent was refused with only "This call could not be authorized.".

Two independent causes, both raised in tool preparation and swallowed by dispatch: (a) the packaged policy carries
approvals and a fresh workspace builds under the `assist` profile (rule approval-under-assist); (b) the model built the
propose_spec hash while a typed draft (propose_agent_ops) is the design that gets built. Preparation refuses before any
operation or card exists, so the refusal itself must tell the model the rule and the next step.
"""
import hashlib
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool

import yaml

pytestmark = pytest.mark.postgres
PURPOSE = "You are the typed designer agent for the cafe."
DESIGN = [{"op": "set_purpose", "text": PURPOSE, "evidence": say()},
          {"op": "set_guardrail", "setting": "budget_per_run", "value": 0.5, "evidence": say("Help café staff")}]
BUILDSPEC = {"v": 1, "toggles": {}, "system_prompt": "You are a different BuildSpec agent.", "dials": {"max_cost_usd": 0.5}}


def _rules(check):
    report = check["report"]
    return {r["rule"] for r in [*report["refusals"], *((report.get("validation") or {}).get("refusals") or [])]}


def _drive(brain_api_db, brain_client, tmp_path, *, profile, script):
    """Run one designer turn; return (tool results as the model saw them, pending approvals, hashes)."""
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    deploy_path = brain_client / "deploy" / "dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"].append("workspace.build")
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "named-refusal-workspaces")
    actor = _who(settings.client_id)
    wid = products.create(actor)
    seen = {}

    def typed_hash():
        from brain import designer_ops as ops
        return "sha256:" + ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH)).spec_hash

    def proposal_hash():
        text = products.owned(actor, wid).read_file(wid, "design/proposed-spec.json")
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()

    def build_with(which):
        async def request(_):
            return ToolCall("brain.build_agent", {"workspace_id": wid, "spec_hash": which()})
        return request

    model = CensusTransport("anthropic", script(wid, typed_hash, proposal_hash, build_with))

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    if profile in ("act", "assist"):   # P9: assist refuses only as the client's explicit choice
                        chosen = await api.put(f"/api/workspaces/{wid}/composition/profile", headers=_headers(),
                            json={"profile": profile, "expected_revision": 0})
                        assert chosen.status_code == 200, chosen.text
                    started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                        json={"input": f"{WORDS}. Please design it and build it.", "request_key": "named-refusal"})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker("designer", 1)
                    await kernel.runtime.execute(lease)
                    seen["pending"] = (await api.get("/api/approvals", headers=_headers())).json()
                    seen["check"] = (await api.get(f"/api/workspaces/{wid}/composition", headers=_headers())).json()
                    try:
                        seen["typed"] = typed_hash()
                    except Exception:
                        seen["typed"] = None
    on_the_host(brain_client, scenario())
    results = [block["content"][0]["text"] for message in json.loads(model.requests[-1].body)["messages"]
               for block in message.get("content", []) if isinstance(block, dict) and block.get("type") == "tool_result"]
    return results, seen


def test_a_read_only_design_the_client_chose_to_build_as_assist_is_not_refused_by_the_deployments_approval_rules(
        brain_api_db, brain_client, tmp_path, caplog):
    """D5 (e2e golden bakery). This was live defect D2's case (a): the packaged policy carries approvals, so an explicit
    assist choice was refused (approval-under-assist) even for a design with no tool those approvals are about. They are
    the deployment's own tools' rules, so such a design now builds as assist: the card appears, the Composition check is
    green, and nothing is logged as refused. (An agent that can write keeps the refusal, with its named rule: unit-tested
    in tests/kernel/compose/test_validate.py.)"""
    caplog.set_level("WARNING")
    script = lambda wid, typed, proposal, build_with: [ToolCall("record_needs", {"statements": WORDS}),
        ToolCall("propose_agent_ops", {"ops": DESIGN}), build_with(typed), Text("Waiting for the client's approval.")]
    results, seen = _drive(brain_api_db, brain_client, tmp_path, profile="assist", script=script)
    assert "approval-under-assist" not in " ".join(results), results
    [card] = seen["pending"]
    assert json.loads(card["description"])["card"]["profile"]["value"] == "assist"
    assert seen["check"]["source_hash"] == seen["typed"] and "approval-under-assist" not in _rules(seen["check"])
    assert not any("_SpecRefused" in record.getMessage() for record in caplog.records)


def test_a_build_of_the_propose_spec_hash_while_a_typed_draft_exists_names_the_hash_to_build_and_then_builds(
        brain_api_db, brain_client, tmp_path):
    script = lambda wid, typed, proposal, build_with: [ToolCall("record_needs", {"statements": WORDS}),
        ToolCall("propose_agent_ops", {"ops": DESIGN}), ToolCall("propose_spec", {"spec": json.dumps(BUILDSPEC)}),
        build_with(proposal), build_with(typed), Text("Waiting for the client's approval.")]
    results, seen = _drive(brain_api_db, brain_client, tmp_path, profile="act", script=script)
    proposed, wrong = results[2], results[3]
    assert seen["typed"] in proposed, "propose_spec says the typed draft is the design that gets built"
    assert ("Build hash: brain.build_agent builds the typed draft, " + seen["typed"]) in proposed and "is not built while that draft exists" in proposed
    assert "could not be authorized" not in wrong
    assert seen["typed"] in wrong and "propose_agent_ops" in wrong
    # D6: the check reports the hash build_agent builds (not the propose_spec text's) and no refusals under "act"
    assert seen["check"]["source_hash"] == seen["typed"] and _rules(seen["check"]) == set()
    [card] = seen["pending"]
    assert json.loads(card["description"])["source_hash"] == seen["typed"]


def test_a_build_with_no_design_yet_says_to_propose_one_first(brain_api_db, brain_client, tmp_path):
    script = lambda wid, typed, proposal, build_with: [ToolCall("brain.build_agent", {
        "workspace_id": wid, "spec_hash": "sha256:" + "a" * 64}), Text("No design yet.")]
    results, seen = _drive(brain_api_db, brain_client, tmp_path, profile="act", script=script)
    assert "could not be authorized" not in results[-1]
    assert "no design to build yet" in results[-1].lower() and "propose_agent_ops" in results[-1]
    assert seen["pending"] == []


# -- (P3): the brain never has to name its workspace -----------------------------------------------------------------

def test_a_build_without_a_workspace_id_builds_the_bound_workspace_and_the_draft_result_carries_the_id(
        brain_api_db, brain_client, tmp_path):
    def script(wid, typed, proposal, build_with):
        async def bare(_):
            return ToolCall("brain.build_agent", {"spec_hash": typed()})
        return [ToolCall("record_needs", {"statements": WORDS}), ToolCall("propose_agent_ops", {"ops": DESIGN}), bare,
                Text("Waiting for the client's approval.")]
    results, seen = _drive(brain_api_db, brain_client, tmp_path, profile="act", script=script)
    assert '"workspace_id": "ws_' in results[1], "the draft result names the workspace, as propose_spec's did"
    [card] = seen["pending"]
    described = json.loads(card["description"])
    assert described["source_hash"] == seen["typed"] and described["workspace_id"] == json.loads(results[1])["workspace_id"]
    assert "workspace_id" not in card["args"], "the approved call is bound to the run's workspace, not to a model's word"


def test_a_build_naming_another_workspace_is_refused_by_name(brain_api_db, brain_client, tmp_path):
    def script(wid, typed, proposal, build_with):
        async def foreign(_):
            return ToolCall("brain.build_agent", {"workspace_id": "ws_" + "0" * 12, "spec_hash": typed()})
        return [ToolCall("record_needs", {"statements": WORDS}), ToolCall("propose_agent_ops", {"ops": DESIGN}), foreign,
                Text("Refused.")]
    results, seen = _drive(brain_api_db, brain_client, tmp_path, profile="act", script=script)
    assert "could not be authorized" not in results[-1] and "not this session's workspace" in results[-1]
    assert seen["pending"] == [], "no card exists for a workspace the run is not bound to"
