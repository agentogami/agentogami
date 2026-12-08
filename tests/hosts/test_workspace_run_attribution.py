"""05.10/05.19 bounded trusted designer admission and canonical reads."""

from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, func, insert, select, update
from test_api import ALICE, BOB, CAROL, OPS, Clock, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.contracts import Principal
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


@asynccontextmanager
async def workspace_client(api, root):
    products = ProductServices(root / "workspaces")
    app = create_app(api.kernel, await authenticator_for(api.kernel), products=products)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://agentogami.test") as client:
        yield client, products


async def admission_counts(api):
    async with api.host.engine.connect() as connection:
        return [await connection.scalar(select(func.count()).select_from(table).where(
            table.c.client_id == api.host.settings.client_id,
        )) for table in (tables.runs, tables.run_requests, tables.budget_scopes, tables.outbox_events)]


@pytest.mark.postgres
def test_workspace_attribution_preserves_actual_ordinary_history_without_admission_metadata(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [Text("ordinary first answer"), Text("ordinary next answer")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                url = "/api/sessions/ordinary-conversation/runs"
                response = await client.post(url, headers=ALICE, json={"input": "ordinary first", "request_key": "ordinary-first"})
                assert response.status_code == 202, response.text
                first = response.json()["run_id"]
                [lease] = await api.kernel.runtime.claim("ordinary-first-worker", 1)
                await api.kernel.runtime.execute(lease)
                async with api.host.engine.begin() as connection:
                    await connection.execute(delete(tables.outbox_events).where(
                        tables.outbox_events.c.run_id == first, tables.outbox_events.c.type == "run.admitted"))
                response = await client.post(url, headers=ALICE, json={"input": "ordinary next", "request_key": "ordinary-next"})
                assert response.status_code == 202, response.text
                [lease] = await api.kernel.runtime.claim("ordinary-next-worker", 1)
                await api.kernel.runtime.execute(lease)
                async with api.host.engine.connect() as connection:
                    payload = (await connection.execute(select(tables.outbox_events.c.payload).where(
                        tables.outbox_events.c.run_id == response.json()["run_id"],
                        tables.outbox_events.c.type == "run.admitted"))).scalar_one()
                assert "workspace" not in payload and len(model.requests) == 2
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                assert (await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)).json() == {
                    "session_id": None, "latest_run_id": None, "messages": []}

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_workspace_attribution_foreign_start_is_unknown_without_admission(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                before = await admission_counts(api)
                body = {"input": "foreign first turn", "request_key": "foreign-workspace"}
                denied = await client.post(f"/api/sessions/brain:{wid}/runs", headers=BOB, json=body)
                missing = await client.post("/api/sessions/brain:ws_000000000000/runs", headers=BOB, json=body)
                assert denied.status_code == missing.status_code == 404
                assert denied.json() == missing.json()
                assert await admission_counts(api) == before

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_workspace_transcript_preserves_real_tool_activity_with_existing_disclosure_filter(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "private-tool-input"}), Text("counted")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                response = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "count the supplied text", "request_key": "tool-transcript"})
                assert response.status_code == 202, response.text
                [lease] = await api.kernel.runtime.claim("tool-transcript-worker", 1)
                await api.kernel.runtime.execute(lease)
                result = await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)
                assert result.status_code == 200, result.text
                parts = [p for m in result.json()["messages"] for p in m["parts"] if p["kind"] == "tool"]
                assert len(parts) == 1, result.text
                assert parts[0]["name"] == "text.word_count" and parts[0]["state"] == "completed"
                assert parts[0]["args"] == {} and parts[0]["output"] is None and parts[0]["error"] is None
                assert parts[0]["admin_withheld"]["never_reveal"] is True
                assert parts[0]["admin_withheld"]["sha256"].startswith("sha256:")
                assert "private-tool-input" not in result.text and len(model.requests) == 2

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("fault", ["before-event", "after-flush"])
def test_workspace_admission_crash_rolls_back_binding_request_run_budget_and_event(api_db, tmp_path_factory, monkeypatch, fault):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                before = await admission_counts(api)
                admission_runtime = api.kernel._spec_routes.default
                emit = admission_runtime._emit
                def fail(uow, draft):
                    assert draft.payload["workspace"]["workspace_id"] == wid
                    if fault == "before-event":
                        raise RuntimeError("test crash before event queue")
                    emit(uow, draft)
                    async def after_flush():
                        count = await uow.session.scalar(select(func.count()).select_from(tables.outbox_events).where(
                            tables.outbox_events.c.run_id == draft.run_id))
                        assert count == 1, "crash must occur after the real outbox flush"
                        raise RuntimeError("test crash after event flush")
                    uow.before_commit(after_flush)
                monkeypatch.setattr(admission_runtime, "_emit", fail)
                response = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "never partially admitted", "request_key": "atomic-crash"})
                assert response.status_code == 500, response.text
                assert await admission_counts(api) == before

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("state", ["old-unbound", "child", "corrupt-messages", "mismatched-session", "malformed-binding"])
def test_workspace_transcript_excludes_unbound_children_and_refuses_corrupt_canonical_data(api_db, tmp_path_factory, state):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [Text("persisted private answer")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                if state == "old-unbound":
                    principal = Principal(client_id=api.host.settings.client_id, tenant_id="t1", subject_id="u1", kind="user", scopes={"text.read"})
                    run_id = await api.kernel.runtime.start(principal, f"brain:{wid}", "old private input", "old-transcript")
                else:
                    run_id = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                        json={"input": "private input", "request_key": "bad-transcript"})).json()["run_id"]
                [lease] = await api.kernel.runtime.claim("bad-transcript-worker", 1)
                await api.kernel.runtime.execute(lease)
                async with api.host.engine.begin() as connection:
                    if state == "child":
                        # Actual persisted turn, adversarially marked as a child. Even a copied
                        # workspace field must not make child internals designer conversation.
                        await connection.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
                            parent_run_id="parent", root_run_id="parent"))
                    elif state in {"corrupt-messages", "mismatched-session"}:
                        row = (await connection.execute(select(tables.messages).where(tables.messages.c.run_id == run_id)
                            .order_by(tables.messages.c.idx.desc()).limit(1))).mappings().one()
                        changed = ({"payload": {"invalid": "private corrupt data"}} if state == "corrupt-messages"
                            else {"session_id": "another-conversation"})
                        await connection.execute(insert(tables.messages).values(**{**dict(row), "idx": row["idx"] + 1, **changed}))
                    elif state == "malformed-binding":
                        events = tables.outbox_events
                        payload = dict((await connection.execute(select(events.c.payload).where(
                            events.c.run_id == run_id, events.c.type == "run.admitted"))).scalar_one())
                        payload["workspace"]["subject_id"] = False
                        await connection.execute(update(events).where(events.c.run_id == run_id,
                            events.c.type == "run.admitted").values(payload=payload))
                result = await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)
                if state in {"child", "old-unbound"}:
                    assert result.status_code == 200 and result.json() == {
                        "session_id": None, "latest_run_id": None, "messages": []}
                else:
                    assert result.status_code == (409 if state == "corrupt-messages" else 500), result.text
                assert "private" not in result.text

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_workspace_execution_rechecks_contributing_attribution_before_model_call(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [Text("first answer"), Text("must never consume unbound history")])

    async def scenario():
        from agentogami.contracts import GuardViolation
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                url = f"/api/sessions/brain:{wid}/runs"
                first = (await client.post(url, headers=ALICE, json={"input": "first", "request_key": "history-first"})).json()["run_id"]
                [lease] = await api.kernel.runtime.claim("first-worker", 1)
                await api.kernel.runtime.execute(lease)
                response = await client.post(url, headers=ALICE, json={"input": "second", "request_key": "history-second"})
                assert response.status_code == 202, response.text
                async with api.host.engine.begin() as connection:
                    events = tables.outbox_events
                    payload = dict((await connection.execute(select(events.c.payload).where(
                        events.c.run_id == first, events.c.type == "run.admitted"))).scalar_one())
                    payload.pop("workspace")
                    await connection.execute(update(events).where(events.c.run_id == first,
                        events.c.type == "run.admitted").values(payload=payload))
                [lease] = await api.kernel.runtime.claim("second-worker", 1)
                try:
                    await api.kernel.runtime.execute(lease)
                except GuardViolation:
                    pass
                assert len(model.requests) == 1, "execution consumed history whose attribution changed"

    on_the_host(root, scenario())


async def stop_with_unreadable_history(api, client, run_id, clock):
    [lease] = await api.kernel.runtime.claim("lost-workspace-worker", 1)
    assert lease.run_id == run_id
    async with api.host.engine.begin() as connection:
        run = (await connection.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
        await connection.execute(insert(tables.messages).values(client_id=run["client_id"], tenant_id=run["tenant_id"],
            run_id=run_id, session_id=run["session_id"], idx=0, segment_id=lease.segment_id, sdk_version="future",
            payload={"kind": "request", "parts": [{"part_kind": "future-private-source-history"}]}))
    assert (await client.post(f"/api/runs/{run_id}/cancel", headers=ALICE)).status_code == 202
    clock.now += timedelta(seconds=61)
    assert (await api.kernel.runtime.recover(run_id)).value == "cancelled"


async def interleaved_workspace_fresh_turns(api, client, clock, workspace_id, depth):
    """Actual admissions from the retained transitive-review reproduction."""
    async def start(session_id, text, key):
        response = await client.post(f"/api/sessions/{session_id}/runs", headers=ALICE,
            json={"input": text, "request_key": key})
        assert response.status_code == 202, response.text
        return response.json()["run_id"]

    source = await start(f"brain:{workspace_id}", "private A original", "transitive-original")
    turns = []
    for step in range(depth):
        await stop_with_unreadable_history(api, client, source, clock)
        response = await client.post(f"/api/runs/{source}/continue-fresh", headers=ALICE,
            json={"input": "private A fresh conversation", "request_key": f"transitive-fresh-{step}"})
        assert response.status_code == 202, response.text
        anchor = response.json()["run_id"]
        async with api.host.engine.connect() as connection:
            session_id = (await connection.execute(select(tables.runs.c.session_id).where(
                tables.runs.c.run_id == anchor))).scalar_one()
        await stop_with_unreadable_history(api, client, anchor, clock)
        source = await start(session_id, f"private A followon {step}", f"transitive-followon-{step}")
        turns.append((anchor, source, session_id))
    return turns


@pytest.mark.postgres
@pytest.mark.parametrize("depth", [2, 4])
@pytest.mark.parametrize("boundary", ["execution", "native", "transcript", "fresh-source"])
def test_workspace_transitive_session_roots_refuse_retargeting_at_every_boundary(
    api_db, tmp_path_factory, depth, boundary
):
    """Older anchors reached through sibling roots retain their original binding."""
    tmp = tmp_path_factory.mktemp("workspace-transitive")
    root = api_client(tmp)
    clock = Clock()
    model = CensusTransport("anthropic", [Text("private A answer")])

    async def scenario():
        from agentogami.contracts import GuardViolation
        from brain.ext.workspace import WorkspaceError
        from agentogami.hosts.brain import _fresh_workspace
        async with serving(settings_for(api_db, tmp, root), root, model=model, clock=clock) as api:
            async with workspace_client(api, root) as (client, products):
                a = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                b = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                turns = await interleaved_workspace_fresh_turns(api, client, clock, a, depth)
                current = turns[-1][1]
                # Leave the original brain and first fresh anchor bound to A.
                # Change only workspace_id, preserving all request fingerprints.
                changed = [turns[0][1], *(run_id for anchor, followon, _ in turns[1:]
                    for run_id in (anchor, followon))]
                async with api.host.engine.begin() as connection:
                    events = tables.outbox_events
                    for run_id in changed:
                        payload = dict((await connection.execute(select(events.c.payload).where(
                            events.c.run_id == run_id, events.c.type == "run.admitted"))).scalar_one())
                        assert payload["workspace"]["workspace_id"] == a
                        payload["workspace"] = {**payload["workspace"], "workspace_id": b}
                        await connection.execute(update(events).where(events.c.run_id == run_id,
                            events.c.type == "run.admitted").values(payload=payload))
                if boundary in {"execution", "native"}:
                    [lease] = await api.kernel.runtime.claim("transitive-worker", 1)
                    assert lease.run_id == current
                    if boundary == "execution":
                        try:
                            await api.kernel.runtime.execute(lease)
                        except GuardViolation:
                            pass
                    else:
                        async with api.host.units(lease.scope) as uow:
                            run = await uow.runs.get(current)
                        identity = api.kernel.runtime._recovery_deps(run, lease.segment_id).identity
                        with pytest.raises(WorkspaceError, match="attribution"):
                            await _fresh_workspace(api.host.units, identity)
                elif boundary == "fresh-source":
                    await stop_with_unreadable_history(api, client, current, clock)
                    before = await admission_counts(api)
                    response = await client.post(f"/api/runs/{current}/continue-fresh", headers=ALICE,
                        json={"input": "must not inherit workspace B", "request_key": "transitive-retarget"})
                    assert response.status_code == 500, response.text
                    assert await admission_counts(api) == before
                transcript = await client.get(f"/api/workspaces/{b}/brain/transcript", headers=ALICE)
                assert transcript.status_code == 500, transcript.text
                assert "private A followon" not in transcript.text
                assert len(model.requests) == 0, "older session anchor did not stop retargeted execution"

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_workspace_transitive_session_roots_preserve_interleaved_fresh_and_ordinary_turns(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("workspace-transitive-valid")
    root = api_client(tmp)
    clock = Clock()
    model = CensusTransport("anthropic", [Text("valid final answer")])

    async def scenario():
        from agentogami.hosts.brain import _fresh_workspace
        async with serving(settings_for(api_db, tmp, root), root, model=model, clock=clock) as api:
            async with workspace_client(api, root) as (client, products):
                a = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                turns = await interleaved_workspace_fresh_turns(api, client, clock, a, 4)
                current = turns[-1][1]
                [lease] = await api.kernel.runtime.claim("transitive-valid-worker", 1)
                assert lease.run_id == current
                async with api.host.units(lease.scope) as uow:
                    run = await uow.runs.get(current)
                identity = api.kernel.runtime._recovery_deps(run, lease.segment_id).identity
                assert await _fresh_workspace(api.host.units, identity) == a
                await api.kernel.runtime.execute(lease)
                result = await client.get(f"/api/runs/{current}", headers=ALICE)
                assert result.json()["status"] == "completed", result.text
                assert len(model.requests) == 1
                # Cancelled unreadable anchors still bind ownership, while only
                # completed messages are eligible for ordinary SDK history.
                request_text = str(model.requests[0])
                assert "private A followon 3" in request_text
                assert "private A original" not in request_text and "future-private-source-history" not in request_text

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("anchor_status", ["cancelled", "failed"])
@pytest.mark.parametrize("boundary", ["execution", "native", "transcript", "fresh-source"])
def test_workspace_followon_rechecks_noncompleted_roots_at_every_boundary(
    api_db, tmp_path_factory, anchor_status, boundary
):
    """Non-completed fresh roots still fix attribution, independently of SDK history."""
    tmp = tmp_path_factory.mktemp("workspace-review")
    root = api_client(tmp)
    clock = Clock()
    model = CensusTransport("anthropic", [Text("private workspace A answer")])

    async def scenario():
        from agentogami.contracts import GuardViolation
        async with serving(settings_for(api_db, tmp, root), root, model=model, clock=clock) as api:
            async with workspace_client(api, root) as (client, products):
                a = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                b = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                source = (await client.post(f"/api/sessions/brain:{a}/runs", headers=ALICE,
                    json={"input": "workspace A", "request_key": "review-original"})).json()["run_id"]
                await stop_with_unreadable_history(api, client, source, clock)
                response = await client.post(f"/api/runs/{source}/continue-fresh", headers=ALICE,
                    json={"input": "fresh workspace A", "request_key": "review-fresh"})
                assert response.status_code == 202, response.text
                fresh = response.json()["run_id"]
                async with api.host.engine.connect() as connection:
                    sid = (await connection.execute(select(tables.runs.c.session_id).where(
                        tables.runs.c.run_id == fresh))).scalar_one()
                await stop_with_unreadable_history(api, client, fresh, clock)
                if anchor_status == "failed":
                    async with api.host.engine.begin() as connection:
                        await connection.execute(update(tables.runs).where(tables.runs.c.run_id == fresh).values(status="failed"))
                response = await client.post(f"/api/sessions/{sid}/runs", headers=ALICE,
                    json={"input": "private workspace A follow-on", "request_key": "review-followon"})
                assert response.status_code == 202, response.text
                followon = response.json()["run_id"]
                async with api.host.engine.begin() as connection:
                    events = tables.outbox_events
                    payload = dict((await connection.execute(select(events.c.payload).where(
                        events.c.run_id == followon, events.c.type == "run.admitted"))).scalar_one())
                    assert payload["workspace"]["workspace_id"] == a
                    payload["workspace"] = {**payload["workspace"], "workspace_id": b}
                    await connection.execute(update(events).where(events.c.run_id == followon,
                        events.c.type == "run.admitted").values(payload=payload))
                if boundary == "execution":
                    [lease] = await api.kernel.runtime.claim("review-worker", 1)
                    try:
                        await api.kernel.runtime.execute(lease)
                    except GuardViolation:
                        pass
                    assert len(model.requests) == 0, "changed attribution escaped validation against its fresh-session anchor"
                elif boundary == "native":
                    from brain.ext.workspace import WorkspaceError
                    from agentogami.hosts.brain import _fresh_workspace
                    [lease] = await api.kernel.runtime.claim("review-native-worker", 1)
                    async with api.host.units(lease.scope) as uow:
                        run = await uow.runs.get(followon)
                    identity = api.kernel.runtime._recovery_deps(run, lease.segment_id).identity
                    with pytest.raises(WorkspaceError, match="attribution"):
                        await _fresh_workspace(api.host.units, identity)
                elif boundary == "fresh-source":
                    await stop_with_unreadable_history(api, client, followon, clock)
                    before = await admission_counts(api)
                    response = await client.post(f"/api/runs/{followon}/continue-fresh", headers=ALICE,
                        json={"input": "must not inherit workspace B", "request_key": "review-forged-source"})
                    assert response.status_code == 500, response.text
                    assert await admission_counts(api) == before
                transcript = await client.get(f"/api/workspaces/{b}/brain/transcript", headers=ALICE)
                assert transcript.status_code == 500, transcript.text
                assert "private workspace A follow-on" not in transcript.text
                assert len(model.requests) == 0

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_workspace_fresh_attribution_inherits_verified_chain_without_source_transcript(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)
    clock = Clock()
    model = CensusTransport("anthropic", [Text("separate fresh answer"), Text("next fresh turn")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model, clock=clock) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                source = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "unreadable source", "request_key": "fresh-source"})).json()["run_id"]
                for depth in range(2):
                    await stop_with_unreadable_history(api, client, source, clock)
                    body = {"input": "separate fresh question", "request_key": f"fresh-target-{depth}"}
                    url = f"/api/runs/{source}/continue-fresh"
                    response = await client.post(url, headers=ALICE, json=body)
                    assert response.status_code == 202, response.text
                    fresh = response.json()["run_id"]
                    async with api.host.engine.connect() as connection:
                        payload = (await connection.execute(select(tables.outbox_events.c.payload).where(
                            tables.outbox_events.c.run_id == fresh, tables.outbox_events.c.type == "run.admitted"))).scalar_one()
                    assert payload.get("workspace", {}).get("workspace_id") == wid
                    assert payload["fresh_from"] == source and payload["session_id"] != f"brain:{wid}"
                    assert (await client.post(url, headers=ALICE, json=body)).json() == {"run_id": fresh}
                    source = fresh
                [lease] = await api.kernel.runtime.claim("fresh-worker", 1)
                await api.kernel.runtime.execute(lease)
                result = await client.get(f"/api/runs/{fresh}", headers=ALICE)
                assert result.json()["status"] == "completed", result.text
                transcript = await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)
                assert transcript.status_code == 200, transcript.text
                assert [(m["role"], [p["text"] for p in m["parts"]]) for m in transcript.json()["messages"]] == [
                    ("user", ["separate fresh question"]), ("assistant", ["separate fresh answer"])]
                assert transcript.json()["session_id"] == payload["session_id"]
                assert len(model.requests) == 1
                response = await client.post(f"/api/sessions/{payload['session_id']}/runs", headers=ALICE,
                    json={"input": "continue this fresh conversation", "request_key": "fresh-follow-on"})
                assert response.status_code == 202, response.text
                [lease] = await api.kernel.runtime.claim("fresh-follow-on-worker", 1)
                await api.kernel.runtime.execute(lease)
                transcript = await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)
                assert transcript.status_code == 200, transcript.text
                assert [m["parts"][0]["text"] for m in transcript.json()["messages"]] == [
                    "separate fresh question", "separate fresh answer", "continue this fresh conversation", "next fresh turn"]
                assert "unreadable source" not in transcript.text and len(model.requests) == 2
                store = products.store()
                with store.writer(wid):
                    status = store.status(wid)
                    status["principal"]["subject_id"] = "u2"
                    store._write_status(wid, status)
                before = await admission_counts(api)
                refused = await client.post(f"/api/sessions/{payload['session_id']}/runs", headers=ALICE,
                    json={"input": "ownership changed", "request_key": "fresh-owner-recheck"})
                assert refused.status_code == 404 and await admission_counts(api) == before

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_workspace_transcript_reloads_actual_canonical_turn_and_ignores_jsonl(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [Text("canonical designer answer")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                admitted = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "canonical designer question", "request_key": "transcript-real"})
                assert admitted.status_code == 202, admitted.text
                run_id = admitted.json()["run_id"]
                [lease] = await api.kernel.runtime.claim("transcript-worker", 1)
                await api.kernel.runtime.execute(lease)
                assert (await api.kernel.runtime.result(run_id, Principal(client_id=api.host.settings.client_id,
                    tenant_id="t1", subject_id="u1", kind="user", scopes=set()))).status.value == "completed"
                planted = Path(products.store().brain_transcript_path(wid))
                planted.parent.mkdir(exist_ok=True)
                planted.write_text('NOT CANONICAL: planted legacy transcript', encoding="utf-8")
            # Reopen product services and create_app: neither in-memory records nor JSONL can answer.
            async with workspace_client(api, root) as (reloaded, products):
                before = await admission_counts(api)
                response = await reloaded.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)
                assert response.status_code == 200, response.text
                assert [(m["role"], [p["text"] for p in m["parts"]]) for m in response.json()["messages"]] == [
                    ("user", ["canonical designer question"]), ("assistant", ["canonical designer answer"])]
                assert "NOT CANONICAL" not in response.text
                assert response.json()["session_id"] == f"brain:{wid}"
                for who in (BOB, CAROL):
                    assert (await reloaded.get(f"/api/workspaces/{wid}/brain/transcript", headers=who)).status_code == 404
                admin_url = f"/api/admin/workspaces/{wid}/transcripts/brain"
                assert (await reloaded.get(admin_url, headers=ALICE)).status_code == 404
                assert (await reloaded.get(admin_url, headers=CAROL)).status_code == 404
                admin = await reloaded.get(admin_url, headers=OPS)
                assert admin.status_code == 200, admin.text
                assert admin.json()["messages"] == response.json()["messages"]
                assert admin.json()["subject_id"] == "u1"
                assert await admission_counts(api) == before and len(model.requests) == 1
                assert planted.read_text(encoding="utf-8") == 'NOT CANONICAL: planted legacy transcript'

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("attack", ["unbound", "different", "malformed", "missing-event", "missing-request"])
def test_workspace_attribution_replay_refuses_changed_or_missing_provenance(api_db, tmp_path_factory, attack):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                url = f"/api/sessions/brain:{wid}/runs"
                body = {"input": "owned source", "request_key": "replay-binding"}
                admitted = await client.post(url, headers=ALICE, json=body)
                assert admitted.status_code == 202, admitted.text
                run_id = admitted.json()["run_id"]
                events = tables.outbox_events
                async with api.host.engine.begin() as connection:
                    payload = dict((await connection.execute(select(events.c.payload).where(
                        events.c.run_id == run_id, events.c.type == "run.admitted"))).scalar_one())
                    if attack == "unbound":
                        payload.pop("workspace", None)
                    elif attack == "different":
                        payload["workspace"] = {**payload["workspace"], "workspace_id": "ws_000000000000"}
                    elif attack == "malformed":
                        payload["workspace"] = True
                    if attack == "missing-event":
                        await connection.execute(delete(events).where(events.c.run_id == run_id))
                    else:
                        await connection.execute(update(events).where(events.c.run_id == run_id,
                            events.c.type == "run.admitted").values(payload=payload))
                    if attack == "missing-request":
                        # Preserve the dedupe row but break its binding to the actual original input.
                        await connection.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(input="changed"))
                before = await admission_counts(api)
                replay = await client.post(url, headers=ALICE, json=body)
                if attack == "unbound":
                    assert replay.status_code in (404, 409, 500), replay.text
                else:
                    assert replay.status_code == 403, replay.text
                    assert replay.json() == {"detail": "run start refused"}
                assert await admission_counts(api) == before

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("binding", ["unbound", "different"])
def test_workspace_attribution_continuation_refuses_untrusted_contributing_history(api_db, tmp_path_factory, binding):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [Text("older untrusted contribution")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                principal = Principal(client_id=api.host.settings.client_id, tenant_id="t1", subject_id="u1", kind="user", scopes={"text.read"})
                old = await api.kernel.runtime.start(principal, f"brain:{wid}", "old unbound question", "old-unbound")
                [lease] = await api.kernel.runtime.claim("old-worker", 1)
                await api.kernel.runtime.execute(lease)
                if binding == "different":
                    async with api.host.engine.begin() as connection:
                        events = tables.outbox_events
                        payload = dict((await connection.execute(select(events.c.payload).where(
                            events.c.run_id == old, events.c.type == "run.admitted"))).scalar_one())
                        payload["workspace"] = {"workspace_id": "ws_000000000000", "client_id": principal.client_id,
                            "tenant_id": "t1", "subject_id": "u1", "kind": "user"}
                        await connection.execute(update(events).where(events.c.run_id == old,
                            events.c.type == "run.admitted").values(payload=payload))
                before = await admission_counts(api)
                response = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "new trusted question", "request_key": "new-bound"})
                assert response.status_code == 403, response.text
                assert response.json() == {"detail": "run start refused"}
                assert await admission_counts(api) == before
                assert len(model.requests) == 1

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_workspace_attribution_is_atomic_immutable_admission_provenance(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wa")
    root = api_client(tmp)

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                body = {"input": "original human input", "request_key": "bound-admission"}
                url = f"/api/sessions/brain:{wid}/runs"
                admitted = await client.post(url, headers=ALICE, json=body)
                assert admitted.status_code == 202, admitted.text
                run_id = admitted.json()["run_id"]
                async with api.host.engine.connect() as connection:
                    payload = (await connection.execute(select(tables.outbox_events.c.payload).where(
                        tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "run.admitted",
                    ))).scalar_one()
                    run = (await connection.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
                assert payload.get("workspace") == {"workspace_id": wid, "client_id": run["client_id"],
                    "tenant_id": "t1", "subject_id": "u1", "kind": "user"}
                assert payload["origin"] == "authenticated_human" and run["input"] == body["input"]
                before = await admission_counts(api)
                assert (await client.post(url, headers=ALICE, json=body)).json() == {"run_id": run_id}
                assert await admission_counts(api) == before
                forged = await client.post(url, headers=ALICE, json={**body, "workspace": payload["workspace"]})
                assert forged.status_code == 422
                assert await admission_counts(api) == before

    on_the_host(root, scenario())
