"""03.13/7.7: cancellation preserves destination evidence, never promises rollback."""
from __future__ import annotations

import asyncio
import threading

import httpx
import pytest
from sqlalchemy import select, text

from agentogami.contracts import ApprovalStatus, StateUnavailable, ToolOutcome
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.dispatch.ask_unit import FencedApproval
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.runtime import Runtime
from agentogami.testing.fakes import FakeConnector
from execute_harness import committed
from test_dispatch_admission import write_rig
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres


async def rows(engine, run_id):
    return await committed(engine, "SELECT * FROM operations WHERE run_id=:r ORDER BY tool_call_id", {"r": run_id})


@pytest.mark.parametrize("phase", ["paused", "running_pending", "async_write", "async_uncertain", "async_lost_ack"])
def test_cancel_rejects_pending_and_commits_in_flight_outcomes(runtime_db, monkeypatch, phase):
    writing = phase.startswith("async")
    destination = FakeConnector("WRITE_UNSAFE")
    entered = release = None
    contexts = []
    citation_errors = []

    async def body(action, context):
        contexts.append(context)
        entered.set()
        await release.wait()
        if phase == "async_write":
            try:
                await context.cite("after-cancel", "must not emit")
            except BaseException as error:
                citation_errors.append(type(error).__name__)
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        if phase == "async_uncertain":
            raise TimeoutError("destination committed; reply lost")
        return ToolOutcome.success(receipt=receipt, model_result="late-written")

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    original_ask = FencedApproval.request
    original_outcome = Admission.outcome
    original_exit = SqlUnitOfWork.__aexit__
    settled = allow_end = None
    original_cancelled = Runtime._cancelled

    async def cancelled(service, step):
        if phase == "running_pending":
            await allow_end.wait()  # isolate cancel's commit from worker finalization
        await original_cancelled(service, step)

    async def ask(service, *args, **kwargs):
        approval = await original_ask(service, *args, **kwargs)
        if phase == "running_pending":
            entered.set()
            await release.wait()
        return approval

    async def outcome(service, *args, **kwargs):
        try:
            await original_outcome(service, *args, **kwargs)
        finally:
            settled.set()

    async def exit_unit(uow, kind, error, tb):
        receipt = None
        if phase == "async_lost_ack" and kind is None:
            receipt = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id, tables.operations.c.status == "succeeded"))).first()
        result = await original_exit(uow, kind, error, tb)
        if receipt:
            raise StateUnavailable(commit_unknown=True)
        return result

    monkeypatch.setattr(FencedApproval, "request", ask)
    monkeypatch.setattr(Admission, "outcome", outcome)
    monkeypatch.setattr(Runtime, "_cancelled", cancelled)
    if phase != "running_pending":
        first = rig.execute()
        assert first.error is None
        run_id = first.lease.run_id
        if writing:
            decide(rig, run_id, ApprovalStatus.APPROVED)

    async def go(engine):
        nonlocal entered, release, settled, allow_end
        entered, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        allow_end = asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            target = run_id if phase != "running_pending" else await runtime.start(
                rig.principal(), rig.session_id, "hello", "pending-cancel")
            task = None
            if phase != "paused":
                if writing:
                    await runtime.resume(target, rig.principal())
                [lease] = await runtime.claim("cancel-worker", 1)
                task = asyncio.create_task(runtime.execute(lease))
                await asyncio.wait_for(entered.wait(), 10)
            try:
                await runtime.cancel(target, rig.principal())
                # Inspect before worker finalization: cancel itself closes pending work.
                current = await rows(engine, target)
                if not writing:
                    assert current[0]["status"] == "rejected"
                    approvals = await committed(engine, "SELECT status FROM approvals WHERE run_id=:r", {"r": target})
                    assert [a["status"] for a in approvals] == ["superseded"]
                if task is not None:
                    allow_end.set()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 10)
                result = await runtime.result(target, rig.principal())
                assert result.status.value == "cancelled"
                assert result.pending_approvals == ()
                assert result.unresolved_operations == ((current[0]["op_id"],) if writing else ())
                before = await committed(engine, "SELECT count(*) AS n FROM outbox_events WHERE run_id=:r", {"r": target})
                await runtime.cancel(target, rig.principal())
                assert await committed(engine, "SELECT count(*) AS n FROM outbox_events WHERE run_id=:r", {"r": target}) == before
                if writing:
                    assert contexts[0].cancellation_requested() is True
                    assert current[0]["status"] == "admitted"
                    assert destination.effect_count() == 0
                    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", exit_unit)
                    release.set()
                    await asyncio.wait_for(settled.wait(), 10)
                    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", original_exit)
                    [saved] = await rows(engine, target)
                    unknown = phase == "async_uncertain"
                    assert saved["status"] == ("unknown" if unknown else "succeeded")
                    assert saved["receipt"]["model_result"] == ("Tool outcome unavailable" if unknown else "late-written")
                    assert (await runtime.result(target, rig.principal())).unresolved_operations == ((saved["op_id"],) if unknown else ())
                    [reservation] = await committed(engine, "SELECT status, held FROM reservations WHERE run_id=:r AND purpose='tool'", {"r": target})
                    assert reservation["held"] == (19 if unknown else 0)
                    assert destination.effect_count() == 1
                    if phase == "async_write":
                        assert citation_errors == ["GuardViolation"]
                        assert not await committed(engine, "SELECT * FROM outbox_events WHERE run_id=:r AND type='citation.emitted'", {"r": target})
                assert len(rig.census.requests) == 1
            finally:
                allow_end.set()
                release.set()
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    runtime_db.run(go)


def test_cancel_from_needs_reconciliation_keeps_resource_blocked(runtime_db, monkeypatch):
    from test_dispatch_admission import resume
    destination = FakeConnector("WRITE_UNSAFE")
    async def body(action, context):
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        raise TimeoutError("effect landed, receipt unavailable")
    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown"
    assert rig.result(run_id).status.value == "needs_reconciliation"
    async def go(engine):
        from test_operator_resolution import queue
        from sqlalchemy import insert
        from sqlalchemy.exc import IntegrityError
        actor = rig.principal().model_copy(update={"subject_id": "operator", "scopes": frozenset({"operator"})})
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.cancel(run_id, rig.principal())
        assert [op.op_id for op in await queue(engine, rig, actor).list_unknown(actor)] == [operation["op_id"]]
        # Exercise the durable resource exclusion, rather than infer it from
        # the unchanged unknown row. Cancellation cannot release this fence.
        clone = {**operation, "op_id": operation["op_id"] + "-blocked", "tool_call_id": "other-call", "status": "admitted"}
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(insert(tables.operations).values(**clone))
            finally:
                await transaction.rollback()
    runtime_db.run(go)
    result = rig.result(run_id)  # reconstructed runtime, not a transient list
    assert result.status.value == "cancelled"
    assert result.unresolved_operations == (operation["op_id"],)
    assert runtime_db.rows("operations", "run_id=:r", {"r": run_id}) == [operation]
    assert destination.effect_count() == 1
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert reservation["status"] == "held" and reservation["held"] == 19


def test_stop_and_switch_waits_for_terminal_event(runtime_db, monkeypatch):
    """T05.32b native half: Stop acknowledgement is not the worker's terminal commit.

    The browser half checks the profile remains unchanged across this interval.
    Reuse the real admitted-tool cancellation/outcome path from 03.13; only the
    finalization gate is held so the ordering is deterministic, without sleeps.
    """
    destination = FakeConnector("WRITE_UNSAFE")
    entered = release_tool = finalizing = release_terminal = outcome_saved = None

    async def body(action, context):
        entered.set()
        await release_tool.wait()
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="late tool result")

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    real_cancelled, real_outcome = Runtime._cancelled, Admission.outcome

    async def cancelled(runtime, step):
        finalizing.set()
        await release_terminal.wait()
        await real_cancelled(runtime, step)

    async def outcome(service, *args, **kwargs):
        await real_outcome(service, *args, **kwargs)
        outcome_saved.set()

    monkeypatch.setattr(Runtime, "_cancelled", cancelled)
    monkeypatch.setattr(Admission, "outcome", outcome)

    async def go(engine):
        nonlocal entered, release_tool, finalizing, release_terminal, outcome_saved
        entered, release_tool, finalizing, release_terminal, outcome_saved = [asyncio.Event() for _ in range(5)]
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("stop-switch-worker", 1)
            task = asyncio.create_task(runtime.execute(lease))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await runtime.cancel(run_id, rig.principal())
                await asyncio.wait_for(finalizing.wait(), 10)
                assert (await runtime.result(run_id, rig.principal())).status.value == "running"
                events = await committed(engine, "SELECT type FROM outbox_events WHERE run_id=:r", {"r": run_id})
                assert any(row["type"] == "run.cancel_requested" for row in events)
                assert not any(row["type"] == "run.cancelled" for row in events)
                assert destination.effect_count() == 0
                release_terminal.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
                result = await runtime.result(run_id, rig.principal())
                assert result.status.value == "cancelled" and len(result.unresolved_operations) == 1
                release_tool.set()
                await asyncio.wait_for(outcome_saved.wait(), 10)
                assert (await runtime.result(run_id, rig.principal())).unresolved_operations == ()
                assert destination.effect_count() == 1 and len(rig.census.requests) == 1
            finally:
                release_terminal.set(); release_tool.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    runtime_db.run(go)


def test_p2_cancel_during_sync_write_records_late_effect(runtime_db, monkeypatch):
    """Logical 0.3s/1.0s ordering uses barriers, not a timing-dependent sleep.

    The `legacy_sync` case (a legacy sync `@tool` body the 02.72 adapter ran in a thread) retired in 05.74 with the
    adapter: a native body is an `async def` (`native.tool` refuses any other), so a sync worker is reachable only the
    way this test already reaches it, `asyncio.to_thread` inside a native body."""
    destination = FakeConnector("WRITE_UNSAFE")
    started, release = threading.Event(), threading.Event()
    contexts, effects = [], []
    deadlines = []
    entered = finished = None
    loop = None

    def worker(context):
        contexts.append(context)
        started.set()
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(15), "test failed to release worker"
        assert context.cancellation_requested(), "thread must see its own cooperative signal"
        effects.append("external-write")
        return "late-thread-result"

    async def body(action, context):
        result = await asyncio.to_thread(worker, context)
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result=result)

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, calls=2)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = Admission.outcome

    async def outcome(service, *args, **kwargs):
        await original(service, *args, **kwargs)
        finished.set()
    monkeypatch.setattr(Admission, "outcome", outcome)

    async def go(engine):
        nonlocal loop, entered, finished
        loop = asyncio.get_running_loop()
        real_timer = loop.call_later
        def timer(delay, callback, *args, **kwargs):
            if callback.__qualname__ == "run_bounded.<locals>._mark_expired":
                deadlines.append(callback)
            return real_timer(delay, callback, *args, **kwargs)
        monkeypatch.setattr(loop, "call_later", timer)
        entered, finished = asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("thread-worker", 1)
            task = asyncio.create_task(runtime.execute(lease))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await runtime.cancel(run_id, rig.principal())
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
                [active] = [row for row in await rows(engine, run_id) if row["status"] == "admitted"]
                result = await runtime.result(run_id, rig.principal())
                assert result.status.value == "cancelled"
                assert result.unresolved_operations == (active["op_id"],)
                assert effects == [] and contexts[0].cancellation_requested()
                # Fire the real invocation's wait deadline deterministically. A
                # cancelled run already returned; its thread's result must survive.
                assert deadlines
                deadlines[-1]()
                assert next(row for row in await rows(engine, run_id) if row["op_id"] == active["op_id"])["status"] == "admitted"
                release.set()
                await asyncio.wait_for(finished.wait(), 10)
                saved = await rows(engine, run_id)
                assert sorted(row["status"] for row in saved) == ["rejected", "succeeded"]
                assert next(row for row in saved if row["status"] == "succeeded")["receipt"]["model_result"] == "late-thread-result"
                assert effects == ["external-write"]
                assert destination.effect_count() == 1
                assert (await runtime.result(run_id, rig.principal())).unresolved_operations == ()
                assert len(rig.census.requests) == 1
                attempts = await committed(engine, "SELECT * FROM outbox_events WHERE run_id=:r AND type='operation.attempt'", {"r": run_id})
                assert len(attempts) == 1
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    runtime_db.run(go)


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_cancel_transaction_closes_running_pending_atomically(runtime_db, monkeypatch, fault):
    rig, _ = write_rig(runtime_db, monkeypatch)
    original_ask, original_end = FencedApproval.request, SqlUnitOfWork.__aexit__
    entered = release = None
    faults = []

    async def ask(service, *args, **kwargs):
        answer = await original_ask(service, *args, **kwargs)
        entered.set()
        await release.wait()
        return answer

    async def end(uow, kind, error, tb):
        cancelling = False
        if kind is None and not faults:
            cancelling = bool((await uow.session.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.run_id == run_id, tables.runs.c.cancel_requested.is_(True)))).first())
        if cancelling:
            [op] = (await uow.session.execute(select(tables.operations.c.status).where(
                tables.operations.c.run_id == run_id))).all()
            [approval] = (await uow.session.execute(select(tables.approvals.c.status).where(
                tables.approvals.c.run_id == run_id))).all()
            assert op.status == "rejected" and approval.status == "superseded"
            faults.append(fault)
            if fault == "rollback":
                failure = RuntimeError("injected cancel rollback")
                await original_end(uow, type(failure), failure, failure.__traceback__)
                raise failure
        result = await original_end(uow, kind, error, tb)
        if cancelling:
            raise StateUnavailable(commit_unknown=True)
        return result

    async def go(engine):
        nonlocal entered, release, run_id
        entered, release = asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            run_id = await runtime.start(rig.principal(), rig.session_id, "hello", "cancel-atomic")
            [lease] = await runtime.claim("cancel-atomic-worker", 1)
            monkeypatch.setattr(FencedApproval, "request", ask)
            task = asyncio.create_task(runtime.execute(lease))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
                with pytest.raises(RuntimeError if fault == "rollback" else StateUnavailable):
                    await runtime.cancel(run_id, rig.principal())
                snapshot = await committed(engine,
                    "SELECT cancel_requested, status FROM runs WHERE run_id=:r", {"r": run_id})
                assert snapshot[0]["status"] == "running"
                assert snapshot[0]["cancel_requested"] is (fault == "lost_ack")
                assert (await rows(engine, run_id))[0]["status"] == ("rejected" if fault == "lost_ack" else "awaiting_approval")
                assert not task.done()  # no local signal before an acknowledged commit
                await runtime.cancel(run_id, rig.principal())
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
                assert (await runtime.result(run_id, rig.principal())).pending_approvals == ()
                events = await committed(engine, "SELECT * FROM outbox_events WHERE run_id=:r AND type='run.cancel_requested'", {"r": run_id})
                assert len(events) == 1 and faults == [fault]
                assert not rig.probe.looked and len(rig.census.requests) == 1
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    run_id = None
    runtime_db.run(go)


def test_cancel_after_admission_commit_before_ack_keeps_unresolved_intent(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = SqlUnitOfWork.__aexit__
    committed_intent = release = stopped = None
    intercepted = []

    async def end(uow, kind, error, tb):
        intent = None
        if kind is None and not intercepted:
            intent = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id, tables.operations.c.status == "admitted"))).first()
        result = await original(uow, kind, error, tb)
        if intent:
            intercepted.append(intent.op_id)
            committed_intent.set()  # real COMMIT; caller has not received permission
            try:
                await release.wait()
            finally:
                stopped.set()
        return result

    async def go(engine):
        nonlocal committed_intent, release, stopped
        committed_intent, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("commit-ack-worker", 1)
            monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
            task = asyncio.create_task(runtime.execute(lease))
            try:
                await asyncio.wait_for(committed_intent.wait(), 10)
                await runtime.cancel(run_id, rig.principal())
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
                await asyncio.wait_for(stopped.wait(), 10)
                assert (await rows(engine, run_id))[0]["status"] == "admitted"
                result = await runtime.result(run_id, rig.principal())
                assert result.status.value == "cancelled" and result.unresolved_operations == tuple(intercepted)
                approval = await committed(engine, "SELECT status FROM approvals WHERE run_id=:r", {"r": run_id})
                holds = await committed(engine, "SELECT status, held FROM reservations WHERE run_id=:r AND purpose='tool'", {"r": run_id})
                assert approval[0]["status"] == "consumed"
                assert holds == [{"status": "held", "held": 19}]
                assert not rig.probe.looked and len(rig.census.requests) == 1
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    runtime_db.run(go)


@pytest.mark.parametrize("first", ["admission", "cancel"])
def test_write_admission_and_cancel_serialize_on_the_same_run_lock(runtime_db, monkeypatch, first):
    from agentogami.kernel.dispatch import admission as admission_module
    from runtime_harness import wait_until_one_waits_on_a_lock
    destination = FakeConnector("WRITE_UNSAFE")
    entered = release = admission_ready = admission_go = receipt_done = None
    invocations = []

    async def body(action, context):
        invocations.append(action.prepared.op_id)
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="raced-write")
    rig, _ = write_rig(runtime_db, monkeypatch, body=body)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    tag = "cancel-race-" + run_id
    real_enter, real_transaction = SqlUnitOfWork.__aenter__, Admission._transaction
    real_frontier, real_outcome = admission_module.check_frontier, Admission.outcome

    async def enter(uow):
        result = await real_enter(uow)
        await uow.session.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
        return result

    async def transaction(service, *args):
        admission_ready.set()
        await admission_go.wait()
        return await real_transaction(service, *args)

    async def frontier(*args):
        result = await real_frontier(*args)
        if first == "admission":
            entered.set()  # admission owns the real PG run lock
            await release.wait()
        return result

    async def outcome(service, *args, **kwargs):
        try:
            return await real_outcome(service, *args, **kwargs)
        finally:
            receipt_done.set()

    async def go(engine):
        nonlocal entered, release, admission_ready, admission_go, receipt_done
        entered, release = asyncio.Event(), asyncio.Event()
        admission_ready, admission_go, receipt_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("race-worker", 1)
            original_emit = runtime._emit
            def emit(uow, draft):
                original_emit(uow, draft)
                if first == "cancel" and draft.type.value == "run.cancel_requested":
                    async def hold():
                        entered.set()  # cancel owns the real PG run lock
                        await release.wait()
                    uow.before_commit(hold)
            runtime._emit = emit
            monkeypatch.setattr(SqlUnitOfWork, "__aenter__", enter)
            monkeypatch.setattr(Admission, "_transaction", transaction)
            monkeypatch.setattr(admission_module, "check_frontier", frontier)
            monkeypatch.setattr(Admission, "outcome", outcome)
            execution = asyncio.create_task(runtime.execute(lease))
            cancellation = None
            try:
                await asyncio.wait_for(admission_ready.wait(), 10)
                if first == "admission":
                    admission_go.set()
                    await asyncio.wait_for(entered.wait(), 10)
                    cancellation = asyncio.create_task(runtime.cancel(run_id, rig.principal()))
                else:
                    cancellation = asyncio.create_task(runtime.cancel(run_id, rig.principal()))
                    await asyncio.wait_for(entered.wait(), 10)
                    admission_go.set()
                await wait_until_one_waits_on_a_lock(engine, tag)
                release.set()
                await asyncio.wait_for(cancellation, 10)
                await asyncio.gather(execution, return_exceptions=True)
                if invocations:
                    await asyncio.wait_for(receipt_done.wait(), 10)
                [operation] = await rows(engine, run_id)
                events = await committed(engine,
                    "SELECT type, seq FROM outbox_events WHERE run_id=:r AND type IN ('operation.admitted','run.cancel_requested') ORDER BY seq", {"r": run_id})
                assert [e["type"] for e in events] == (["operation.admitted", "run.cancel_requested"] if first == "admission" else ["run.cancel_requested"])
                if first == "cancel":
                    assert operation["status"] == "rejected" and destination.effect_count() == 0
                else:
                    # ACK may lose to cancel even when the transaction won. Durable
                    # intent survives either way; it never authorizes a blind resend.
                    assert operation["status"] == ("succeeded" if invocations else "admitted")
                    assert destination.effect_count() == len(invocations) <= 1
                result = await runtime.result(run_id, rig.principal())
                assert result.status.value == "cancelled"
                assert result.unresolved_operations == ((operation["op_id"],) if operation["status"] == "admitted" else ())
                assert len(rig.census.requests) == 1
            finally:
                release.set()
                admission_go.set()
                for task in (execution, cancellation):
                    if task is not None and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
    runtime_db.run(go)
