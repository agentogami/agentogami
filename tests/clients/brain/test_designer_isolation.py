"""03.26: actual host bindings and call-bound proposal history fail closed."""
import hashlib
import json

import pytest

from clients.brain.test_designer_kernel import brain_api_db, brain_client, designer_client, TOKENS, _secrets, _settings
from brain import draft_check
from brain.records import brain_state
from brain.ext.research import ResearchStore
from agentogami.testing.brain_build import _BindOnlyHost
from agentogami.hosts.brain import brain_client_services
from agentogami.hosts.product import ProductServices
from agentogami.testing.brain_designer import headers, serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


def _services(schema, path, client):
    settings = _settings(schema, path, client)
    products = ProductServices(path / "w")
    host = _BindOnlyHost()
    bound = brain_client_services(settings.client_id, products, host, budget_ceiling=client.spec.budget.per_run)
    return settings, products, host, bound


@pytest.mark.postgres
@pytest.mark.parametrize("attack", ["subject", "tenant", "session", "workspace", "changed-owner"])
def test_designer_current_binding_refuses_other_subject_tenant_session_and_owner_change(
        brain_api_db, designer_client, tmp_path, attack):
    settings, products, host, bound = _services(brain_api_db, tmp_path, designer_client)
    model = CensusTransport("anthropic", [])
    async def scenario():
        async with serving_designer(settings, designer_client, model, destination=bound, secrets=_secrets(), products=products) as rig:
            created = await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})
            wid = created.json()["workspace_id"]
            store = products.store()
            content = json.dumps({"v": 1, "toggles": {}, "dials": {"max_cost_usd": 0.5}})
            store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
            target = wid
            if attack == "workspace":
                target = (await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})).json()["workspace_id"]
                store.write_file(target, "design/proposed-spec.json", content, authority="brain")
            scripted = CensusTransport("anthropic", [ToolCall("brain.build_agent", {
                "workspace_id": target, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()}), Text("refused")])
            model.handle_async_request = scripted.handle_async_request
            actor = {"subject": "bob", "tenant": "carol"}.get(attack, "alice")
            session = f"other:{wid}" if attack == "session" else f"brain:{wid}"
            if attack in {"subject", "tenant"}:
                before = {table: await rig.rows(f"SELECT * FROM {table} WHERE client_id=:client", client=settings.client_id)
                    for table in ("runs", "run_requests", "budget_scopes", "outbox_events")}
                response = await rig.api.post(f"/api/sessions/{session}/runs", headers=headers(TOKENS[actor]),
                    json={"input": "foreign first turn", "request_key": "refused-binding"})
                assert response.status_code == 404
                for table, rows in before.items():
                    assert await rig.rows(f"SELECT * FROM {table} WHERE client_id=:client", client=settings.client_id) == rows
                assert not host.resident and store.status(wid)["spec_current"] is None
                assert not [e for e in store._events(wid) if e["type"] == "user_confirmed"]
                return
            run_id = await rig.start(session, token=TOKENS[actor], request_key="refused-binding")
            await rig.execute(run_id)
            if attack == "changed-owner":
                [approval] = await rig.approvals(run_id, token=TOKENS["alice"])
                assert (await rig.decide(approval, token=TOKENS["alice"])).status_code == 200
                with store.writer(wid):
                    status = store.status(wid)
                    status["principal"]["subject_id"] = "u2"
                    store._write_status(wid, status)
                await rig.execute(run_id)
            else:
                assert await rig.rows("SELECT op_id FROM operations WHERE run_id=:r", r=run_id) == []
            assert not host.resident and store.status(wid)["spec_current"] is None
            assert store.status(target)["spec_current"] is None
            assert not [e for e in store._events(wid) if e["type"] == "user_confirmed"]
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("dials", [{"max_cost_usd": 41.0}, {"max_cost_usd": float("inf")},
                                  {"max_cost_usd": float("nan")}, {"max_cost_usd": True},
                                  {"max_cost_usd": 0}, {"max_cost_usd": 0.5, "max_turns": 9999}])
def test_designer_proposal_never_writes_invalid_or_platform_managed_budget_dials(
        brain_api_db, designer_client, tmp_path, dials):
    settings, products, host, bound = _services(brain_api_db, tmp_path, designer_client)
    model = CensusTransport("anthropic", [ToolCall("propose_spec", {
        "spec": json.dumps({"v": 1, "toggles": {}, "system_prompt": "Answer briefly.", "dials": dials})}), Text("refused")])
    async def scenario():
        async with serving_designer(settings, designer_client, model, destination=bound, secrets=_secrets(), products=products) as rig:
            wid = (await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})).json()["workspace_id"]
            store = products.store()
            before = (store._find(wid) / "status.json").read_bytes()
            run_id = await rig.start(f"brain:{wid}", token=TOKENS["alice"], request_key="refused-dial")
            await rig.execute(run_id)
            [operation] = await rig.rows("SELECT status,receipt FROM operations WHERE run_id=:r", r=run_id)
            assert operation["status"] == "failed" and operation["receipt"]["destination"] is None
            assert any(name in operation["receipt"]["model_result"] for name in dials), operation["receipt"]
            assert not (store._find(wid) / "design/proposed-spec.json").exists()
            assert before == (store._find(wid) / "status.json").read_bytes()
            assert store._events(wid) == [] and not host.resident
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("research_batch", ["same", "prior"])
def test_designer_proposal_consumes_accepted_notes_but_only_prior_canonical_research(
        brain_api_db, designer_client, tmp_path, monkeypatch, research_batch):
    from dataclasses import replace
    from agentogami.hosts.brain import host_brain_deps
    deploy = designer_client.deploy.model_dump(mode="json")
    for entry in deploy["identity"]["tokens"]:
        if entry["account"] == "t1" and entry["user"] == "u1":
            entry["scopes"].append("workspace.notes")
    designer_client = replace(designer_client, deploy=type(designer_client.deploy).model_validate(deploy))
    settings = _settings(brain_api_db, tmp_path, designer_client)
    products = ProductServices(tmp_path / "w")
    pack = tmp_path / "w/.platform"
    from pathlib import Path
    research_fixture = Path(__file__).resolve().parents[2] / "fixtures/research/pack-r17-budgets.js"
    ResearchStore(pack).copy_in(research_fixture, "5d77445a3e406ebf")
    monkeypatch.setenv("WORKSPACES_DIR", str(tmp_path / "w"))
    seen = []
    real_check = draft_check.check_draft
    def observe(draft, *, messages=None, _notes=None, _prepare=None):
        state = brain_state(messages or ()) if _notes is None else _notes.with_history(messages or ())
        seen.append(state.needs)
        return real_check(draft, messages=messages, _notes=_notes, _prepare=_prepare)
    monkeypatch.setattr(draft_check, "check_draft", observe)
    draft = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Answer briefly.", "dials": {"max_cost_usd": 0.5},
                        "research": {"snapshot_id": "5d77445a3e406ebf", "recommendations": ["budgets.R1"]}})
    note = ("record_needs", {"statements": "Private proposal notes"})
    proposal = ("propose_spec", {"spec": draft})
    script = ([ToolCall(*note), ToolCall("research_read", {"ref": "rec:budgets.R1"}, also=(proposal,))]
              if research_batch == "same" else
              [ToolCall(*note), ToolCall("research_read", {"ref": "rec:budgets.R1"}), ToolCall(*proposal)])
    model = CensusTransport("anthropic", [*script, Text("done")])
    async def scenario():
        bound = await host_brain_deps(settings, designer_client, _secrets(), products=products)
        async with serving_designer(settings, designer_client, model, destination=bound, secrets=_secrets(), products=products) as rig:
            wid = (await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})).json()["workspace_id"]
            run_id = await rig.start(f"brain:{wid}", token=TOKENS["alice"], request_key="history-binding")
            await rig.execute(run_id)
            [note_operation] = await rig.rows("SELECT status FROM operations WHERE run_id=:r AND tool='record_needs'", r=run_id)
            assert note_operation["status"] == "succeeded"
            assert "[S1] Private proposal notes" in products.store().read_file(wid, "needs/user-needs.md")
            [operation] = await rig.rows("SELECT status,receipt FROM operations WHERE run_id=:r AND tool='propose_spec'", r=run_id)
            assert operation["status"] == ("failed" if research_batch == "same" else "succeeded"), operation["receipt"]
            assert (products.store()._find(wid) / "design/proposed-spec.json").exists() == (research_batch == "prior")
    run_async(scenario())
    assert seen and "[S1] Private proposal notes" in seen[0]
