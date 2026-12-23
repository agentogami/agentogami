"""03.08: a durable refusal retires its frontier before the next approval batch."""

import httpx
import pytest
import runtime_probe_tools
from pydantic_ai.messages import ToolReturnPart
from sqlalchemy import select

from execute_harness import Rig, Turn, Call, LOOK
from test_runtime_ask import asking_rig
from test_approval_lifecycle import scan
from test_dispatch_admission import Authority
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.contracts import StateUnavailable
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables

pytestmark = pytest.mark.postgres

# What the model reads for a card answered with a note: the person's words, said to be theirs. The bare note ("try it first") read
# as the tool's own refusal, and a model repeated it to the person as a rule of the platform.
SAID = ("This call did not run. Its approval card was shown, and the person who read it asked for changes instead of approving it. "
        "Their own words, not a rule of the platform: Use the corrected key.")


def corrected_rig(db):
    template = asking_rig(db, expires="1s")
    return Rig(db, [Turn(calls=(Call(LOOK, {"key": "original"}),)),
        Turn(calls=(Call(LOOK, {"key": "corrected"}),)), Turn(text="done")], agent=template.agent)


def resolve_first(rig, run_id, ending):
    if ending == "expiry":
        rig.clock.advance(2)
        scan(rig, run_id)
        return
    [approval] = rig.db.rows("approvals", "run_id=:r", {"r": run_id})

    async def decide(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if ending == "version":
                await runtime.sweep_approvals(tool_version=lambda name: "2")
                return
            service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), Authority(rig),
                tools=[runtime_probe_tools.look.spec], clock=rig.clock, approvals_decided=runtime.approvals_decided)
            await service.decide(approval["approval_id"],
                rig.principal().model_copy(update={"subject_id": "reviewer"}),
                ending, 0, "Use the corrected key.")
    rig.db.run(decide)


@pytest.mark.parametrize("ending", ["expiry", "request_changes", "deny", "version"])
def test_refusal_checkpoint_allows_corrected_approval_batch(runtime_db, ending):
    rig = corrected_rig(runtime_db)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    assert rig.result(run_id).status.value == "waiting_approval"
    resolve_first(rig, run_id, ending)
    [original] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    scan(rig, run_id, execute=True)
    rows = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert len(rig.census.requests) == 2 and rig.probe.looked == []
    assert rig.result(run_id).status.value == "waiting_approval", (rig.result(run_id).status, rows)
    assert sorted(r["status"] for r in rows) == ["awaiting_approval", "rejected"]
    assert len(rig.result(run_id).pending_approvals) == 1
    assert runtime_db.rows("approvals", "approval_id=:a", {"a": original["approval_id"]}) == [original]
    returns = [part for msg in rig.stored(run_id) for part in msg.parts if isinstance(part, ToolReturnPart)]
    assert len(returns) == 1 and returns[0].tool_call_id == "toolu_0_0"
    assert runtime_db.run_row(run_id)["policy_denials"] == 0


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_refusal_checkpoint_closure_and_result_recover_atomically(runtime_db, monkeypatch, fault):
    rig = corrected_rig(runtime_db)
    run_id = rig.execute().lease.run_id
    resolve_first(rig, run_id, "request_changes")
    [decision] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    original = SqlUnitOfWork.__aexit__
    reached = []

    async def fail(uow, kind, error, tb):
        checkpointed = False
        if kind is None and not reached:
            payloads = (await uow.session.execute(select(tables.messages.c.payload).where(
                tables.messages.c.run_id == run_id))).scalars().all()
            checkpointed = any(part.get("part_kind") == "tool-return" for payload in payloads
                               for part in payload["parts"])
        if checkpointed:
            # Inspect the real transaction, then fail before or after its COMMIT.
            operation = (await uow.session.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().one()
            assert operation["status"] == "rejected"
            assert decision["note"] == "Use the corrected key." and operation["reason"] == SAID
            reached.append(True)
            if fault == "rollback":
                failure = StateUnavailable(commit_unknown=False)
                await original(uow, type(failure), failure, failure.__traceback__)
                raise failure
        result = await original(uow, kind, error, tb)
        if checkpointed:
            raise StateUnavailable(commit_unknown=True)
        return result

    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", fail)
    with pytest.raises(StateUnavailable) as failure:
        scan(rig, run_id, execute=True)
    assert failure.value.commit_unknown is (fault == "lost_ack")
    assert reached == [True] and len(rig.census.requests) == 1
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    returns = [part for msg in rig.stored(run_id) for part in msg.parts if isinstance(part, ToolReturnPart)]
    assert operation["status"] == ("awaiting_approval" if fault == "rollback" else "rejected")
    assert len(returns) == (0 if fault == "rollback" else 1)
    assert runtime_db.rows("approvals", "approval_id=:a", {"a": decision["approval_id"]}) == [decision]
    assert runtime_db.run_row(run_id)["status"] == "running"
    async def recover(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            assert (await runtime.recover(run_id)).value == "interrupted"
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("recovered-refusal", 1)
            await runtime.execute(lease)
    runtime_db.run(recover)
    assert rig.result(run_id).status.value == "waiting_approval"
    assert sorted(op["status"] for op in runtime_db.rows("operations", "run_id=:r", {"r": run_id})) == [
        "awaiting_approval", "rejected"]
    returns = [part for msg in rig.stored(run_id) for part in msg.parts if isinstance(part, ToolReturnPart)]
    assert [(part.tool_call_id, part.content, part.outcome) for part in returns] == [
        ("toolu_0_0", SAID, "denied")]
    rejected = [event for event in rig.events(run_id) if event["type"] == "operation.rejected"]
    assert len(rejected) == 1 and rejected[0]["op_id"] == operation["op_id"]
    assert len(rig.census.requests) == 2 and rig.probe.looked == []
    assert runtime_db.rows("approvals", "approval_id=:a", {"a": decision["approval_id"]}) == [decision]


def test_refusal_checkpoint_mixed_batch_preserves_approved_operation(runtime_db, monkeypatch):
    from test_dispatch_admission import authorize_rig

    template = asking_rig(runtime_db)
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "approved"}), Call(LOOK, {"key": "refused"}))),
        Turn(calls=(Call(LOOK, {"key": "corrected"}),)), Turn(text="done")], agent=template.agent)
    authorize_rig(rig, monkeypatch)
    run_id = rig.execute().lease.run_id
    approvals = runtime_db.rows("approvals", "run_id=:r ORDER BY tool, op_id", {"r": run_id})
    ops = {op["op_id"]: op for op in runtime_db.rows("operations", "run_id=:r", {"r": run_id})}

    async def decide(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), Authority(rig),
                tools=[runtime_probe_tools.look.spec], clock=rig.clock, approvals_decided=runtime.approvals_decided)
            for approval in approvals:
                await service.decide(approval["approval_id"],
                    rig.principal().model_copy(update={"subject_id": "reviewer"}),
                    "approve" if ops[approval["op_id"]]["args"]["key"] == "approved" else "deny", 0,
                    "Use a corrected key.")
    runtime_db.run(decide)
    scan(rig, run_id, execute=True)
    assert rig.result(run_id).status.value == "waiting_approval"
    assert rig.probe.looked == [("toolu_0_0", "approved")]
    assert sorted(op["status"] for op in runtime_db.rows("operations", "run_id=:r", {"r": run_id})) == [
        "awaiting_approval", "rejected", "succeeded"]
    assert sorted(a["status"] for a in runtime_db.rows("approvals", "run_id=:r", {"r": run_id})) == [
        "consumed", "denied", "pending"]
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.rejected"]) == 1
    assert runtime_db.run_row(run_id)["policy_denials"] == 0
