"""Build list item 3 (the same failure three times) end to end at prompt p12: the packaged brain, the real kernel, dispatch,
Studio's routes and the test Postgres, with a scripted model (CensusTransport; no live model, no network).

The scripted brain reads a file that is not in its project tree (project_read refuses it) in five turns of one design
conversation, as the live runs looped on one dead end:

* turns 1 and 2 run the call; turn 3's call is the third identical one, refused twice for the same reason, so the brain
  guard refuses it before its body runs, with the named reason that says what lifts it, and the refusal is recorded; a new
  client message alone did not lift it, so turns 4 and 5 are refused the same way;
* turn 6: the client asks for something else, and the brain's other call runs.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_tail_resume import _designer, _layer7, _run
from test_workspace_rules_journey import _last_result

from agentogami.testing.census.models import Text, ToolCall

pytestmark = pytest.mark.postgres

DEAD_END = {"path": "notes/plan-v2.md"}


def _json(result):
    """A tool result's JSON, out of its untrusted-data wrapper."""
    return json.loads(result[result.index("{"):result.rindex("}") + 1])


def test_the_same_refused_call_turn_after_turn_is_refused_from_the_third(brain_api_db, brain_client, tmp_path, monkeypatch):
    seen = {"results": []}

    async def dead_end(sent):
        return ToolCall("project_read", dict(DEAD_END))

    async def after(sent):
        seen["results"].append(_last_result(sent.body))
        return Text("That file is not there.")

    async def plan(sent):
        return ToolCall("project_read", {"path": "PROJECT.md"})

    script = [dead_end, after] * 5 + [plan, after]
    turns = [("Show me plan v2.", "lg-1", False), ("Please try again.", "lg-2", False), ("Again.", "lg-3", False),
             ("One more time.", "lg-4", False), ("Please, plan v2.", "lg-5", False), ("Then show me the project page.", "lg-6", False)]
    bodies, rows, wid, products, settings, _ = _run(brain_api_db, brain_client, tmp_path, monkeypatch, "p12", script, turns)
    assert [row["status"] for row in rows] == ["completed"] * 6, [(r["status"], r["limit_reason"]) for r in rows]
    assert all("## Next move" not in _layer7(_designer(body)[0]) for body in bodies if _designer(body)), "no move"
    # turns 1 and 2 ran the body (its own refusal); turns 3 to 5 were refused by the guard before the body ran
    assert all('"ok": false' in result and "repeated_call" not in result for result in seen["results"][:2]), seen["results"][:2]
    refused = _json(seen["results"][2])
    assert refused["error"] == "repeated_call" and "refused 2 times for the same reason" in refused["reason"], refused
    assert all(_json(result)["error"] == "repeated_call" for result in seen["results"][3:5])
    assert "a new message alone does not lift it" in refused["reason"] and "a call with other arguments is not refused" in refused["reason"]
    # the refusal is recorded, by the platform, with the same exact call's identity
    from agentogami.hosts import attempts as host_attempts
    from agentogami.contracts import Principal
    person = Principal.model_validate(rows[0]["principal"])
    kept, _ = host_attempts.read_attempts(products.owned(person, wid), wid)
    refusals = [row for row in kept if row["tool"] == "project_read" and row["outcome"] == "refused"]
    assert [row["code"] for row in refusals] == ["refused"] * 2 + ["repeated_call"] * 3 and len({row["call"] for row in refusals}) == 1
    assert refusals[2]["run_id"] == rows[2]["run_id"] and refusals[-1]["run_id"] == rows[4]["run_id"]
    # turn 6: the client asked for something else, and the brain's other call ran
    shown = _json(seen["results"][5])
    assert shown["path"] == "PROJECT.md" and "content" in shown, seen["results"][5][:300]
