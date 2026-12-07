"""03.17 / explicit fresh continuation through the authenticated host."""
import pytest
from sqlalchemy import insert, select
from test_api import ALICE, BOB, CAROL, OPS, Clock, api_client, api_db, on_the_host, serving, start
from wiring_harness import settings_for

from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres


def test_fresh_continuation_api_is_explicit_scoped_idempotent_and_durable(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    clock = Clock()
    census = CensusTransport("anthropic", [Text("fresh answer")])
    unreadable = {"kind": "request", "parts": [{"part_kind": "future-sdk-part", "content": "old data"}]}

    async def go():
        async with serving(settings, root, model=census, clock=clock) as api:
            source = (await start(api, ALICE, "source-session")).json()["run_id"]
            [lease] = await api.kernel.runtime.claim("old-worker", 1)
            async with api.host.engine.begin() as conn:
                await conn.execute(insert(tables.messages).values(client_id=lease.client_id,
                    tenant_id=lease.tenant_id, run_id=source, idx=0, session_id="source-session",
                    segment_id=lease.segment_id, payload=unreadable, sdk_version="future"))
            from datetime import timedelta
            clock.now += timedelta(seconds=31)
            await api.kernel.runtime.recover(source)
            ordinary = await api.client.post(f"/api/runs/{source}/resume", headers=ALICE)
            assert ordinary.status_code == 409
            path = f"/api/runs/{source}/continue-fresh"
            body = {"input": "Continue from known outcomes", "request_key": "fresh-key"}
            response = await api.client.post(path, headers=ALICE, json=body)
            assert response.status_code == 202, response.text
            fresh = response.json()["run_id"]
            assert fresh != source
            assert (await api.client.post(path, headers=ALICE, json=body)).json() == {"run_id": fresh}
            assert (await api.client.post(path, headers=ALICE, json={**body, "input": "changed"})).status_code == 409
            assert (await start(api, ALICE, "normal-cannot-alias", request_key="fresh-key")).status_code == 409
            assert (await api.client.post(f"/api/runs/{fresh}/continue-fresh", headers=ALICE, json=body)).status_code == 409
            for foreign in (BOB, CAROL, OPS):
                assert (await api.client.post(path, headers=foreign, json=body)).status_code == 404
            assert (await api.client.post(path, headers=ALICE, json={**body, "history": []})).status_code == 422
            assert (await api.client.post(path, json=body)).status_code == 401
            [new_lease] = await api.kernel.runtime.claim("new-worker", 1)
            assert new_lease.run_id == fresh
            await api.kernel.runtime.execute(new_lease)
            async with api.host.engine.connect() as conn:
                rows = (await conn.execute(select(tables.messages).where(
                    tables.messages.c.run_id.in_((source, fresh))).order_by(tables.messages.c.idx))).mappings().all()
                admitted = (await conn.execute(select(tables.outbox_events.c.payload).where(
                    tables.outbox_events.c.run_id == fresh, tables.outbox_events.c.type == "run.admitted"))).scalar_one()
            assert admitted["fresh_from"] == source
            assert [r["payload"] for r in rows if r["run_id"] == source] == [unreadable]
            parts = [p for r in rows if r["run_id"] == fresh for p in r["payload"]["parts"]]
            notes = [p["content"] for p in parts if p["part_kind"] == "system-prompt"]
            assert any("Fresh continuation" in note for note in notes)
            assert not any(p["part_kind"] == "tool-return" for p in parts)
            assert any(p.get("content") == body["input"] for p in parts)
            assert len(census.requests) == 1
            assert "old data" not in census.requests[0].body.decode()
            assert "Fresh continuation" in census.requests[0].body.decode()
    on_the_host(root, go())
