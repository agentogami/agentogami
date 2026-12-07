"""05.15: SDK data output never changes dispatch, frontier or stop ownership."""
import pytest
from execute_harness import LOOK, Call, Rig, Turn, LIMITS
from test_dispatch_admission import write_rig

from agentogami.contracts import RunStatus
from agentogami.kernel.context.pairs import split_pairs

pytestmark = pytest.mark.postgres
QUESTION = {"questions": [{"question": "Which format?", "choices": ["Short", "Detailed"], "multi_select": False}]}


def test_terminal_question_early_finish_skips_real_write_and_next_history_pairs(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    rig.census = type(rig.census)([
        Turn(calls=(Call("final_result", QUESTION), Call("probe.write", {"key": "0"}))),
        Turn(text="Next turn"),
    ])
    first = rig.execute()
    assert first.error is None, first.error
    assert rig.result(first.lease.run_id).status is RunStatus.COMPLETED
    assert rig.result(first.lease.run_id).model_dump(mode="json")["output"] == QUESTION
    assert rig.probe.looked == []
    assert rig.counted(first.lease.run_id) == 2
    assert runtime_db.rows("operations", "run_id=:r", {"r": first.lease.run_id}) == []
    assert runtime_db.rows("approvals", "run_id=:r", {"r": first.lease.run_id}) == []
    assert split_pairs(rig.stored(first.lease.run_id)) == []
    next_turn = rig.execute("Short")
    assert next_turn.error is None, next_turn.error
    assert rig.result(next_turn.lease.run_id).output == "Next turn"
    assert len(rig.census.requests) == 2
    assert rig.probe.looked == []


def test_terminal_question_over_tool_call_limit_keeps_stop_and_text_partial(runtime_db):
    rig = Rig(runtime_db, [Turn(text="Partial work", calls=(
        Call("final_result", QUESTION), Call(LOOK, {"key": "never"})))],
        limits=LIMITS.model_copy(update={"tool_calls": 1}))
    outcome = rig.execute()
    assert outcome.error is None, outcome.error
    result = rig.result(outcome.lease.run_id)
    assert result.status is RunStatus.LIMIT_REACHED
    assert result.limit_reason.value == "tool_calls"
    assert result.output == result.partial == "Partial work"
    assert rig.counted(outcome.lease.run_id) == 0
    assert rig.probe.looked == []
