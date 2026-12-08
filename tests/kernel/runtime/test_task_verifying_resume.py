"""Ongoing native verifying work survives worker loss and approval waits."""
import httpx
import pytest
from sqlalchemy import select

from agentogami.kernel.state import tables
from execute_harness import Call, StreamCensus, Turn
from test_task_context_native import _briefs, _task_lease
from test_task_starter import approved_task
import test_tasks as task_test


def _verifying_rig(db, monkeypatch, *, automatic=False):
    monkeypatch.setattr(task_test, "TOOLS", task_test.TOOLS | {"set_task_state"})
    return approved_task(db, monkeypatch, auto_resume=automatic, spend=5_000_000)


@pytest.mark.postgres
@pytest.mark.parametrize("automatic", [False, True])
def test_verifying_native_worker_loss_requires_human_resume(runtime_db, monkeypatch, automatic):
    from agentogami.contracts import StaleGeneration
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.task_start_schema import starts, automatic_resumes

    rig, authority, task = _verifying_rig(runtime_db, monkeypatch, automatic=automatic)
    async def scenario(engine):
        holder = {}
        async def lose_verifying_worker(sent):
            # The real first tool and next checkpoint have committed. Expire
            # the actual worker lease; its next fenced frontier must fail.
            async with engine.connect() as conn:
                state = (await conn.execute(select(tasks.c.state).where(
                    tasks.c.task_id == task["task_id"]))).scalar_one()
                operation = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == holder["lease"].run_id,
                    tables.operations.c.tool == "set_task_state"))).mappings().one()
            assert state == "verifying" and operation["status"] == "succeeded"
            assert '"state": "verifying"' in _briefs(rig)[-1]
            rig.clock.advance(holder["runtime"]._lease.total_seconds() + 1)
            return Turn(text="stale worker must not commit this answer")
        rig.census = StreamCensus([
            Turn(calls=(Call("set_task_state", {"task": task["task_id"], "expected_revision": 1,
                                               "state": "verifying", "reason": "Verify the report"}),)),
            lose_verifying_worker, Turn(text="verified after human resume"),
        ])
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, _, lost = await _task_lease(rig, authority, task, engine, client)
            holder.update(runtime=runtime, lease=lost)
            with pytest.raises(StaleGeneration):
                await runtime.execute(lost)
            await runtime.recover(lost.run_id)
            assert (await runtime.result(lost.run_id, rig.principal())).status.value == "interrupted"
            await Scanner(runtime).scan_once()
            assert await runtime.claim("verifying-needs-human", 1) == [], "verifying must not gain automatic wake authority"
            await runtime.resume(lost.run_id, rig.principal())
            [replacement] = await runtime.claim("verifying-human-replacement", 1)
            assert replacement.run_id == lost.run_id and replacement.generation > lost.generation
            await runtime.execute(replacement)
            assert (await runtime.result(lost.run_id, rig.principal())).status.value == "completed"
            async with engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
                assert (await conn.execute(select(automatic_resumes).where(
                    automatic_resumes.c.task_id == task["task_id"]))).all() == []
            return lost.run_id
    run = runtime_db.run(scenario)
    assert len(rig.census.requests) == 3
    assert len(_briefs(rig)) == 3 and '"state": "verifying"' in _briefs(rig)[-1]
    assert "stale worker must not commit this answer" not in str(rig.messages(run))


@pytest.mark.postgres
def test_verifying_native_approval_wake_keeps_existing_run(runtime_db, monkeypatch):
    from agentogami.contracts import PolicyApprovalSpec
    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.task_start_schema import starts, automatic_resumes
    from agentogami.kernel.policy.decisions import ApprovalDecisions

    rig, authority, task = _verifying_rig(runtime_db, monkeypatch)
    rig.agent = rig.agent.model_copy(update={"policy": rig.agent.policy.model_copy(update={"approvals": {
        "attach_task": PolicyApprovalSpec(reviewers={"role": "supervisor"})}})})
    rig.census = StreamCensus([
        Turn(calls=(Call("set_task_state", {"task": task["task_id"], "expected_revision": 1,
                                           "state": "verifying", "reason": "Verify the report"}),)),
        Turn(calls=(Call("attach_task", {"task": task["task_id"], "session": task["task_session_id"]}),)),
        Turn(text="verified after approval"),
    ])
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, _, lease = await _task_lease(rig, authority, task, engine, client)
            await runtime.execute(lease)
            assert (await runtime.result(lease.run_id, rig.principal())).status.value == "waiting_approval"
            assert await runtime.claim("verifying-approval-pending", 1) == []
            async with engine.connect() as conn:
                assert (await conn.execute(select(tasks.c.state).where(
                    tasks.c.task_id == task["task_id"]))).scalar_one() == "verifying"
                approval = (await conn.execute(select(tables.approvals).where(
                    tables.approvals.c.run_id == lease.run_id))).mappings().one()
            tools, _ = runtime._assembler._assembled_tools(runtime._spec_ref)
            decisions = ApprovalDecisions(runtime._units, authority, tools=tools, clock=rig.clock,
                                          approvals_decided=runtime.approvals_decided)
            await decisions.decide(approval["approval_id"],
                rig.principal().model_copy(update={"subject_id": "reviewer"}), "approve", approval["revision"])
            [replacement] = await runtime.claim("verifying-approved-worker", 1)
            assert replacement.run_id == lease.run_id and replacement.generation > lease.generation
            await runtime.execute(replacement)
            assert (await runtime.result(lease.run_id, rig.principal())).status.value == "completed"
            async with engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
                assert (await conn.execute(select(automatic_resumes).where(
                    automatic_resumes.c.task_id == task["task_id"]))).all() == []
                assert (await conn.execute(select(tables.approvals.c.status).where(
                    tables.approvals.c.approval_id == approval["approval_id"]))).scalar_one() == "consumed"
    runtime_db.run(scenario)
    assert len(rig.census.requests) == 3
    assert '"state": "verifying"' in _briefs(rig)[-1]
