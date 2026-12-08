"""03.05 F1: decisions after ASK commit cannot race away the durable continuation."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from pydantic_ai.messages import ToolReturnPart
from sqlalchemy import delete, select, update

from agentogami.contracts import ApprovalStatus, GuardViolation, StateUnavailable
from agentogami.kernel.dispatch.ask_unit import FencedApproval
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.approval_rows import set_approval_status
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from runtime_harness import RuntimeDb
from execute_harness import LOOK, Call, Rig, Turn
from test_runtime_ask import asking_rig

pytestmark = pytest.mark.postgres
NOTE = "Use the staging account."


async def decide_one(engine, rig, runtime, run_id, approval, status=ApprovalStatus.DENIED, *, notify=True):
    scope = scope_of(rig.principal())
    async with SqlUnitOfWorkFactory(engine)(scope) as uow:
        # The policy service's lock order: run, then its approval's sole writer.
        await uow.session.execute(select(tables.runs.c.run_id).where(
            tables.runs.c.run_id == run_id,
        ).with_for_update())
        changed = await set_approval_status(
            uow, approval.approval_id, expected_revision=approval.revision,
            status=status, decided_by=approval.reviewers.subject_id or "reviewer", note=NOTE, decided_at=rig.clock(),
        )
        assert changed is not None
    if notify:
        await runtime.approvals_decided(run_id, scope)


@pytest.mark.parametrize("order", ["before-wait", "after-wait"])
def test_ask_decision_and_wait_finalization_keep_one_durable_continuation(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, order: str,
) -> None:
    rig = asking_rig(runtime_db)
    real_request = FencedApproval.request
    approvals = []

    async def go(engine):
        entered, release = asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)

            async def request(writer, *args, **kwargs):
                approval = await real_request(writer, *args, **kwargs)
                approvals.append(approval)
                entered.set()  # original request has committed, ApprovalRequired has not been raised
                await asyncio.wait_for(release.wait(), 10)
                return approval

            monkeypatch.setattr(FencedApproval, "request", request)
            run_id = await runtime.start(rig.principal(), rig.session_id, "hello", "early-decision")
            [initial] = await runtime.claim("first", 1)
            task = asyncio.create_task(runtime.execute(initial))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                if order == "before-wait":
                    await decide_one(engine, rig, runtime, run_id, approvals[0])
                    async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
                        running = await uow.runs.get(run_id)
                        assert running.status.value == "running" and running.resume_requested is False
                    assert await runtime.claim("too-early", 1) == []
                release.set()
                await asyncio.wait_for(task, 10)
                if order == "after-wait":
                    await decide_one(engine, rig, runtime, run_id, approvals[0])
                async with engine.connect() as connection:
                    row = (await connection.execute(select(tables.runs).where(
                        tables.runs.c.run_id == run_id,
                    ))).mappings().one()
                assert row["status"] == "waiting_approval"
                assert row["resume_requested"] is True
                assert row["lease_owner"] is None and row["active_since"] is None
                assert len(rig.census.requests) == 1 and rig.probe.looked == []
                await runtime.approvals_decided(run_id, scope_of(rig.principal()))
                groups = await asyncio.gather(runtime.claim("second", 1), runtime.claim("competitor", 1))
                [lease] = [lease for group in groups for lease in group]
                assert lease.generation == initial.generation + 1 and lease.segment_id != initial.segment_id
                await runtime.execute(lease)
                await runtime.approvals_decided(run_id, scope_of(rig.principal()))
                assert await runtime.claim("duplicate", 1) == []
                return run_id
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    run_id = runtime_db.run(go)
    assert rig.result(run_id).status.value == "completed"
    returns = [part for message in rig.stored(run_id) for part in message.parts if isinstance(part, ToolReturnPart)]
    assert [(part.tool_call_id, part.content) for part in returns] == [("toolu_0_0", NOTE)]
    assert len(rig.census.requests) == 2 and rig.probe.looked == []
    assert len(runtime_db.segments(run_id)) == 2
    assert len([event for event in rig.events(run_id) if event["type"] == "run.resume_requested"]) == 1


def test_partial_early_decision_waits_for_last_bound_frontier_call(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = asking_rig(runtime_db, calls=3)
    real_request = FencedApproval.request
    approvals = []

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)

            async def early(writer, deps, prepared, *args, **kwargs):
                approval = await real_request(writer, deps, prepared, *args, **kwargs)
                if prepared.args["key"] == "0":
                    await decide_one(engine, rig, runtime, deps.identity.run_id, approval)
                else:
                    approvals.append(approval)
                return approval

            monkeypatch.setattr(FencedApproval, "request", early)
            outcome = await rig.start_and_execute(runtime)
            assert outcome.error is None
            run_id = outcome.lease.run_id
            async with engine.connect() as connection:
                row = (await connection.execute(select(tables.runs).where(
                    tables.runs.c.run_id == run_id,
                ))).mappings().one()
            assert row["status"] == "waiting_approval" and row["resume_requested"] is False
            assert await runtime.claim("premature", 1) == []
            assert len(approvals) == 2
            await decide_one(engine, rig, runtime, run_id, approvals[0], notify=False)
            assert await runtime.claim("still-pending", 1) == []
            await decide_one(engine, rig, runtime, run_id, approvals[1])
            groups = await asyncio.gather(runtime.claim("winner", 1), runtime.claim("loser", 1))
            [lease] = [lease for group in groups for lease in group]
            await runtime.execute(lease)
            assert await runtime.claim("duplicate", 1) == []
            return run_id

    run_id = runtime_db.run(go)
    assert rig.result(run_id).status.value == "completed"
    returns = [part for message in rig.stored(run_id) for part in message.parts if isinstance(part, ToolReturnPart)]
    assert sorted((part.tool_call_id, part.content) for part in returns) == [
        (f"toolu_0_{index}", NOTE) for index in range(3)
    ]
    assert len(rig.census.requests) == 2 and rig.probe.looked == []
    assert len(runtime_db.segments(run_id)) == 2


def test_early_approval_still_enters_dispatch_without_write_admission(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = asking_rig(runtime_db)
    real_request = FencedApproval.request

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)

            async def early(writer, deps, *args, **kwargs):
                approval = await real_request(writer, deps, *args, **kwargs)
                await decide_one(engine, rig, runtime, deps.identity.run_id, approval, ApprovalStatus.APPROVED)
                return approval

            monkeypatch.setattr(FencedApproval, "request", early)
            outcome = await rig.start_and_execute(runtime)
            assert outcome.error is None
            [lease] = await runtime.claim("continuation", 1)
            # A real current-authority provider is required at 03.06 admission;
            # an early durable approval alone cannot authorize this reduced rig.
            await runtime.execute(lease)
            return outcome.lease.run_id

    run_id = runtime_db.run(go)
    assert rig.probe.looked == [] and len(rig.census.requests) == 2
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "rejected" and "currently authorized" in operation["reason"]
    assert len(runtime_db.segments(run_id)) == 2


@pytest.mark.parametrize("point", ["rollback", "lost-ack"])
def test_early_decision_wait_and_resume_marker_share_finalization_transaction(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, point: str,
) -> None:
    rig = asking_rig(runtime_db)
    real_request = FencedApproval.request
    reached = []

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)

            async def early(writer, deps, *args, **kwargs):
                approval = await real_request(writer, deps, *args, **kwargs)
                await decide_one(engine, rig, runtime, deps.identity.run_id, approval)
                return approval

            def fault(uow, event):
                rig.emit(uow, event)
                if event.type.value != "run.resume_requested":
                    return
                if point == "rollback":
                    async def fail():
                        reached.append(point)
                        raise StateUnavailable(commit_unknown=False)
                    uow.before_commit(fail)
                else:
                    commit = uow.session.commit

                    async def lost_ack():
                        await commit()
                        reached.append(point)
                        raise OSError("lost finalization acknowledgement")
                    uow.session.commit = lost_ack

            monkeypatch.setattr(FencedApproval, "request", early)
            runtime._emit = fault
            outcome = await rig.start_and_execute(runtime)
            assert isinstance(outcome.error, StateUnavailable)
            assert outcome.error.commit_unknown is (point == "lost-ack")
            return outcome.lease.run_id

    run_id = runtime_db.run(go)
    assert reached == [point]
    row = runtime_db.run_row(run_id)
    [segment] = runtime_db.segments(run_id)
    assert row["status"] == ("running" if point == "rollback" else "waiting_approval")
    assert row["resume_requested"] is (point == "lost-ack")
    assert (segment["ended_at"] is not None) is (point == "lost-ack")
    assert segment["end_reason"] == (None if point == "rollback" else "waiting_approval")
    assert len([event for event in rig.events(run_id) if event["type"] == "run.resume_requested"]) == (point == "lost-ack")
    assert len(rig.census.requests) == 1 and rig.probe.looked == []


@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.parametrize("attack", ["missing", "digest"])
def test_wait_finalization_rejects_unbound_pending_and_resolved_requests(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, resolved: bool, attack: str,
) -> None:
    rig = asking_rig(runtime_db)
    real_request = FencedApproval.request

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)

            async def corrupt(writer, deps, *args, **kwargs):
                approval = await real_request(writer, deps, *args, **kwargs)
                if resolved:
                    await decide_one(engine, rig, runtime, deps.identity.run_id, approval)
                async with engine.begin() as connection:
                    condition = tables.approvals.c.approval_id == approval.approval_id
                    await connection.execute(delete(tables.approvals).where(condition) if attack == "missing"
                                             else update(tables.approvals).where(condition).values(digest="0" * 64))
                return approval

            monkeypatch.setattr(FencedApproval, "request", corrupt)
            outcome = await rig.start_and_execute(runtime)
            assert outcome.error is None
            assert await runtime.claim("must-not-continue", 1) == []
            return outcome.lease.run_id

    run_id = runtime_db.run(go)
    row = runtime_db.run_row(run_id)
    assert row["status"] == "failed" and row["resume_requested"] is False
    assert [event["payload"]["error"] for event in rig.events(run_id) if event["type"] == "run.failed"] == ["pending_calls"]
    assert len(rig.census.requests) == 1 and rig.probe.looked == []


def test_early_no_progress_denial_keeps_the_terminal_limit(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "same"}),))] * 5)
    real_request = FencedApproval.request

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)

            async def early(writer, deps, *args, **kwargs):
                approval = await real_request(writer, deps, *args, **kwargs)
                await decide_one(engine, rig, runtime, deps.identity.run_id, approval)
                return approval

            monkeypatch.setattr(FencedApproval, "request", early)
            outcome = await rig.start_and_execute(runtime)
            assert outcome.error is None
            [lease] = await runtime.claim("continuation", 1)
            await runtime.execute(lease)
            return outcome.lease.run_id

    run_id = runtime_db.run(go)
    result = rig.result(run_id)
    assert result.status.value == "limit_reached" and result.limit_reason.value == "no_progress"
    assert len(rig.census.requests) == 5 and len(rig.probe.looked) == 4
    assert [part.content for message in rig.stored(run_id) for part in message.parts
            if isinstance(part, ToolReturnPart)].count(NOTE) == 1


@pytest.mark.parametrize("stop", ["cancel", "deadline", "active_time"])
def test_early_decision_continuation_cannot_cross_a_durable_stop(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, stop: str,
) -> None:
    rig = asking_rig(runtime_db)
    rig.deadline = rig.clock() + timedelta(seconds=5)
    real_request = FencedApproval.request

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            other = await rig.wired(engine, client)

            async def early(writer, deps, *args, **kwargs):
                approval = await real_request(writer, deps, *args, **kwargs)
                await decide_one(engine, rig, runtime, deps.identity.run_id, approval)
                if stop == "cancel":
                    await other.cancel(deps.identity.run_id, rig.principal())
                elif stop == "deadline":
                    rig.clock.advance(6)  # still inside the worker's 30-second lease
                else:
                    async with engine.begin() as connection:
                        await connection.execute(update(tables.runs).where(
                            tables.runs.c.run_id == deps.identity.run_id,
                        ).values(active_time_s=rig.limits.active_time_s))
                return approval

            monkeypatch.setattr(FencedApproval, "request", early)
            outcome = await rig.start_and_execute(runtime)
            assert outcome.error is None
            if stop == "cancel":
                assert await runtime.claim("must-not-continue", 1) == []
            else:
                [lease] = await runtime.claim("continuation", 1)
                await runtime.execute(lease)
            return outcome.lease.run_id

    run_id = runtime_db.run(go)
    result = rig.result(run_id)
    assert result.status.value == ("cancelled" if stop == "cancel" else "limit_reached")
    if stop == "cancel":
        assert runtime_db.run_row(run_id)["resume_requested"] is False
        assert not [event for event in rig.events(run_id) if event["type"] == "run.resume_requested"]
    else:
        assert result.limit_reason.value == stop
    assert len(rig.census.requests) == 1 and rig.probe.looked == []
