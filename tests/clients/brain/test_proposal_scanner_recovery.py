"""03.26 review: new host/scanner recovers real proposal admissions, no model call."""
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from clients.brain.test_designer_kernel import brain_api_db, brain_client, designer_client, TOKENS, _secrets
from agentogami.contracts import StateUnavailable
from brain.records import design_refusal
from brain.ext.research import ResearchStore, derive_snapshot_id, parse_pack_text
from agentogami.hosts.scanner import Scanner
from agentogami.kernel.dispatch.admission import Admission
from agentogami.testing.brain_designer import headers, serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.reference.harness import HarnessClock


@pytest.mark.postgres
@pytest.mark.parametrize("point", ["F2", "F3"])
def test_proposal_scanner_restart_keeps_research_receipt_or_unexecuted_notes_unknown(
        brain_api_db, designer_client, tmp_path, monkeypatch, point):
    from brain.kernel import _PLATFORM
    # RF-22: at p11 the brain offers update_project, not write_adr. This recovery case is about an accepted ADR note before a
    # crashed proposal, as the p10 rollback (and every release before RF-22) still records it, so it serves that tool set.
    from brain import document_tools, kernel as brain_kernel
    monkeypatch.setattr(brain_kernel, "write_adr", document_tools.write_adr, raising=False)
    from agentogami.buildspec_schema import resolve
    from dataclasses import replace
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.product import ProductServices
    from clients.brain.test_designer_kernel import _settings
    # Native accepted notes need the trusted host note binding and Alice's narrow note scope
    # (the same setup as the designer-isolation note consumer); no authority is widened otherwise.
    deploy = designer_client.deploy.model_dump(mode="json")
    for entry in deploy["identity"]["tokens"]:
        if entry["account"] == "t1" and entry["user"] == "u1":
            entry["scopes"].append("workspace.notes")
    designer_client = replace(designer_client, deploy=type(designer_client.deploy).model_validate(deploy))
    settings = _settings(brain_api_db, tmp_path, designer_client)
    products = ProductServices(tmp_path / "w")
    pack = Path(__file__).resolve().parents[2] / "fixtures/research/pack-r17-budgets.js"
    sid = "5d77445a3e406ebf"
    if point == "F2":
        data = parse_pack_text(pack.read_text(encoding="utf-8"))
        data["topics"]["external_memory"] = {"name": "External memory", "proposals": []}
        sid = data["meta"]["snapshot_id"] = derive_snapshot_id(data)
        pack = tmp_path / "accepted-note-pack.js"
        pack.write_text("window.KB = " + json.dumps(data) + ";", encoding="utf-8")
    ResearchStore(tmp_path / "w/.platform").copy_in(pack, sid)
    monkeypatch.setenv("WORKSPACES_DIR", str(tmp_path / "w"))
    clock = HarnessClock(datetime(2026, 10, 14, tzinfo=timezone.utc))
    draft = {"v": 1, "toggles": {}, "system_prompt": "Answer briefly.", "dials": {"max_cost_usd": 0.5}}
    if point == "F3":
        draft["research"] = {"snapshot_id": "5d77445a3e406ebf", "recommendations": ["budgets.R1"]}
    notes = [ToolCall("record_needs", {"statements": "Keep customer details private"}),
             ToolCall("write_adr", {"title": "Retain privacy concern", "ladder_path": "simple",
                 "decision": "Consider external_memory", "alternatives_rejected": "none", "traces_to": "S1",
                 "left_out": "external_memory: S1 - Defer memory until researched"})]
    script = ([ToolCall("research_read", {"ref": "rec:budgets.R1"})] if point == "F3" else notes)
    model = CensusTransport("anthropic", [*script, ToolCall("propose_spec", {
        "spec": json.dumps(draft), "design_title": "Recovered design title"}), Text("done")])
    captured = {}
    real_admit, real_outcome = Admission.admit, Admission.outcome
    async def admit(service, deps, prepared, tool, check_live):
        admitted = await real_admit(service, deps, prepared, tool, check_live)
        if point == "F2" and tool.name == "propose_spec":
            captured["key"] = admitted.operation.idempotency_key
            raise StateUnavailable(commit_unknown=True)
        return admitted
    async def outcome(service, deps, admitted, result, receipt, **kwargs):
        if point == "F3" and admitted.operation.tool == "propose_spec":
            captured.update(key=admitted.operation.idempotency_key, result=result.model_result)
            raise StateUnavailable(commit_unknown=False)
        return await real_outcome(service, deps, admitted, result, receipt, **kwargs)
    async def scenario():
        bound = await host_brain_deps(settings, designer_client, _secrets(), products=products)
        async with serving_designer(settings, designer_client, model, destination=bound, secrets=_secrets(), clock=clock, products=products) as rig:
            wid = (await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})).json()["workspace_id"]
            run_id = await rig.start(f"brain:{wid}", token=TOKENS["alice"], request_key="crashed-proposal")
            with monkeypatch.context() as fault:
                fault.setattr(Admission, "admit", admit)
                fault.setattr(Admission, "outcome", outcome)
                with pytest.raises(StateUnavailable):
                    await rig.execute(run_id)
            [operation] = await rig.rows("SELECT status FROM operations WHERE run_id=:r AND tool='propose_spec'", r=run_id)
            assert operation["status"] == "admitted" and captured["key"]
            if point == "F2":
                # Governed notes: the committed workspace files and their succeeded operations are the
                # authority (the pure message fold no longer sees them). Fold the same persisted arguments.
                from brain import records
                store = products.store()
                notes = {row["tool"]: row for row in await rig.rows(
                    "SELECT tool,status,args FROM operations WHERE run_id=:r AND tool IN ('record_needs','write_adr')", r=run_id)}
                assert {name: row["status"] for name, row in notes.items()} == {"record_needs": "succeeded", "write_adr": "succeeded"}
                assert "[S1] Keep customer details private" in store.read_file(wid, "needs/user-needs.md")
                assert "left out: external_memory" in store.read_file(wid, "decision-log.md")
                state = records.BrainState()
                for name in ("record_needs", "write_adr"):
                    state, _ = records._transition(state, name, notes[name]["args"])
                assert "[S1] Keep customer details private" in state.needs and state.adr_left_out
                assert design_refusal(state, resolve(draft), _PLATFORM) == "", " (G1): the notes never hold the design check"
            requests = len(model.requests)
        # Entirely new bootstrap/compose/runtime/store and deps; no SDK run-local history.
        clock.advance(61)
        # A new host binds new brain services over the same persistent products.
        bound = await host_brain_deps(settings, designer_client, _secrets(), products=products)
        async with serving_designer(settings, designer_client, model, destination=bound, secrets=_secrets(), clock=clock, products=products) as restarted:
            scan = Scanner(restarted.kernel.runtime, reconcile=restarted.kernel.recovery.reconcile_admitted)
            await scan.scan_once()
            [operation] = await restarted.rows("SELECT status,receipt,idempotency_key FROM operations WHERE run_id=:r AND tool='propose_spec'", r=run_id)
            assert operation["status"] == ("succeeded" if point == "F3" else "unknown"), operation
            assert operation["idempotency_key"] == captured["key"]
            store = products.store()
            events = [e for e in store._events(wid) if e["type"] == "spec_proposed"]
            if point == "F3":
                assert len(events) == 1
                assert operation["receipt"]["model_result"] == captured["result"]
                assert json.loads(store.read_file(wid, "design/proposed-spec.json")) == draft
                assert json.loads(captured['result'])['design_title'] == 'Recovered design title'
                assert store.proposal_title(wid) == 'Recovered design title'
            else:
                assert events == [] and not (store._find(wid) / "design/proposed-spec.json").exists()
                assert (await restarted.result(run_id, token=TOKENS["alice"]))["status"] == "needs_reconciliation"
                assert store.proposal_title(wid) is None
            [agent] = (await restarted.api.get('/api/home', headers=headers(TOKENS['alice']))).json()['agents']
            # no design title was recorded for the other points; the agent is named by its purpose line (lane A D14), which the
            # test's needs file holds, until the person renames it
            assert agent['name'] == ('Recovered design title' if point == 'F3' else 'Keep customer details private')
            assert len(model.requests) == requests
    run_async(scenario())
