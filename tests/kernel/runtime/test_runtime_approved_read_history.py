"""03.06 x 02.02d: committed approved READ results retain history eligibility."""

import json

import pytest

from agentogami.contracts import AgentSpec, ApprovalStatus
from brain.records import brain_state
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import authorize_rig, resume
from test_runtime_approval_resume import decide, set_approval_status
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres


def _decide_pending(rig, run_id, status):
    """`decide` for the approvals still pending: an earlier round's consumed approval stays as it is."""
    rows = [row for row in rig.db.rows("approvals", "run_id = :r", {"r": run_id}) if row["status"] == "pending"]
    assert rows

    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
            for row in rows:
                await set_approval_status(uow, row["approval_id"], expected_revision=row["revision"], status=status,
                                          decided_by="reviewer", note="Use the staging account.", decided_at=rig.clock())
    rig.db.run(go)


def _record_rig(runtime_db, monkeypatch, *turns):
    """One note call per response: a native tool cannot acknowledge its result inside its own batch (see
    `native_note_read_tools`), which the legacy form could."""
    calls = tuple(call for turn in turns for call in turn)
    names = frozenset(call.name for call in calls)
    raw = spec(tools=("native_note_read_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {
        name: {"reviewers": {"role": "supervisor"}} for name in names
    }
    rig = Rig(runtime_db, [*(Turn(calls=turn) for turn in turns), Turn(text="done")],
              allowed_tools=names, agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    assert rig.result(run_id).status.value == "waiting_approval"
    return rig, run_id


def test_approved_read_notes_keep_distinct_ids_revisions_and_stored_history(runtime_db, monkeypatch):
    # Permanent version of the independent union review's real SDK/PG probe.
    rig, run_id = _record_rig(runtime_db, monkeypatch,
        (Call("record_needs", {"statements": "First"}),), (Call("record_needs", {"statements": "Second"}),))
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "waiting_approval"
    _decide_pending(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "completed"
    operations = runtime_db.rows("operations", "run_id=:r ORDER BY tool_call_id", {"r": run_id})
    assert [row["status"] for row in operations] == ["succeeded", "succeeded"]
    shown = [json.loads(row["receipt"]["model_result"]) for row in operations]
    assert [item["refs"] for item in shown] == [["S1"], ["S2"]]
    assert [item["revision"] for item in shown] == [1, 2]
    state = brain_state(rig.stored(run_id))
    assert state.needs == "- [S1] First\n- [S2] Second"
    assert state.revision == 2


@pytest.mark.parametrize("status", [ApprovalStatus.APPROVED, ApprovalStatus.DENIED],
                         ids=["failed-read", "denied-read"])
def test_unsuccessful_approved_read_path_cannot_seed_note_history(runtime_db, monkeypatch, status):
    # The approved body refuses this overlong briefing; a denied body never runs.
    rig, run_id = _record_rig(runtime_db, monkeypatch, (Call("update_briefing", {"body": "x" * 2001}),))
    decide(rig, run_id, status)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "completed"
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    if status is ApprovalStatus.APPROVED:
        assert len(operations) == 1 and operations[0]["status"] == "failed"
    else:
        # The ask already persisted an operation; denial must never admit it.
        assert len(operations) == 1 and operations[0]["admitted_at"] is None
        assert not [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    state = brain_state(rig.stored(run_id))
    assert state.briefing == "" and state.revision == 0
