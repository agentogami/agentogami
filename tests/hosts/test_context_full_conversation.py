"""W6 review (H3-01 stopgap): a workspace conversation stuck at `limit_reached(context)` continues by itself.

The Studio has no continue-fresh button, and (1) keeps the last three turns whole, so even with compaction a
conversation can end `limit_reached(context)`, after which every message in it would stop the same way (review P2's
H3-01 probe). The next message the person sends there starts a fresh conversation in the same workspace (the host's
continue-fresh, 03.17), which the Studio follows as the workspace's newest (`workspace_reads.py:
read_workspace_transcript`). The person is asked nothing; only a message with attachments, which belong to the old
conversation, is refused, in plain words.
"""

import pytest
from sqlalchemy import select
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving  # noqa: F401 - fixtures
from test_workspace_run_attribution import workspace_client
from wiring_harness import settings_for

from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres


def test_a_message_to_a_conversation_stuck_at_the_context_limit_continues_fresh(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("context-full")
    root = api_client(tmp)
    deploy = root / "deploy" / "dev.yaml"
    deploy.write_text(deploy.read_text(encoding="utf-8").replace("window: 1000000", "window: 64000"), encoding="utf-8")
    model = CensusTransport("anthropic", [Text("a" * 100_000)] * 3 + [Text("Picked up where we left off.")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model) as api:
            async with workspace_client(api, root) as (client, _products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                session = f"brain:{wid}"

                async def send(text, key, **extra):
                    response = await client.post(f"/api/sessions/{session}/runs", headers=ALICE,
                                                 json={"input": text, "request_key": key, **extra})
                    if response.status_code != 202:
                        return response
                    run_id = response.json()["run_id"]
                    [lease] = await api.kernel.runtime.claim("context-full-worker", 1)
                    assert lease.run_id == run_id
                    await api.kernel.runtime.execute(lease)
                    async with api.host.engine.connect() as connection:
                        return (await connection.execute(select(tables.runs).where(
                            tables.runs.c.run_id == run_id))).mappings().one()

                for number in range(4):
                    stuck = await send(f"question {number}", f"question-{number}")
                    if stuck["status"] != "completed":
                        break
                assert (stuck["status"], stuck["limit_reason"]) == ("limit_reached", "context"), "fixture"
                requests = len(model.requests)

                # I10: a retry carrying the stuck run's own request key gets that run back, as before (never a 409,
                # never a fresh conversation).
                retry = await client.post(f"/api/sessions/{session}/runs", headers=ALICE,
                                          json={"input": f"question {number}", "request_key": f"question-{number}"})
                assert (retry.status_code, retry.json()) == (202, {"run_id": stuck["run_id"]}), retry.text

                refused = await send("with a file", "with-a-file", attachment_refs=["f" * 32])
                assert refused.status_code == 409
                assert "new conversation" in refused.json()["detail"] and "attach" in refused.json()["detail"]
                assert len(model.requests) == requests

                fresh = await send("ok, go on", "go-on")
                assert fresh["status"] == "completed" and fresh["session_id"] != session
                assert fresh["result"] == "Picked up where we left off."
                # I10 for the fresh path too: a retry of the message that went fresh gets the fresh run back.
                again = await client.post(f"/api/sessions/{session}/runs", headers=ALICE,
                                          json={"input": "ok, go on", "request_key": "go-on"})
                assert (again.status_code, again.json()) == (202, {"run_id": fresh["run_id"]}), again.text
                async with api.host.engine.connect() as connection:
                    admitted = (await connection.execute(select(tables.outbox_events.c.payload).where(
                        tables.outbox_events.c.run_id == fresh["run_id"],
                        tables.outbox_events.c.type == "run.admitted"))).scalar_one()
                assert admitted["fresh_from"] == stuck["run_id"]
                transcript = (await client.get(f"/api/workspaces/{wid}/brain/transcript", headers=ALICE)).json()
                assert transcript["session_id"] == fresh["session_id"], "the Studio would not follow the fresh one"

    on_the_host(root, scenario())
