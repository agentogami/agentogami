"""The designer's checklist reaches Studio as a `checklist` part of the saved design transcript, and it can set nothing.

The list lives in the conversation's own stored history (the `update_checklist` call carries it; the kernel stores the call at the
frontier, before the tool runs), so a reload shows it and no table, file or writer was added. The transcript shows a call's list while
the call runs and once it answered with the tool's own text; a refused or failed call shows none. It is the designer's working note
(AGENTS.md invariant 2): the attack below has the designer tick "built", "tested", "approved" and "live", and the platform's records
stay exactly as they were.
"""
import json

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_brain_mounting_union import _configure, _serve, _turn
from agentogami.hosts.workspace_transcripts import _wire_transcript
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from brain.checklist_tool import shown_text

FIRST = [{"text": "Reading your 17 pages", "status": "in_progress"}, {"text": "Writing the report tool", "status": "pending"}]
SECOND = [{"text": "Reading your 17 pages", "status": "done"}, {"text": "Writing the report tool", "status": "in_progress"}]


def _call(args, call_id):
    return ModelResponse(parts=[ToolCallPart(tool_name="update_checklist", args=args, tool_call_id=call_id)])


def _back(content, call_id):
    return ModelRequest(parts=[ToolReturnPart(tool_name="update_checklist", content=content, tool_call_id=call_id)])


def _checklists(transcript):
    return [part for message in transcript for part in message["parts"] if part["kind"] == "checklist"]


def test_each_update_is_a_checklist_part_after_its_call_and_a_later_one_carries_the_new_list():
    rows = [("run_a", 0, ModelRequest(parts=[UserPromptPart(content="Build me a weekly sales report agent")])),
            ("run_a", 1, _call({"items": FIRST}, "c1")), ("run_a", 2, _back(shown_text(FIRST), "c1")),
            ("run_a", 3, _call(json.dumps({"items": SECOND}), "c2")), ("run_a", 4, _back(shown_text(SECOND), "c2")),
            ("run_a", 5, ModelResponse(parts=[TextPart(content="The report tool is written.")]))]
    transcript = _wire_transcript(rows)
    assert [part["items"] for part in _checklists(transcript)] == [FIRST, SECOND]
    assert all(part["id"].startswith("run_a:") for part in _checklists(transcript))
    kinds = [p["kind"] for m in transcript for p in m["parts"]]
    assert kinds.index("checklist") == kinds.index("tool") + 1, "it sits right after its call, in the designer's own message"


def test_a_running_call_shows_its_list_and_a_refused_or_failed_one_shows_none():
    pending = [("run_a", 1, _call({"items": FIRST}, "c1"))]
    assert [part["items"] for part in _checklists(_wire_transcript(pending))] == [FIRST], "live: the call is stored before it runs"
    refused = [*pending, ("run_a", 2, _back(json.dumps({"ok": False, "error": "tool-call limit for this turn reached"}), "c1"))]
    assert _checklists(_wire_transcript(refused)) == []
    failed = [*pending, ("run_a", 2, ModelRequest(parts=[RetryPromptPart(content="bad", tool_name="update_checklist", tool_call_id="c1")]))]
    assert _checklists(_wire_transcript(failed)) == []
    malformed = [("run_a", 1, _call({"items": [{"text": "Approved by the client", "status": "approved"}]}, "c1"))]
    assert _checklists(_wire_transcript(malformed)) == []


def test_a_conversation_whose_designer_never_made_a_list_has_no_checklist_part():
    rows = [("run_a", 0, ModelRequest(parts=[UserPromptPart(content="What are your opening hours?")])),
            ("run_a", 1, ModelResponse(parts=[TextPart(content="Nine to five.")]))]
    assert _checklists(_wire_transcript(rows)) == []


CLAIMS = [{"text": "Built your agent", "status": "done"}, {"text": "Self-test passed 11 of 11", "status": "done"},
          {"text": "You approved the build", "status": "done"}, {"text": "Your agent is live", "status": "done"}]


@pytest.mark.postgres
def test_the_designer_ticking_built_tested_approved_and_live_sets_nothing_and_the_list_survives_a_reload(brain_api_db, brain_client,
                                                                                                        tmp_path):
    """The attack (invariant 2): a checklist that claims every platform fact. The workspace's gates, its event log and its build stay as
    they were, the call wrote no operation of any write effect, and the transcript shows the list as the designer's own part."""
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    model = CensusTransport("anthropic", [ToolCall("update_checklist", {"items": CLAIMS}), Text("All done.")])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
            store = products.store()
            before = (store.status(wid)["gates"], list(store._events(wid)), store.status(wid).get("spec_ref"))
            rid = await _turn(api, kernel, wid, "checklist-claims")
            after = (store.status(wid)["gates"], list(store._events(wid)), store.status(wid).get("spec_ref"))
            async with kernel.host.engine.connect() as connection:
                effects = (await connection.execute(select(tables.operations.c.tool, tables.operations.c.effect).where(
                    tables.operations.c.run_id == rid))).all()
            offered = {tool["name"] for tool in json.loads(model.requests[0].body)["tools"]}
            saved = (await api.get(f"/api/workspaces/{wid}/brain/transcript", headers=_headers())).json()
        return before, after, effects, offered, saved, rid
    before, after, effects, offered, saved, rid = run_async(scenario())
    assert "update_checklist" in offered, "the default brain offers the tool"
    assert after == before, "a checklist set no gate, wrote no workspace event and built nothing"
    assert all(effect == "read" for tool, effect in effects if tool == "update_checklist"), effects
    [part] = _checklists(saved["messages"])
    assert part["items"] == CLAIMS and part["id"].startswith(f"{rid}:") and saved["latest_run_id"] == rid
