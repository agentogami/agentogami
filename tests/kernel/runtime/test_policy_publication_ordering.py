"""03.09 review regressions: publication and admission share a commit boundary."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select, text

from agentogami.contracts import ApprovalStatus, PolicySpec
from agentogami.kernel.dispatch import admission
from agentogami.kernel.policy import revisions, scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import advisory_key
from test_dispatch_admission import write_rig
from test_policy_publication import URL, host, operator
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres


async def policy_waiter(engine, rig, task):
    """Observe a real blocked advisory lock, or fail when the contender completes."""
    key = advisory_key(revisions.lock_name(rig.client_id)) & ((1 << 64) - 1)

    async def observe():
        async with engine.connect() as connection:
            while not task.done():
                waiting = (await connection.execute(text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                    "AND classid::bigint=:hi AND objid::bigint=:lo AND NOT granted)"
                ), {"hi": key >> 32, "lo": key & 0xffffffff})).scalar_one()
                if waiting:
                    return
        await task  # expose a contender failure instead of masking it
        pytest.fail("policy contender completed before the owning transaction committed")

    await asyncio.wait_for(observe(), timeout=5)


@pytest.mark.parametrize("winner", ["admission", "publication"])
def test_policy_publication_orders_against_admission_commit(runtime_db, monkeypatch, winner):
    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    order = []

    async def check(engine):
        holding, release = asyncio.Event(), asyncio.Event()
        original_read, original_append = admission.current_revision, revisions._append_revision

        async def hold_admission(uow):
            policy = await original_read(uow)
            assert policy.revision == 1

            async def before_commit():
                holding.set()
                await asyncio.wait_for(release.wait(), timeout=5)

            async def committed():
                order.append("admission_commit")

            uow.before_commit(before_commit)
            uow.after_commit(committed)
            return policy

        async def hold_publication(*args, **kwargs):
            if kwargs["author"] == "deployment-operator":
                holding.set()
                await asyncio.wait_for(release.wait(), timeout=5)
            return await original_append(*args, **kwargs)

        async with httpx.AsyncClient(transport=rig.census) as model_client:
            runtime = await rig.wired(engine, model_client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("policy-order-worker", 1)
            if winner == "admission":
                monkeypatch.setattr(admission, "current_revision", hold_admission)
            else:
                monkeypatch.setattr(revisions, "_append_revision", hold_publication)
            app, headers = host(rig, engine, operator(rig))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                async def publish():
                    reply = await client.post(URL, headers=headers, json={"controls": [{"mode": "emergency_stop"}]})
                    assert reply.status_code == 200, reply.text
                    assert reply.json()["revision"] == 2
                    order.append("publication_ack")

                owner = asyncio.create_task(runtime.execute(lease) if winner == "admission" else publish())
                contender = None
                try:
                    await asyncio.wait_for(holding.wait(), timeout=5)
                    contender = asyncio.create_task(publish() if winner == "admission" else runtime.execute(lease))
                    await policy_waiter(engine, rig, contender)
                    # Neither an uncommitted admission nor a queued one is externally admitted.
                    async with engine.connect() as connection:
                        status = (await connection.execute(select(tables.operations.c.status).where(
                            tables.operations.c.run_id == run_id))).scalar_one()
                    assert status == "awaiting_approval"
                    assert rig.probe.looked == []
                    release.set()
                    await asyncio.wait_for(asyncio.gather(owner, contender), timeout=5)
                finally:
                    release.set()
                    tasks = [task for task in (owner, contender) if task is not None]
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    runtime_db.run(check)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    attempts = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    if winner == "admission":
        assert order == ["admission_commit", "publication_ack"]
        assert operation["status"] == "succeeded" and approval["status"] == "consumed"
        assert len(reservations) == len(attempts) == len(rig.probe.looked) == 1
        assert reservations[0]["status"] == "settled"
    else:
        assert operation["status"] == "rejected" and approval["status"] == "approved"
        assert reservations == attempts == rig.probe.looked == []
        assert len([event for event in rig.events(run_id) if event["type"] == "operation.rejected"]) == 1


def test_operator_stop_uses_database_time_under_host_clock_skew(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    assert rig.execute().error is None

    async def check(engine):
        async with engine.connect() as connection:
            before = (await connection.execute(select(func.clock_timestamp()))).scalar_one()
        app, headers = host(rig, engine, operator(rig), clock=lambda: before + timedelta(hours=1))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            responses = [await client.post(URL, headers=headers, json={"controls": [{"mode": "emergency_stop"}]})
                         for _ in range(2)]
            assert [reply.status_code for reply in responses] == [200, 200]
        async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
            active = await revisions.current_revision(uow)
            after = (await uow.session.execute(select(func.clock_timestamp()))).scalar_one()
            assert active.revision == responses[0].json()["revision"] == 2
            assert before <= active.effective_at <= after
            assert responses[0].json() == responses[1].json()
        # The explicit scheduling writer still stores its caller's future time;
        # publishing immediate controls must not remove the effective-date filter.
        future = after + timedelta(hours=1)
        async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
            scheduled = await revisions.record_revision(uow, rig.client_id,
                PolicySpec.model_validate({**active.content, "controls": [{"mode": "read_only"}]}),
                author="scheduled-policy", effective_at=future)
            assert scheduled.revision == 3 and scheduled.effective_at == future
        async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
            assert (await revisions.current_revision(uow)).revision == 2

    runtime_db.run(check)
