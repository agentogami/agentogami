"""RF-22 (review finding B8): PROJECT.md through the packaged brain, the real kernel and Studio's route, with a scripted model.

* the build the client approved on its card appears in the platform's part with the card approval's real id and date, and is
  absent before it; a Go live click recorded by the ledger's one producer appears with its event id;
* the brain's update_project note is in the designer's part, never the platform's;
* the model view is in the layer-7 tail of every designer request, after the history, and the system prompt (the cache prefix)
  stays byte-identical from request to request;
* the view depends on the workspace only, not on the conversation's messages (a new conversation on the same agent sees it).

No live model: the designer is scripted (CensusTransport).
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_native import build_call, built, configured
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
FACTS = "## Project record: platform facts (PROJECT.md)"
NOTES = "## Project record: your notes (PROJECT.md)"
NOW = "now: run the self-test and ask about the reply language."   # one current step: valid at p12 (the plan rule) and at p11


def _tail_blocks(request):
    """The request's current (facts block, notes block): /keep each statement where it was made and state a section
    again only when it changes, so the newest statement of each is the one the brain reads now (`stated_view.newest`)."""
    from stated_view import newest
    current = newest(request.body)
    return [(current["project-facts"], current["project-notes"])] if "project-facts" in current else []


def _tools(request):
    return {tool["name"] for tool in json.loads(request.body).get("tools", [])}


def test_project_md_carries_the_approved_build_and_go_live_and_the_brain_sees_it_every_request(brain_api_db, brain_client,
                                                                                             tmp_path):
    from agentogami.contracts import SpecRef
    from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    actor = _who(settings.client_id)
    wid = products.create(actor)
    build = build_call(products, wid)
    model = CensusTransport("anthropic", [build, Text("Built"),
                                          ToolCall("update_project", {"section": "now", "text": NOW}), Text("Noted"),
                                          ToolCall("get_page_selection", {}), Text("Nothing changed"),
                                          Text("Hello again")])
    seen = {}
    from agentogami.hosts import project_record as host
    derived, assemble = [], host.assemble

    def counted(*args):
        derived.append(len(model.requests))
        return assemble(*args)
    import pytest as _pytest
    patch = _pytest.MonkeyPatch()
    patch.setattr(host, "assemble", counted)

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            before = (await api.get(f"/api/workspaces/{wid}/project", headers=_headers())).json()
            assert "platform" in before, before
            assert before["platform"]["build"] is None and before["platform"]["timeline"] == []
            assert (await api.put(f"/api/workspaces/{wid}/sessions/brain:{wid}/mode", headers=_headers(),
                                  json={"selected_mode": "work"})).status_code == 200
            seen["card"] = await built(api, kernel, wid, "project-build")
            seen["after_build"] = (await api.get(f"/api/workspaces/{wid}/project", headers=_headers())).json()
            await _turn(api, kernel, wid, "project-note")
            before = (len(derived), len(model.requests))
            await _turn(api, kernel, wid, "project-quiet")       # two model requests, nothing the record reads changes
            seen["quiet"] = (len(derived) - before[0], len(model.requests) - before[1])
            store = products.owned(actor, wid)
            ref = SpecRef.model_validate(store.status(wid)["spec_ref"])
            seen["deliver"] = record_spec_decision(store, wid, actor, ref, decision="confirm", request_id="go-live-1",
                                                   subject=DELIVER_SUBJECT)["event_id"]
            await _turn(api, kernel, wid, "project-later")
            seen["final"] = (await api.get(f"/api/workspaces/{wid}/project", headers=_headers())).json()
    try:
        run_async(scenario())
    finally:
        patch.undo()
    # review RF-22 finding 3: derived once per run while nothing it reads changes (not once per model request)
    # (at p12 the pointer line to the project tree derives the record once per run too, beside the project block: WS-A; it is
    # still once per run, not once per model request, which the two requests of this run would show as four)
    # (removed the Next block's repeat facts, the third reader: two readers, each once per run)
    from brain import tool_text
    assert seen["quiet"] == (2 if tool_text.PROMPT in tool_text.P12_SURFACE else 1, 2), seen["quiet"]

    approval = seen["card"]["approval_id"]
    [fact] = [f for f in seen["after_build"]["platform"]["timeline"] if f["kind"] == "build"]
    assert fact["ref"] == approval and fact["data"] == {"version": 1} and fact["at"].endswith("Z")
    assert fact["text"] == "Build v1 approved by the client and built."
    assert seen["after_build"]["platform"]["build"] == 1 and seen["after_build"]["platform"]["build_approved_at"] == fact["at"]
    final = seen["final"]
    live = [f for f in final["platform"]["timeline"] if f["kind"] == "live"]
    assert [f["ref"] for f in live] == [seen["deliver"]] and live[0]["text"] == "Go live chosen by the client for build v1."
    assert final["designer"]["now"] == NOW and final["designer"]["why"] == []
    markdown = final["markdown"]
    platform, designer = markdown.split("<!-- platform:end -->")
    assert f"Build v1 approved by the client and built. ({approval})" in platform and NOW not in platform and NOW in designer
    assert final["path"] == "PROJECT.md"

    requests = model.requests
    systems = {json.dumps(json.loads(request.body)["system"]) for request in requests}
    assert len(systems) == 1, "the cached system prompt never changes from request to request"
    assert FACTS not in next(iter(systems)) and NOTES not in next(iter(systems))
    # review RF-22 finding 4: three tools out, one in, at p11
    assert all("update_project" in _tools(r) and not {"design_decision", "write_adr", "update_briefing"} & _tools(r)
               for r in requests)
    blocks = [_tail_blocks(request) for request in requests]
    assert all(len(found) == 1 for found in blocks), "every designer request carries the project record"
    facts, notes = blocks[0][0]
    assert "Current build: none yet" in facts and "Build v1 approved" not in facts
    facts, notes = blocks[-1][0]
    assert f"Build v1 approved by the client and built. ({approval})" in facts and seen["deliver"] in facts
    assert "| " + NOW in notes and NOW not in facts, "the brain's own note is in its own block, quoted"
    body = json.loads(requests[-1].body)
    assert any(FACTS in part.get("text", "") for message in body["messages"] if message["role"] == "user"
               for part in message["content"] if isinstance(part, dict)), "the view is user text after the messages it came with"


def test_the_designer_block_depends_on_the_workspace_not_the_conversation(monkeypatch):
    """A new conversation on the same agent has other messages (or none): the block is computed from the workspace that the
    run's trusted provenance names, and takes no messages at all, so it is the same in any conversation of the workspace."""
    import inspect
    from agentogami.hosts.brain import _designer_services
    from agentogami.hosts.project_record import project_block
    services = _designer_services()
    assert list(inspect.signature(services._project_block).parameters) == ["self", "units", "authority", "identity"]
    assert list(inspect.signature(project_block).parameters) == ["kernel", "products", "authority", "principal", "wid", "run_id"]


def test_a_p11_conversation_whose_history_holds_the_retired_note_tools_still_runs(brain_api_db, brain_client, tmp_path,
                                                                                   monkeypatch):
    """Review RF-22 finding 4: at p11 design_decision, write_adr and update_briefing are no longer offered. A conversation whose
    stored history holds completed calls to them, made by an earlier release that offered them, still runs: the kernel replays
    history as messages and checks only new calls against the offered tools. Phase 1 serves the brain WITH the three tools (as
    the release before RF-22 did) and records real completed calls; phase 2 serves this release's brain on the same database and
    conversation. A model that still calls a retired tool gets the SDK's retry and the run goes on."""
    from brain import document_tools, kernel as brain_kernel
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    old_calls = [ToolCall("design_decision", {"line": "Keep replies short", "why": "client asked", "kind": "designer-added"}),
                 ToolCall("write_adr", {"title": "One agent", "decision": "No retrieval"}),
                 ToolCall("update_briefing", {"text": "Next: build"})]
    model = CensusTransport("anthropic", [*old_calls, Text("Recorded"),
                                          ToolCall("design_decision", {"line": "x", "why": "y", "kind": "designer-added"}),
                                          Text("Answered without it"), Text("Fine")])
    seen = {}

    async def scenario():
        with monkeypatch.context() as earlier:
            for name in ("design_decision", "write_adr", "update_briefing"):
                earlier.setattr(brain_kernel, name, getattr(document_tools, name), raising=False)
            async with _serve(settings, client, products, model) as (api, kernel):
                assert (await api.put(f"/api/workspaces/{wid}/sessions/brain:{wid}/mode", headers=_headers(),
                                      json={"selected_mode": "work"})).status_code == 200
                first = await _turn(api, kernel, wid, "history-1")
                seen["offered_then"] = _tools(model.requests[0])
                seen["first"] = (await api.get(f"/api/runs/{first}", headers=_headers())).json()["status"]
        async with _serve(settings, client, products, model) as (api, kernel):
            runs = [await _turn(api, kernel, wid, key) for key in ("history-2", "history-3")]
            seen["later"] = [(await api.get(f"/api/runs/{run}", headers=_headers())).json()["status"] for run in runs]
    run_async(scenario())
    assert {"design_decision", "write_adr", "update_briefing"} <= seen["offered_then"], "phase 1 is the earlier tool set"
    assert seen["first"] == "completed" and seen["later"] == ["completed", "completed"], seen
    store = products.owned(_who(settings.client_id), wid)
    assert "Keep replies short" in store.read_file(wid, "decision-log.md") and store.read_file(wid, "progress-briefing.md")
    last = json.loads(model.requests[-1].body)
    names = [block["name"] for message in last["messages"] for block in (message["content"] if isinstance(message["content"], list)
             else []) if isinstance(block, dict) and block.get("type") == "tool_use"]
    assert {"design_decision", "write_adr", "update_briefing"} <= set(names), names
    assert not {"design_decision", "write_adr", "update_briefing"} & _tools(model.requests[-1])
