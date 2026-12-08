"""Build list item 2 (the attempts log) end to end at prompt p12: the packaged brain, the real kernel, dispatch, Studio's
routes and the test Postgres, with a scripted model (CensusTransport; no live model, no network).

The scripted brain sends the same refused self-test (eval_run, a target of another client: refused before anything is admitted) in
three turns; the third turn also says enough to fill the model's window, so the client goes on in a fresh conversation, whose
history holds none of it. There the platform's own records say what failed:

* the pointer line on every request counts the open group, and the Resume block of the fresh conversation's first turn shows it:
  "eval_run refused 3 times, reason target_other_client, turns 1 to 3" (the admission's refusal names its stable code,
  where before every quality refusal grouped under the generic `refused`);
* project/attempts.md, read with project_read, lists the same group with its detail;
* in the design conversation the count grows turn by turn (the pointer line is counted again after each refusal);
* another workspace of the same person, with an attempt of its own, is never shown here.
"""
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_tail_resume import RESUME, _designer, _layer7, _run
from test_workspace_rules_journey import _last_result

from agentogami.testing.census.models import Text, ToolCall

pytestmark = pytest.mark.postgres

LIMITS = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=500_000)
GROUP = "eval_run refused 3 times, reason target_other_client, turns 1 to 3"   # The refusal's own code


def test_three_refused_self_tests_are_one_group_a_fresh_conversation_reads_from_the_records(brain_api_db, brain_client,
                                                                                            tmp_path, monkeypatch):
    seen = {}

    def eval_call(text=""):
        return ToolCall("eval_run", dict(workspace_id=seen["wid"], set_version="0" * 64, set_sha256="0" * 64,
                                         fixture_version="0" * 64, fixture_sha256="0" * 64,
                                         agent_version={"client_id": "another-client", "name": "x", "version": "1",
                                                        "spec_hash": "h" * 16},
                                         total_limits=LIMITS, case_limits=LIMITS), text=text)

    async def evaluate(sent):
        return eval_call()

    async def evaluate_and_fill(sent):
        # the third turn says 80,000 characters before its call: the refusal is recorded, and the turn's next request is too
        # large to admit, with no turn older than the three kept to compact, so the next message goes on in a fresh conversation
        return eval_call("a" * 80_000)

    async def after(sent):
        seen.setdefault("refusals", []).append(_last_result(sent.body))
        return Text("The self-test was refused.")

    async def plant(engine, rows):
        """Another workspace of the same person, with a refusal of its own."""
        from agentogami.contracts import Principal
        from agentogami.hosts.attempts import record_outcome
        person = Principal.model_validate(rows[0]["principal"])
        other = seen["products"].create(person)
        record_outcome(seen["products"].owned(person, other), other, tool="eval_run", code="foreign_code",
                       detail="FOREIGN-WORKSPACE-DETAIL", run_id="run-x")

    async def read_log(sent):
        return ToolCall("project_read", {"path": "project/attempts.md"})

    async def done(sent):
        seen["attempts"] = _last_result(sent.body)
        return Text("Here is where things stand.")

    script = [evaluate, after, evaluate, after, evaluate_and_fill, read_log, done]
    turns = [("Run the self-test.", "att-1", False), ("Again please.", "att-2", False), ("Once more.", "att-3", False),
             ("where are we?", "att-4", False)]
    import agentogami.hosts.product as product_module
    created, made = product_module.ProductServices.__init__, product_module.ProductServices.create

    def keep(self, *args, **kwargs):
        created(self, *args, **kwargs)
        seen["products"] = self

    def remember(self, *args, **kwargs):
        wid = made(self, *args, **kwargs)
        seen.setdefault("wid", wid)
        return wid
    monkeypatch.setattr(product_module.ProductServices, "__init__", keep)
    monkeypatch.setattr(product_module.ProductServices, "create", remember)
    from test_brain_designer_tools_native import with_designer_tool
    with_designer_tool(brain_client, "workspace.evaluate")   # the self-test admission's scope, as tests/hosts/test_quality_starter.py
    bodies, rows, wid, products, settings, _ = _run(brain_api_db, brain_client, tmp_path, monkeypatch, "p12", script, turns,
                                                    window=66_000, hooks={2: plant})
    assert wid == seen["wid"]
    assert [row["status"] for row in rows[:2]] == ["completed"] * 2, [(r["status"], r["limit_reason"]) for r in rows]
    assert (rows[2]["status"], rows[2]["limit_reason"]) == ("limit_reached", "context"), "fixture: the conversation is full"
    assert rows[3]["session_id"] != f"brain:{wid}" and rows[3]["status"] == "completed"
    assert len(seen["refusals"]) == 2 and all("another client" in refusal for refusal in seen["refusals"]), seen["refusals"]
    # the design conversation: the pointer line counts the open group on every request, again after each refusal
    pointers = [_layer7(_designer(bodies[n])[0]) for n in range(3)]
    assert "failed attempts: 0 open" in pointers[0] and all("failed attempts: 1 open" in text for text in pointers[1:])
    assert all(RESUME not in text for text in pointers), "no Resume block before a reset"
    # the fresh conversation's first turn
    fresh = [_layer7(body) for body in _designer(bodies[3])]
    assert len(fresh) == 2 and all(RESUME in text for text in fresh)
    block = fresh[0][fresh[0].rindex(RESUME):]
    assert "Failed attempts still open, from the platform's records (1; project/attempts.md has every group):" in block, block
    assert GROUP in block and "another client" in block, block
    assert "failed attempts: 1 open" in fresh[0]
    log = seen["attempts"]
    print("\nATTEMPTS-RESUME:\n" + "\n".join(line for line in block.splitlines() if "attempt" in line or "refused" in line
                                            or line.startswith("| evaluation")))
    print("ATTEMPTS-POINTER:", next(line for line in fresh[0].splitlines() if "failed attempts:" in line))
    print("ATTEMPTS-FILE:\n" + log)
    assert f"- {GROUP} · last " in log and "evaluation target belongs to another client" in log, log
    for text in (*fresh, log):
        assert "FOREIGN-WORKSPACE-DETAIL" not in text and "foreign_code" not in text, "another workspace is never shown here"
