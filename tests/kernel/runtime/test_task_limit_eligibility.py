"""04.46 review: limits cannot rewrite an ineligible or unauthorized task."""
import httpx
import pytest
from sqlalchemy import select

from agentogami.contracts import GuardViolation
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from test_task_controls import created_tasks
from test_task_starter import starter_for

pytestmark = pytest.mark.postgres


async def stored_task(engine, task_id):
    async with engine.connect() as conn:
        return dict((await conn.execute(select(tasks).where(tasks.c.task_id == task_id))).mappings().one())


def test_stopped_task_after_last_run_is_not_rewritten_by_continuation_limit(runtime_db, monkeypatch):
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            run_id = await runtime._start_task(claim)
            stopped = await starter.control(rig.principal(), task["task_id"], claim.task_revision,
                "stopped", "cancelled")
            assert (await runtime.result(run_id, rig.principal())).status.value == "cancelled"
            assert (stopped["state"], stopped["waiting_reason"]) == ("stopped", "cancelled")
            with pytest.raises(GuardViolation):
                await starter.continue_task(rig.principal(), task["task_id"], "fresh input", "after-stop")
            assert await stored_task(engine, task["task_id"]) == stopped, "exhausted continuation must preserve the stopped task and revision"
            async with engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
    runtime_db.run(scenario)


def test_stopped_task_before_first_claim_is_not_rewritten_after_deadline(runtime_db, monkeypatch):
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            _, starter = await starter_for(rig, authority, engine, client)
            stopped = await starter.control(rig.principal(), task["task_id"], task["revision"],
                "stopped", "cancelled")
            rig.clock.advance(86400)
            with pytest.raises(GuardViolation):
                await starter.claim(rig.principal(), task["task_id"])
            assert await stored_task(engine, task["task_id"]) == stopped, "expired initial claim must preserve the stopped task and revision"
            async with engine.connect() as conn:
                assert (await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all() == []
    runtime_db.run(scenario)


def test_revoked_creator_cannot_commit_a_continuation_limit_pause(runtime_db, monkeypatch):
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            await runtime.cancel(run_id, rig.principal())
            before = await stored_task(engine, task["task_id"])
            assert before["state"] == "active" and before["max_runs"] == 1
            authority.missing = True
            with pytest.raises(GuardViolation):
                await starter.continue_task(rig.principal(), task["task_id"], "fresh input", "revoked-limit")
            assert await stored_task(engine, task["task_id"]) == before, "revoked creator must not commit a limits state change"
    runtime_db.run(scenario)
