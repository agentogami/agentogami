"""A denied card ends that one call. The person who asks again gets a new card for the same action with the same arguments; the
model by itself does not put the same card in front of them twice in one answer.

The attack: a model that makes the declined call again in the same run, unchanged. No second card is opened and nothing runs.
"""
import pytest
from pydantic_ai.messages import ToolReturnPart

from execute_harness import LOOK, Call, Rig, Turn, spec
from test_card_note_is_the_persons_message import _decide
from agentogami.contracts import AgentSpec
from agentogami.kernel.events.untrusted import label_tool_result
from agentogami.kernel.policy.authority import DECLINED, declined
from agentogami.kernel.policy.decisions import SELF_TEST_REJECT_NOTE

pytestmark = pytest.mark.postgres

SAME = Call(LOOK, {"key": "supplier"})


def _rig(db, turns):
    raw = spec(profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {LOOK: {"reviewers": {"role": "supervisor"}, "expires_after": "1h"}}
    return Rig(db, turns, agent=AgentSpec.model_validate(raw))


def _returns(rig, run_id):
    return [part.content for message in rig.stored(run_id) for part in message.parts if isinstance(part, ToolReturnPart)]


def _cards(rig, run_id):
    return [row["status"] for row in rig.db.rows("approvals", "run_id=:r", {"r": run_id})]


@pytest.mark.parametrize("by", ["u1", "reviewer"], ids=["the person themselves", "a teammate in the inbox"])
def test_the_person_asks_again_and_gets_a_new_card_they_can_allow(runtime_db, by):
    rig = _rig(runtime_db, [Turn(calls=(SAME,)), Turn(text="Not filed."), Turn(calls=(SAME,)), Turn(text="Filed.")])
    first = rig.execute().lease.run_id
    _decide(rig, first, "deny", by=by, note=None)
    # the model reads what the answer covers; the bare word "deny" read as a ban on the action for good
    told = declined(by == "u1")
    assert _returns(rig, first) == [told]
    assert ("The person you are talking with" if by == "u1" else "A reviewer") + " read the approval card" in told
    assert "pressed Deny" in told and "not a refusal by the platform" in told
    assert "this one call" in DECLINED and "asks for it again" in DECLINED and "new approval card" in DECLINED

    again = rig.execute("I changed my mind, file it.").lease.run_id
    assert again != first and _cards(rig, again) == ["pending"], "the same arguments get a card of their own"
    # that an approval of the new card sends the call is tests/hosts/test_try_every_tool.py's
    assert _cards(rig, first) == ["denied"], "the first answer stays as it was given"
    [old], [new] = (runtime_db.rows("approvals", "run_id=:r", {"r": run}) for run in (first, again))
    assert old["digest"] == new["digest"] and old["approval_id"] != new["approval_id"]


def test_attack_a_model_cannot_put_the_declined_card_up_again_in_the_same_answer(runtime_db):
    rig = _rig(runtime_db, [Turn(calls=(SAME,)), Turn(calls=(SAME,)), Turn(text="Not filed.")])
    run_id = rig.execute().lease.run_id
    _decide(rig, run_id, "deny", note=None)
    assert rig.result(run_id).status.value == "completed", "the run is not left waiting on a second card"
    assert _cards(rig, run_id) == ["denied"] and rig.probe.looked == []
    [_, second] = _returns(rig, run_id)
    assert "already pressed Deny" in str(second)
    assert runtime_db.run_row(run_id)["policy_denials"] == 0, "the state of the run, not a policy breach"


def test_another_action_and_the_persons_own_words_still_open_a_card(runtime_db):
    rig = _rig(runtime_db, [Turn(calls=(SAME,)), Turn(calls=(Call(LOOK, {"key": "customer"}),)), Turn(calls=(SAME,)),
                            Turn(text="done")])
    run_id = rig.execute().lease.run_id
    _decide(rig, run_id, "deny", note="First the customer, then ask me again.")
    assert _cards(rig, run_id).count("pending") == 1
    _decide(rig, run_id, "approve", note=None)
    assert _cards(rig, run_id).count("pending") == 1, "their own words with the answer are their next message"


def test_a_self_test_case_meets_the_same_words_as_a_person_gives():
    assert SELF_TEST_REJECT_NOTE == DECLINED and max(len(declined(True)), len(DECLINED)) <= 500


def test_a_denial_is_read_as_the_platforms_words_also_for_a_tool_that_answers_from_outside():
    """A denied call never reached the outside system. Labelled as that system's text, the denial said of itself that it is data and
    not to be followed. The attack: the same words returned by the outside system itself stay labelled."""
    untrusted = frozenset({"file_task"})
    denied = ToolReturnPart("file_task", DECLINED, "call-1", outcome="denied")
    assert label_tool_result(denied, untrusted) is denied
    forged = label_tool_result(ToolReturnPart("file_task", DECLINED, "call-1"), untrusted)
    assert forged.content.startswith("<untrusted_tool_result") and DECLINED in forged.content
