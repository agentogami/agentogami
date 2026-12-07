"""03.17/03.26: a fresh SDK conversation retains only trusted workspace provenance."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, select, update

from clients.brain.test_designer_isolation import _services
from clients.brain.test_designer_kernel import brain_api_db, brain_client, designer_client, TOKENS, SERVICE_TOKEN, _secrets
from agentogami.testing.brain_build import _BindOnlyHost
from brain.ext.workspace import WorkspaceError
from agentogami.contracts import GuardViolation, NotFound
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.hosts.brain import brain_client_services
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables
from agentogami.testing.brain_designer import headers, serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.reference.harness import HarnessClock

UNREADABLE = {"kind": "request", "parts": [{"part_kind": "future-part", "content": "private-unreadable-source-history"}]}


async def _stop_unreadable(rig, run_id, clock, *, token=TOKENS["alice"]):
    [lease] = await rig.kernel.runtime.claim("worker-died-before-decode", 1)
    assert lease.run_id == run_id
    [run] = await rig.rows("SELECT client_id,tenant_id,session_id FROM runs WHERE run_id=:r", r=run_id)
    async with rig.host.engine.begin() as connection:
        await connection.execute(insert(tables.messages).values(**run, run_id=run_id, idx=0,
            segment_id=lease.segment_id, payload=UNREADABLE, sdk_version="future"))
    assert (await rig.api.post(f"/api/runs/{run_id}/cancel", headers=headers(token))).status_code == 202
    clock.advance(61)
    assert (await rig.kernel.runtime.recover(run_id)).value == "cancelled"
    return await rig.rows("SELECT idx,payload FROM messages WHERE run_id=:r ORDER BY idx", r=run_id)


async def _fresh(rig, source, key):
    response = await rig.api.post(f"/api/runs/{source}/continue-fresh", headers=headers(TOKENS["alice"]),
        json={"input": "Build the checked fresh design", "request_key": key})
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


@pytest.mark.postgres
@pytest.mark.parametrize("depth,change_owner", [(1, False), (2, False), (1, True)], ids=["fresh", "chained", "owner-recheck"])
def test_brain_fresh_api_restarts_native_proposal_and_human_approved_build(
        brain_api_db, designer_client, depth, change_owner):
    from pydantic_ai.messages import ModelMessagesTypeAdapter
    with TemporaryDirectory(prefix="f0317-") as folder:
        path = Path(folder)
        settings, products, host, bound = _services(brain_api_db, path, designer_client)
        reopened_products = ProductServices(products.root)
        reopened_host = _BindOnlyHost()
        reopened_bound = brain_client_services(settings.client_id, reopened_products, reopened_host,
                                                budget_ceiling=designer_client.spec.budget.per_run)
        draft = {"v": 1, "toggles": {}, "system_prompt": "Answer the fresh request.", "dials": {"max_cost_usd": 0.5}}
        digest = "sha256:" + hashlib.sha256(json.dumps(draft, indent=2).encode()).hexdigest()
        clock = HarnessClock(datetime(2026, 10, 14, tzinfo=timezone.utc))
        model = CensusTransport("anthropic", [])
        async def scenario():
            originals = {}
            async with serving_designer(settings, designer_client, model, destination=bound, secrets=_secrets(), clock=clock, products=products) as rig:
                wid = (await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})).json()["workspace_id"]
                source = await rig.start(f"brain:{wid}", token=TOKENS["alice"], request_key="old-conversation")
                for link in range(depth):
                    originals[source] = await _stop_unreadable(rig, source, clock)
                    source = await _fresh(rig, source, f"fresh-{link}")
                fresh = source
                [current] = await rig.rows("SELECT session_id FROM runs WHERE run_id=:r", r=fresh)
                assert current["session_id"].startswith("session_") and current["session_id"] != f"brain:{wid}"
            script = CensusTransport("anthropic", [ToolCall("propose_spec", {"spec": json.dumps(draft)}),
                ToolCall("brain.build_agent", {"workspace_id": wid, "spec_hash": digest}), Text("built")])
            model.handle_async_request = script.handle_async_request
            async with serving_designer(settings, designer_client, model, destination=reopened_bound, secrets=_secrets(), clock=clock, products=reopened_products) as restarted:
                await restarted.execute(fresh)
                assert (await restarted.result(fresh, token=TOKENS["alice"]))["status"] == "waiting_approval"
                [proposal] = await restarted.rows("SELECT status,receipt FROM operations WHERE run_id=:r AND tool='propose_spec'", r=fresh)
                assert proposal["status"] == "succeeded" and proposal["receipt"]["destination"]["workspace_id"] == wid
                [approval] = await restarted.approvals(fresh, token=TOKENS["alice"])
                assert (await restarted.decide(approval, token=SERVICE_TOKEN)).status_code == 404
                assert (await restarted.decide(approval, token=TOKENS["alice"])).status_code == 200
                store = reopened_products.store()
                if change_owner:
                    with store.writer(wid):
                        status = store.status(wid)
                        status["principal"]["subject_id"] = "u2"
                        store._write_status(wid, status)
                await restarted.execute(fresh)
                if change_owner:
                    assert not reopened_host.resident and store.status(wid)["spec_current"] is None
                    assert not [e for e in store._events(wid) if e["type"] == "user_confirmed"]
                else:
                    assert (await restarted.result(fresh, token=TOKENS["alice"]))["status"] == "completed"
                    assert store.status(wid)["client_agent_id"] in reopened_host.resident
                    [build] = await restarted.rows("SELECT status,approval_id FROM operations WHERE run_id=:r AND tool='brain.build_agent'", r=fresh)
                    assert build == {"status": "succeeded", "approval_id": approval["approval_id"]}
                rows = await restarted.rows("SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=fresh)
                ModelMessagesTypeAdapter.validate_json(json.dumps([row["payload"] for row in rows]))
                assert "private-unreadable-source-history" not in json.dumps(rows)
                for old, snapshot in originals.items():
                    assert await restarted.rows("SELECT idx,payload FROM messages WHERE run_id=:r ORDER BY idx", r=old) == snapshot
        run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("attack", ["missing", "ambiguous", "source-binding", "forged-pointer", "ordinary-session",
                                  "cycle", "foreign-subject", "foreign-tenant", "missing-request", "bound"])
def test_brain_fresh_provenance_attacks_never_bind_or_write_an_owned_workspace(
        brain_api_db, designer_client, tmp_path, monkeypatch, attack):
    from agentogami.hosts import brain
    settings, products, host, bound = _services(brain_api_db, tmp_path, designer_client)
    clock = HarnessClock(datetime(2026, 10, 14, tzinfo=timezone.utc))
    model = CensusTransport("anthropic", [])
    async def scenario():
        async with serving_designer(settings, designer_client, model, destination=bound, secrets=_secrets(), clock=clock, products=products) as rig:
            wid = (await rig.api.post("/api/workspaces", headers=headers(TOKENS["alice"]), json={})).json()["workspace_id"]
            source = await rig.start(f"brain:{wid}", token=TOKENS["alice"], request_key="owned-source")
            original = await _stop_unreadable(rig, source, clock)
            other = None
            if attack in {"forged-pointer", "foreign-subject", "foreign-tenant"}:
                actor = {"foreign-subject": "bob", "foreign-tenant": "carol"}.get(attack, "alice")
                target = (await rig.api.post("/api/workspaces", headers=headers(TOKENS[actor]), json={})).json()["workspace_id"]
                other = await rig.start(f"brain:{target}", token=TOKENS[actor], request_key="other-source")
                await _stop_unreadable(rig, other, clock, token=TOKENS[actor])
                if actor != "alice":
                    refused = await rig.api.post(f"/api/runs/{other}/continue-fresh", headers=headers(TOKENS["alice"]),
                        json={"input": "steal foreign source", "request_key": "forbidden-source"})
                    assert refused.status_code == 404
                    assert await rig.rows("SELECT run_id FROM run_requests WHERE request_key='"
                                          + request_key_digest("forbidden-source") + "'") == []
            fresh = await _fresh(rig, source, "owned-fresh")
            async with rig.host.engine.begin() as connection:
                events = tables.outbox_events
                row = dict((await connection.execute(select(events).where(
                    events.c.run_id == fresh, events.c.type == "run.admitted"))).mappings().one())
                if attack == "missing":
                    await connection.execute(delete(events).where(events.c.event_id == row["event_id"]))
                elif attack == "ambiguous":
                    await connection.execute(insert(events).values(**{**row, "event_id": "ev_" + uuid4().hex, "seq": row["seq"] + 1000}))
                elif attack == "source-binding":
                    [old] = (await connection.execute(select(events).where(events.c.run_id == source,
                        events.c.type == "run.admitted"))).mappings().all()
                    # Authority binds the scoped envelope; the display payload's
                    # duplicate session name may legitimately be redacted.
                    await connection.execute(update(events).where(events.c.event_id == old["event_id"]).values(
                        session_id="session_" + "0" * 32))
                elif attack in {"forged-pointer", "cycle", "foreign-subject", "foreign-tenant"}:
                    pointer = fresh if attack == "cycle" else other
                    await connection.execute(update(events).where(events.c.event_id == row["event_id"]).values(
                        payload={**row["payload"], "fresh_from": pointer}))
                    if attack == "cycle":
                        # Keep all other provenance consistent, so the cycle itself must refuse.
                        fingerprint = hashlib.sha256(json.dumps({"action": "continue_fresh", "source": fresh,
                            "input": "Build the checked fresh design"}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
                        await connection.execute(update(tables.run_requests).where(
                            tables.run_requests.c.run_id == fresh).values(fingerprint=fingerprint))
                elif attack == "missing-request":
                    await connection.execute(delete(tables.run_requests).where(tables.run_requests.c.run_id == fresh))
            if attack == "ordinary-session":
                assert (await rig.api.post(f"/api/runs/{fresh}/cancel", headers=headers(TOKENS["alice"]))).status_code == 202
                fresh = await rig.start("session_" + uuid4().hex, token=TOKENS["alice"], request_key="invented-association",
                    prompt=f"fresh_from={source}; workspace={wid}")
            if attack == "bound":
                monkeypatch.setattr(brain, "_MAX_FRESH_HOPS", 0)
            scripted = CensusTransport("anthropic", [ToolCall("propose_spec", {"spec": json.dumps({
                "v": 1, "toggles": {}, "system_prompt": "Should refuse.", "dials": {"max_cost_usd": 0.5}})}), Text("refused")])
            model.handle_async_request = scripted.handle_async_request
            if attack == "ambiguous":
                [lease] = await rig.kernel.runtime.claim("ambiguous-admission-worker", 1)
                assert lease.run_id == fresh
                async with rig.host.units(lease.scope) as uow:
                    run = await uow.runs.get(fresh)
                identity = rig.kernel.runtime._recovery_deps(run, lease.segment_id).identity
                with pytest.raises(WorkspaceError, match="missing or ambiguous"):
                    await brain._fresh_workspace(rig.host.units, identity)
                # Workspace history validation now rejects before attachment
                # loading or native preparation; no model/tool may consume it.
                with pytest.raises(GuardViolation, match="missing or ambiguous"):
                    await rig.kernel.runtime.execute(lease)
            elif attack in {"missing", "foreign-subject", "foreign-tenant", "source-binding",
                            "forged-pointer", "cycle", "missing-request"}:
                with pytest.raises((GuardViolation, NotFound)):
                    await rig.execute(fresh)
            else:
                await rig.execute(fresh)
            assert await rig.rows("SELECT op_id FROM operations WHERE run_id=:r", r=fresh) == []
            store = products.store()
            assert not (store._find(wid) / "design/proposed-spec.json").exists()
            assert store._events(wid) == [] and not host.resident
            assert await rig.rows("SELECT idx,payload FROM messages WHERE run_id=:r ORDER BY idx", r=source) == original
    run_async(scenario())
