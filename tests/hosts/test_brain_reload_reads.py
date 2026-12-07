"""05.19 native designer reload: persisted attribution precedes every read."""

import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import delete, insert, select, text, update
from test_admin_kernel_reads import settle_admin_exports
from test_api import (
    ALICE, BOB, CAROL, OPS, TABLE, Clock, api_client, api_db, no_network,
    on_the_host, serving, token_entry, with_tokens,
)
from test_workspace_run_attribution import stop_with_unreadable_history, workspace_client
from wiring_harness import settings_for

from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity, Scope
from brain.build import build_agent
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.testing.census.models import CensusTransport, Text


@pytest.mark.postgres
def test_t0519_brain_result_reloads_active_and_terminal_with_exact_owner_scope(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("br")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [Text("persisted reload answer")])

    async def scenario():
        settings = settings_for(api_db, tmp, root)
        async with serving(settings, root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                other = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                admitted = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "reload while active", "request_key": "reload-result"})
                assert admitted.status_code == 202, admitted.text
                run_id = admitted.json()["run_id"]
                url = f"/api/workspaces/{wid}/brain/runs/{run_id}"
                for expected in ("admitted", "running", "completed"):
                    response = await client.get(url, headers=ALICE)
                    assert response.status_code == 200, response.text
                    generic = await client.get(f"/api/runs/{run_id}", headers=ALICE)
                    assert response.json() == generic.json()
                    assert response.json()["status"] == expected
                    if expected == "admitted":
                        [lease] = await api.kernel.runtime.claim("reload-result-worker", 1)
                    elif expected == "running":
                        await api.kernel.runtime.execute(lease)
                async with api.host.engine.begin() as conn:
                    original = dict((await conn.execute(select(tables.runs).where(
                        tables.runs.c.run_id == run_id))).mappings().one())
                    for boundary in ("child", "client_id", "tenant_id"):
                        hostile = {**original, "run_id": run_id + "-" + boundary}
                        if boundary == "child":
                            hostile["parent_run_id"] = run_id
                        else:
                            hostile["root_run_id"] = hostile["run_id"]
                            hostile[boundary] = "foreign"
                            hostile["principal"] = {**original["principal"], boundary: "foreign"}
                        await conn.execute(insert(tables.runs).values(**hostile))
                for who in (BOB, CAROL, OPS):
                    assert (await client.get(url, headers=who)).status_code == 404
                assert (await client.get(f"/api/workspaces/{other}/brain/runs/{run_id}", headers=ALICE)).status_code == 404
                for boundary in ("child", "client_id", "tenant_id"):
                    response = await client.get(url + "-" + boundary, headers=ALICE)
                    assert response.status_code == 404, response.text
        # Rebuild the actual host, kernel and bearer authenticator from persisted state.
        async with serving(settings, root, model=model) as restarted:
            async with workspace_client(restarted, root) as (client, products):
                response = await client.get(url, headers=ALICE)
                assert response.status_code == 200, response.text
                assert response.json()["output"] == "persisted reload answer"
                assert response.json()["status"] == "completed" and len(model.requests) == 1

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("fault", ["missing-admission", "missing-request", "forged-source", "malformed-owner",
    "corrupt-messages", "missing-messages", "ambiguous-order"])
def test_t0519_brain_reload_refuses_canonical_failures_without_fallback_or_writes(api_db, tmp_path_factory, fault):
    tmp = tmp_path_factory.mktemp("br")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [Text("private canonical answer"), Text("second private answer")])

    async def snapshot(api):
        async with api.host.engine.connect() as conn:
            return {table.name: sorted(repr(dict(row)) for row in (await conn.execute(select(table))).mappings())
                for table in tables.metadata.sorted_tables if table is not tables.messages or fault != "missing-messages"}

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                run_id = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "private canonical question", "request_key": "failure-first"})).json()["run_id"]
                [lease] = await api.kernel.runtime.claim("failure-worker", 1)
                await api.kernel.runtime.execute(lease)
                if fault == "ambiguous-order":
                    second = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                        json={"input": "second private question", "request_key": "failure-second"})).json()["run_id"]
                    [lease] = await api.kernel.runtime.claim("failure-next-worker", 1)
                    await api.kernel.runtime.execute(lease)
                await settle_admin_exports(api)
                planted = Path(products.store().brain_transcript_path(wid))
                planted.parent.mkdir(exist_ok=True)
                planted.write_text("PRIVATE JSONL FALLBACK MUST NEVER APPEAR", encoding="utf-8")
                async with api.host.engine.begin() as conn:
                    events = tables.outbox_events
                    if fault == "missing-admission":
                        await conn.execute(delete(events).where(events.c.run_id == run_id, events.c.type == "run.admitted"))
                    elif fault == "missing-request":
                        await conn.execute(delete(tables.run_requests).where(tables.run_requests.c.run_id == run_id))
                    elif fault in {"forged-source", "malformed-owner"}:
                        payload = dict(await conn.scalar(select(events.c.payload).where(
                            events.c.run_id == run_id, events.c.type == "run.admitted")))
                        if fault == "forged-source":
                            payload["fresh_from"] = "run_private_forged_source"
                        else:
                            payload["workspace"]["subject_id"] = False
                        await conn.execute(update(events).where(events.c.run_id == run_id,
                            events.c.type == "run.admitted").values(payload=payload))
                    elif fault == "corrupt-messages":
                        row = dict((await conn.execute(select(tables.messages).where(
                            tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx.desc()).limit(1))).mappings().one())
                        await conn.execute(insert(tables.messages).values(**{**row, "idx": row["idx"] + 1,
                            "payload": {"private": "corrupt canonical message"}}))
                    elif fault == "missing-messages":
                        await conn.execute(text("ALTER TABLE messages RENAME TO unavailable_brain_messages"))
                    else:
                        created = await conn.scalar(select(tables.runs.c.created_at).where(tables.runs.c.run_id == run_id))
                        await conn.execute(update(tables.runs).where(tables.runs.c.run_id == second).values(created_at=created))
                try:
                    before = await snapshot(api)
                    response = await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)
                    assert response.status_code == (409 if fault == "corrupt-messages" else 500), response.text
                    assert "private" not in response.text.lower() and "FALLBACK" not in response.text
                    result = await client.get(f"/api/workspaces/{wid}/brain/runs/{run_id}", headers=ALICE)
                    metadata_fault = fault in {"missing-admission", "missing-request", "forged-source", "malformed-owner"}
                    assert result.status_code == (500 if metadata_fault else 200), result.text
                    assert await snapshot(api) == before, "GET changed persisted kernel state"
                    assert planted.read_text(encoding="utf-8") == "PRIVATE JSONL FALLBACK MUST NEVER APPEAR"
                finally:
                    if fault == "missing-messages":
                        async with api.host.engine.begin() as conn:
                            await conn.execute(text("ALTER TABLE unavailable_brain_messages RENAME TO messages"))

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0519_brain_reload_excludes_actual_designed_roots_and_fresh_ordinary_descendants(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("br")
    root = api_client(tmp)
    clock = Clock()
    model = CensusTransport("anthropic", [Text("brain answer"), Text("designed fresh answer"), Text("designed next answer")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model, clock=clock) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                brain = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "brain question", "request_key": "namespace-brain"})).json()["run_id"]
                [lease] = await api.kernel.runtime.claim("namespace-brain-worker", 1)
                await api.kernel.runtime.execute(lease)
                # A designed namespace requires its workspace's actual kernel
                # build. Reuse test_designed_start_refusal's durable destination
                # fixture, including real preparation, registration and binding.
                request = {"input": "designed source", "request_key": "namespace-designed"}
                unbuilt = await client.post(f"/api/sessions/agent:{wid}/runs", headers=ALICE, json=request)
                assert unbuilt.status_code == 400, unbuilt.text
                async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                    run = await uow.runs.get(brain)
                    assert await uow.session.scalar(select(tables.run_requests.c.run_id).where(
                        tables.run_requests.c.request_key == request_key_digest(request["request_key"]))) is None
                store = products.owned(run.principal, wid)
                content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Designed namespace fixture."})
                store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
                destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid,
                    client=api.kernel.client)
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                    run_id=run.run_id, root_run_id=run.run_id, parent_run_id=None, segment_id="namespace-build",
                    generation=run.generation, policy_revision=run.policy_revision)
                prepared = await prepare_write(identity, build_agent.spec, tool_call_id="namespace-build",
                    args={"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()},
                    context=ClientToolContext(destination))
                built = await destination.execute_async(AuthorizedAction(prepared=prepared,
                    approval_id="existing-destination-boundary-fixture", reservation_id=None,
                    generation=run.generation, idempotency_key="namespace-build"))
                assert built.kind is OutcomeKind.SUCCESS, built
                binding = store.status(wid)["spec_ref"]
                assert binding == built.receipt["spec_ref"] == prepared.model_dump(mode="json")["preconditions"]["build_manifest"]["spec_ref"]
                assert binding["spec_hash"] != api.kernel.spec_ref.spec_hash
                designed = await client.post(f"/api/sessions/agent:{wid}/runs", headers=ALICE,
                    json=request)
                assert designed.status_code == 202, designed.text
                source = designed.json()["run_id"]
                async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                    assert (await uow.runs.get(source)).spec_hash == binding["spec_hash"]
                await stop_with_unreadable_history(api, client, source, clock)
                fresh = await client.post(f"/api/runs/{source}/continue-fresh", headers=ALICE,
                    json={"input": "designed fresh question", "request_key": "namespace-fresh"})
                assert fresh.status_code == 202, fresh.text
                fresh_id = fresh.json()["run_id"]
                [lease] = await api.kernel.runtime.claim("namespace-fresh-worker", 1)
                await api.kernel.runtime.execute(lease)
                async with api.host.engine.connect() as conn:
                    fresh_session = await conn.scalar(select(tables.runs.c.session_id).where(tables.runs.c.run_id == fresh_id))
                follow = await client.post(f"/api/sessions/{fresh_session}/runs", headers=ALICE,
                    json={"input": "designed next question", "request_key": "namespace-follow"})
                assert follow.status_code == 202, follow.text
                follow_id = follow.json()["run_id"]
                [lease] = await api.kernel.runtime.claim("namespace-follow-worker", 1)
                await api.kernel.runtime.execute(lease)
                for run_id in (source, fresh_id, follow_id):
                    response = await client.get(f"/api/workspaces/{wid}/brain/runs/{run_id}", headers=ALICE)
                    assert response.status_code == 404, response.text
                projection = await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)
                assert projection.status_code == 200, projection.text
                assert projection.json()["latest_run_id"] == brain
                assert projection.json()["session_id"] == f"brain:{wid}"
                assert [p["text"] for m in projection.json()["messages"] for p in m["parts"]] == ["brain question", "brain answer"]
                assert "designed" not in projection.text and len(model.requests) == 3

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0519_brain_reload_rechecks_current_identity_kind_and_revocation_after_restart(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("br")
    root = api_client(tmp)

    async def scenario():
        settings = settings_for(api_db, tmp, root)
        async with serving(settings, root) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                run_id = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "private old identity", "request_key": "identity-reload"})).json()["run_id"]
        urls = [f"/api/workspaces/{wid}/brain/transcript", f"/api/workspaces/{wid}/brain/runs/{run_id}"]
        for entries, expected in (([token_entry("alice", "t1", "u1", kind="service"), *TABLE[1:]], 404),
                                  (list(TABLE[1:]), 401)):
            with_tokens(root, *entries)
            async with serving(settings, root) as restarted:
                async with workspace_client(restarted, root) as (client, products):
                    for url in urls:
                        response = await client.get(url, headers=ALICE)
                        assert response.status_code == expected, response.text
                        assert "private" not in response.text

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0519_brain_projection_recovers_admitted_running_terminal_and_fresh_followon(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("br")
    root = api_client(tmp)
    clock = Clock()
    model = CensusTransport("anthropic", [Text("original answer"), Text("fresh answer"), Text("fresh next answer")])

    async def scenario():
        settings = settings_for(api_db, tmp, root)
        async with serving(settings, root, model=model, clock=clock) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                url = f"/api/workspaces/{wid}/brain/transcript"
                assert (await client.get(url, headers=ALICE)).json() == {
                    "session_id": None, "latest_run_id": None, "messages": []}
                first = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "original question", "request_key": "projection-first"})).json()["run_id"]
                # A fresh app with no UI/controller state can recover an admitted run.
            async with workspace_client(api, root) as (client, products):
                for state in ("admitted", "running", "completed"):
                    projection = await client.get(url, headers=ALICE)
                    assert projection.status_code == 200, projection.text
                    assert projection.json()["latest_run_id"] == first
                    assert projection.json()["session_id"] == f"brain:{wid}"
                    result = await client.get(f"/api/workspaces/{wid}/brain/runs/{first}", headers=ALICE)
                    assert result.json()["status"] == state
                    if state == "admitted":
                        assert projection.json()["messages"] == []
                        [lease] = await api.kernel.runtime.claim("projection-worker", 1)
                    elif state == "running":
                        await api.kernel.runtime.execute(lease)
                source = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "unreadable old source", "request_key": "projection-source"})).json()["run_id"]
                await stop_with_unreadable_history(api, client, source, clock)
                fresh = await client.post(f"/api/runs/{source}/continue-fresh", headers=ALICE,
                    json={"input": "fresh question", "request_key": "projection-fresh"})
                assert fresh.status_code == 202, fresh.text
                fresh_id = fresh.json()["run_id"]
                projection = await client.get(url, headers=ALICE)
                assert projection.status_code == 200, projection.text
                fresh_session = projection.json()["session_id"]
                assert fresh_session.startswith("session_")
                assert projection.json()["latest_run_id"] == fresh_id and projection.json()["messages"] == []
                [lease] = await api.kernel.runtime.claim("projection-fresh-worker", 1)
                await api.kernel.runtime.execute(lease)
                follow = await client.post(f"/api/sessions/{fresh_session}/runs", headers=ALICE,
                    json={"input": "fresh next question", "request_key": "projection-follow"})
                assert follow.status_code == 202, follow.text
                follow_id = follow.json()["run_id"]
                result = await client.get(f"/api/workspaces/{wid}/brain/runs/{follow_id}", headers=ALICE)
                assert result.status_code == 200 and result.json()["status"] == "admitted", result.text
                [lease] = await api.kernel.runtime.claim("projection-follow-worker", 1)
                await api.kernel.runtime.execute(lease)
        async with serving(settings, root, model=model, clock=clock) as api:
            async with workspace_client(api, root) as (client, products):
                projection = await client.get(url, headers=ALICE)
                assert projection.status_code == 200, projection.text
                assert projection.json()["latest_run_id"] == follow_id
                assert projection.json()["session_id"] == fresh_session
                assert [part["text"] for message in projection.json()["messages"] for part in message["parts"]] == [
                    "fresh question", "fresh answer", "fresh next question", "fresh next answer"]
                assert "original" not in projection.text and "unreadable" not in projection.text
                assert len(model.requests) == 3

    on_the_host(root, scenario())
