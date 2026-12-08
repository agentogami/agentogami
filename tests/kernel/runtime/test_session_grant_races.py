"""03.30 deterministic database lock orders; no sleeps as race evidence."""
from __future__ import annotations

import asyncio
import httpx
import pytest
from sqlalchemy import text

from agentogami.kernel.policy import decisions, revisions, session_grants
from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionConflict
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.advisory import advisory_key
from test_session_grants import grant_rig, start_human
import ask_probe_tools

pytestmark = pytest.mark.postgres


async def blocked_policy(engine, rig, task):
    key = advisory_key(revisions.lock_name(rig.client_id)) & ((1 << 64) - 1)

    async def observe():
        async with engine.connect() as connection:
            while not task.done():
                if (await connection.execute(text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                    "AND classid::bigint=:hi AND objid::bigint=:lo AND NOT granted)"
                ), {"hi": key >> 32, "lo": key & 0xffffffff})).scalar_one():
                    return
        await task
        pytest.fail("contender did not wait on the held policy transaction lock")
    await asyncio.wait_for(observe(), 10)


@pytest.mark.parametrize("winner", ["decision", "ending"])
def test_session_grant_end_serializes_with_pending_decision(runtime_db, monkeypatch, winner):
    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    observed = []

    async def check(engine):
        held, release = asyncio.Event(), asyncio.Event()

        async def gate():
            held.set()
            await asyncio.wait_for(release.wait(), 10)

        real_issue, real_end = decisions.issue, session_grants.end_session

        async def issue(uow, *args):
            result = await real_issue(uow, *args)
            uow.before_commit(gate)
            return result

        async def end(uow, *args):
            await real_end(uow, *args)
            uow.before_commit(gate)

        async def notified(run, scope):
            observed.append("decision-ack")

        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority, tools=[ask_probe_tools.write.spec],
                                        clock=rig.clock, approvals_decided=notified)
            if winner == "decision":
                monkeypatch.setattr(decisions, "issue", issue)
            else:
                monkeypatch.setattr(session_grants, "end_session", end)
            actions = {
                "decision": lambda: service.decide(approval["approval_id"],
                    rig.principal().model_copy(update={"subject_id": "reviewer"}), "approve_for_session", 0),
                "ending": lambda: runtime._end_session(rig.principal(), rig.session_id),
            }
            first = asyncio.create_task(actions[winner]())
            await asyncio.wait_for(held.wait(), 10)
            other = asyncio.create_task(actions["ending" if winner == "decision" else "decision"]())
            try:
                await blocked_policy(engine, rig, other)
                observed.append("blocked")
            finally:
                release.set()
            return await asyncio.wait_for(asyncio.gather(first, other, return_exceptions=True), 10)
    answers = runtime_db.run(check)
    assert "blocked" in observed and rig.probe.looked == []
    grants = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert len(grants) == (1 if winner == "decision" else 0)
    assert all(grant["end_reason"] == "session_ended" for grant in grants)
    assert sum(isinstance(answer, DecisionConflict) for answer in answers) == (winner == "ending")
    assert all(answer is None or isinstance(answer, DecisionConflict) or getattr(answer, "status", None)
               for answer in answers)
    assert len([e for e in rig.events(run_id) if e["type"] == "session.ended"]) == 1


@pytest.mark.parametrize("same_approval", [True, False])
def test_session_grant_concurrent_decisions_keep_one_live_row(runtime_db, monkeypatch, same_approval):
    from execute_harness import Call, StreamCensus, Turn
    rig, authority = grant_rig(runtime_db, monkeypatch)
    rig.census = StreamCensus([Turn(calls=(Call("probe.write", {"key": "0"}), Call("probe.write", {"key": "1"})))])
    run_id = start_human(rig)
    approvals = runtime_db.rows("approvals", "run_id=:r ORDER BY approval_id", {"r": run_id})
    assert len(approvals) == 2

    async def check(engine):
        async def notified(*args):
            pass
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority, tools=[ask_probe_tools.write.spec],
                                    clock=rig.clock, approvals_decided=notified)
        actor = rig.principal().model_copy(update={"subject_id": "reviewer"})
        chosen = [approvals[0], approvals[0] if same_approval else approvals[1]]
        return await asyncio.gather(*(service.decide(a["approval_id"], actor, "approve_for_session", 0)
                                      for a in chosen), return_exceptions=True)
    answers = runtime_db.run(check)
    assert sum(isinstance(answer, DecisionConflict) for answer in answers) == same_approval
    assert all(isinstance(answer, DecisionConflict) or getattr(answer, "status", None) for answer in answers)
    [grant] = runtime_db.rows("session_grants", "session_id=:s AND ended_at IS NULL", {"s": rig.session_id})
    assert grant["approval_id"] in {a["approval_id"] for a in approvals}
    assert rig.probe.looked == []


@pytest.mark.parametrize("winner", ["admission", "ending"])
def test_session_grant_end_serializes_with_effect_admission(runtime_db, monkeypatch, winner):
    from agentogami.kernel.dispatch import admission
    from execute_harness import StreamCensus, Turn
    from runtime_harness import new_id
    from test_session_grants import prime_grant
    first, _, _ = prime_grant(runtime_db, monkeypatch)
    rig, _ = grant_rig(runtime_db, monkeypatch)
    rig.client_id, rig.session_id = first.client_id, first.session_id
    rig.census = StreamCensus([rig.turns[0], Turn(text="done")])
    waited = []

    async def check(engine):
        held, release = asyncio.Event(), asyncio.Event()
        real_use, real_end = admission.usable, session_grants.end_session

        async def gate():
            held.set()
            await asyncio.wait_for(release.wait(), 10)

        async def use(uow, *args, **kwargs):
            result = await real_use(uow, *args, **kwargs)
            if result is not None:
                uow.before_commit(gate)
            return result

        async def end(uow, *args):
            await real_end(uow, *args)
            uow.before_commit(gate)

        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            run_id = await runtime._start_authenticated(rig.principal(), rig.session_id, "next", new_id("key"))
            [lease] = await runtime.claim("grant-race-worker", 1)
            if winner == "admission":
                monkeypatch.setattr(admission, "usable", use)
            else:
                monkeypatch.setattr(session_grants, "end_session", end)
            actions = {"admission": lambda: runtime.execute(lease),
                       "ending": lambda: runtime._end_session(rig.principal(), rig.session_id)}
            leading = asyncio.create_task(actions[winner]())
            await asyncio.wait_for(held.wait(), 10)
            following = asyncio.create_task(actions["ending" if winner == "admission" else "admission"]())
            try:
                await blocked_policy(engine, rig, following)
                waited.append(True)
            finally:
                release.set()
            await asyncio.wait_for(asyncio.gather(leading, following), 10)
            return run_id
    run_id = runtime_db.run(check)
    assert waited and len(rig.probe.looked) == (winner == "admission")
    [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert grant["end_reason"] == "session_ended"
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert sum(op["grant_id"] is not None for op in operations) == (winner == "admission")
