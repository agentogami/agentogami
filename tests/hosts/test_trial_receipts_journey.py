"""(build list item 1, trial receipts) end to end at prompt p12: the packaged brain, the real kernel, dispatch, Studio's
routes and the test Postgres, with a scripted model (CensusTransport; no live model, no network).

A dry run in the design conversation leaves a receipt whose id its result shows. The conversation then fills the model's context
and the client goes on in a fresh conversation, whose history holds nothing of the try. There:

* progress/trials.md, rendered from the workspace's receipts, shows the try's receipt (and not another workspace's);
* a tried line citing that receipt lands with the host's evidence `receipt <id>`;
* a tried line citing a made-up receipt id, or a receipt of another workspace of the same person, is refused and nothing is
  written (the refusal is the tool's recorded no-effect result).
"""
import json
import re

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_designer_tools_native import with_designer_tool
from test_brain_tail_resume import _designer, _run
from test_workspace_rules_journey import _last_result

from agentogami.testing.census.models import Text, ToolCall

pytestmark = pytest.mark.postgres

TRIED = "tried: reading orders through the shop API; result: {r}; dropped: no connector staged yet"
RECEIPT = re.compile(r"tr_[0-9a-f]{12}")


def test_a_dry_runs_receipt_survives_a_fresh_conversation_and_only_its_own_workspaces_id_is_evidence(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    seen = {}

    async def after_try(sent):
        result = _last_result(sent.body)
        seen["try"] = result
        seen["receipt"] = RECEIPT.search(result).group(0)
        return Text("a" * 120_000)   # an answer that fills the model's window: the next turn goes on in a fresh conversation

    async def plant(engine, rows):
        """Another workspace of the same person, with a receipt of its own."""
        from agentogami.contracts import Principal
        from agentogami.hosts.trial_receipts import append_receipt
        person = Principal.model_validate(rows[0]["principal"])
        products = seen["products"]
        other = products.create(person)
        seen["foreign"] = append_receipt(products.owned(person, other), other, kind="named_query",
                                         content_hash="sha256:" + "c" * 64, outcome="passed", facts={}, run_id="run-x")["id"]

    async def read_project(sent):
        seen["trials"] = _last_result(sent.body)
        return ToolCall("project_read", {"path": "PROJECT.md"})

    async def cite_mine(sent):
        stamp = re.search(r"\*\*Record stamp:\*\* ([0-9a-f]{16})", _last_result(sent.body)).group(1)
        return ToolCall("update_project", {"section": "tried", "text": TRIED.format(r="no such connector"),
                                           "evidence": seen["receipt"], "stamp": stamp})

    async def cite_foreign(sent):
        return ToolCall("update_project", {"section": "tried", "text": TRIED.format(r="foreign"), "evidence": seen["foreign"]})

    script = [
        # the design conversation: one dry run of a connector that is not staged (a failed try leaves a receipt too)
        ToolCall("try_connector_read", {"connector": "shop_api", "operation": "get_order", "arguments": {}}), after_try,
        # the fresh conversation's first turn
        ToolCall("project_read", {"path": "progress/trials.md"}), read_project, cite_mine, cite_foreign,
        ToolCall("update_project", {"section": "tried", "text": TRIED.format(r="made up"), "evidence": "tr_" + "0" * 12}),
        ToolCall("project_read", {"path": "project/tried.md"}), Text("Here is where things stand."),
    ]
    turns = [("Try the shop API first.", "receipts-1", False), ("question two", "receipts-2", False),
             ("and then?", "receipts-3", False)]
    import agentogami.hosts.product as product_module
    created = product_module.ProductServices.__init__

    def keep(self, *args, **kwargs):
        created(self, *args, **kwargs)
        seen["products"] = self
    monkeypatch.setattr(product_module.ProductServices, "__init__", keep)
    with_designer_tool(brain_client, "credentials.write")   # the dry runs need the person's credentials.write, as test_connection
    bodies, rows, wid, products, settings, _ = _run(brain_api_db, brain_client, tmp_path, monkeypatch, "p12", script, turns,
                                                    window=66_000, hooks={2: plant})
    assert (rows[1]["status"], rows[1]["limit_reason"]) == ("limit_reached", "context"), ("fixture: the conversation is full", [
        (row["status"], row["limit_reason"], row["session_id"]) for row in rows], seen.get("try"))
    assert rows[2]["session_id"] != f"brain:{wid}" and rows[2]["status"] == "completed", [
        (row["status"], row["limit_reason"]) for row in rows]
    answer = json.loads(seen["try"][seen["try"].index("{"):seen["try"].rindex("}") + 1])
    assert answer["error"] == "no_such_connector" and answer["receipt"]["id"] == seen["receipt"], answer
    fresh = _designer(bodies[2])
    assert seen["receipt"] not in fresh[0], "the fresh conversation's first request holds nothing of the try"
    results = [_last_result(body) for body in fresh[1:]]
    trials = seen["trials"]
    assert seen["receipt"] in trials and "API read" in trials and "failed (no_such_connector)" in trials, trials
    assert seen["foreign"] not in trials, "another workspace's receipt is never shown here"
    assert f"with evidence receipt {seen['receipt']}" in results[2], results[2]
    for result, raw in zip(results[3:5], (seen["foreign"], "tr_" + "0" * 12)):
        assert f"'{raw}'" in result and "is in this agent's records" in result and "Nothing was written" in result, result
    tried = results[5]
    assert f"evidence: receipt {seen['receipt']}" in tried and "foreign" not in tried and "made up" not in tried, tried
    from brain.project_record import parse_notes
    store = products.owned(_who(settings.client_id), wid)
    with store.writer(wid):
        notes = parse_notes(store.read_file(wid, "project/notes.json"))
    assert [t.evidence for t in notes.tried] == [("receipt", seen["receipt"])]
