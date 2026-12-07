"""02.24: durable dispatch also emits live pairs only after approval/admission."""
import asyncio

import httpx
import pytest

from agentogami.contracts import ApprovalStatus, ToolOutcome
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.events.deltas import DeltaChannel
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolStarted
from agentogami.kernel.runtime import Runtime
from agentogami.testing.fakes import FakeConnector
from test_cancel_writes import rows
from test_dispatch_admission import resume, write_rig
from test_runtime_approval_resume import decide


@pytest.mark.postgres
def test_cancel_between_body_return_and_outcome_commit_discards_retained_live_completion(runtime_db, monkeypatch):
    """03.13+03.19: the owner stays active after return, cancel, and actual COMMIT."""
    from agentogami.kernel.dispatch.capability import KernelToolCapability
    destination = FakeConnector("WRITE_UNSAFE")
    commit_ready = allow_commit = finalizing = allow_end = drained = None
    original_outcome = Admission.outcome
    original_cancelled = Runtime._cancelled
    original_completion = KernelToolCapability._durable_completion

    async def body(action, context):
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="body-returned-before-cancellation")

    async def outcome(admission, *args, **kwargs):
        commit_ready.set()
        await allow_commit.wait()
        await original_outcome(admission, *args, **kwargs)

    async def cancelled(runtime, step):
        finalizing.set()
        await allow_end.wait()
        await original_cancelled(runtime, step)

    async def completion(capability, *args, **kwargs):
        try:
            return await original_completion(capability, *args, **kwargs)
        finally:
            drained.set()

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    monkeypatch.setattr(Admission, "outcome", outcome)
    monkeypatch.setattr(Runtime, "_cancelled", cancelled)
    monkeypatch.setattr(KernelToolCapability, "_durable_completion", completion)

    async def go(engine):
        nonlocal commit_ready, allow_commit, finalizing, allow_end, drained
        commit_ready, allow_commit, finalizing, allow_end, drained = (asyncio.Event() for _ in range(5))
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("commit-cancel-worker", 1)
            async with rig.deltas.subscribe(run_id, follow=True) as feed:
                async def read_frames():
                    frames = []
                    async for item in feed:
                        if isinstance(item, (ToolStarted, ToolCompleted)):
                            if item.tool_call_id == "owner-check":
                                return frames
                            frames.append(item)
                reader = asyncio.create_task(read_frames())
                task = asyncio.create_task(runtime.execute(lease))
                try:
                    await asyncio.wait_for(commit_ready.wait(), 10)
                    [operation] = await rows(engine, run_id)
                    assert operation["status"] == "admitted" and destination.effect_count() == 1
                    await runtime.cancel(run_id, rig.principal())
                    await asyncio.wait_for(finalizing.wait(), 10)
                    allow_commit.set()
                    await asyncio.wait_for(drained.wait(), 10)
                    [operation] = await rows(engine, run_id)
                    assert operation["status"] == "succeeded"
                    assert operation["receipt"]["model_result"] == "body-returned-before-cancellation"
                    assert not task.done()  # active owner, not a closed channel, must fence the frame
                    rig.deltas.publish(run_id, ToolStarted("owner-check", "probe", "active"),
                                       owner=(lease.generation, lease.segment_id))
                    frames = await asyncio.wait_for(reader, 10)
                    assert [type(frame) for frame in frames] == [ToolStarted], "retained completion escaped after cancellation"
                    allow_end.set()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 10)
                    result = await runtime.result(run_id, rig.principal())
                    assert result.status.value == "cancelled" and result.unresolved_operations == ()
                    assert destination.effect_count() == 1 and len(rig.census.requests) == 1
                finally:
                    allow_commit.set()
                    allow_end.set()
                    if not reader.done():
                        reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                    if not task.done():
                        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
    runtime_db.run(go)


@pytest.mark.postgres
def test_approved_durable_body_emits_live_pair_without_changing_operation_outcome(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    assert not [call for call in rig.deltas.calls
                if call[0] == "publish" and isinstance(call[2], (ToolStarted, ToolCompleted))]
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    frames = [call[2] for call in rig.deltas.calls
              if call[0] == "publish" and isinstance(call[2], (ToolStarted, ToolCompleted))]
    assert [type(item) for item in frames] == [ToolStarted, ToolCompleted]
    assert [item.tool_call_id for item in frames] == ["toolu_0_0", "toolu_0_0"]
    assert frames[1].error is False
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded"
    assert rig.result(run_id).status.value == "completed"


@pytest.mark.postgres
@pytest.mark.parametrize("phase", ["cancel-success", "cancel-error", "uncancelled"])
def test_cancelled_write_closes_live_preview_before_runtime_finalization(runtime_db, monkeypatch, phase):
    """Keep the actual runtime owner active while the retained invocation settles."""
    from agentogami.kernel.dispatch import live
    from agentogami.kernel.dispatch.cancellation import cancellation_reader

    cancelling = phase != "uncancelled"
    destination = FakeConnector("WRITE_UNSAFE")
    contexts, late_previews = [], []
    entered = release = finalizing = allow_end = settled = None
    original_preview = live.preview_text
    original_cancelled, original_outcome = Runtime._cancelled, Admission.outcome

    def preview(value):
        if cancellation_reader()():
            late_previews.append(value)
        return original_preview(value)

    async def body(action, context):
        contexts.append(context)
        entered.set()
        await release.wait()
        assert context.cancellation_requested() is cancelling
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        if phase == "cancel-error":
            raise RuntimeError("late-error-after-cancel")
        return ToolOutcome.success(receipt=receipt, model_result="late-result-after-cancel")

    async def cancelled(runtime, step):
        finalizing.set()
        await allow_end.wait()
        await original_cancelled(runtime, step)

    async def outcome(admission, *args, **kwargs):
        if not cancelling:
            finalizing.set()
            await allow_end.wait()  # completion must remain held until this outcome COMMIT
        await original_outcome(admission, *args, **kwargs)
        settled.set()

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    prior_endings = rig.deltas.ended().count(run_id)
    monkeypatch.setattr(live, "preview_text", preview)
    monkeypatch.setattr(Runtime, "_cancelled", cancelled)
    monkeypatch.setattr(Admission, "outcome", outcome)

    async def go(engine):
        nonlocal entered, release, finalizing, allow_end, settled
        entered, release, finalizing, allow_end, settled = (asyncio.Event() for _ in range(5))
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("live-cancel-worker", 1)
            async with rig.deltas.subscribe(run_id, follow=True) as feed:
                async def read_frames():
                    frames = []
                    async for item in feed:
                        if isinstance(item, (ToolStarted, ToolCompleted)):
                            if item.tool_call_id == "owner-check":
                                return frames
                            frames.append(item)
                    return frames
                async def read_completion():
                    async for item in feed:
                        if isinstance(item, ToolCompleted):
                            return [item]
                    raise AssertionError("committed completion was not delivered")
                reader = asyncio.create_task(read_frames())
                task = asyncio.create_task(runtime.execute(lease))
                try:
                    await asyncio.wait_for(entered.wait(), 10)
                    if cancelling:
                        await runtime.cancel(run_id, rig.principal())
                        await asyncio.wait_for(finalizing.wait(), 10)
                        assert contexts[0].cancellation_requested()
                    release.set()
                    await asyncio.wait_for((settled if cancelling else finalizing).wait(), 10)
                    assert not task.done() and rig.deltas.ended().count(run_id) == prior_endings
                    # The real subscriber must receive this marker: suppression
                    # cannot be explained by an already-ended channel/owner.
                    rig.deltas.publish(run_id, ToolStarted("owner-check", "probe", "active"),
                                       owner=(lease.generation, lease.segment_id))
                    frames = await asyncio.wait_for(reader, 10)
                    [operation] = await rows(engine, run_id)
                    expected = "unknown" if phase == "cancel-error" else "succeeded"
                    assert operation["status"] == (expected if cancelling else "admitted")
                    assert destination.effect_count() == 1
                    if cancelling:
                        assert operation["receipt"]["model_result"] == (
                            "Tool outcome unavailable" if phase == "cancel-error" else "late-result-after-cancel")
                    assert [type(item) for item in frames] == [ToolStarted]
                    assert late_previews == [], "cancelled call materialized a live preview"
                    if not cancelling:
                        reader = asyncio.create_task(read_completion())
                    allow_end.set()
                    if cancelling:
                        with pytest.raises(asyncio.CancelledError):
                            await asyncio.wait_for(task, 10)
                    else:
                        await asyncio.wait_for(task, 10)
                        committed_frames = await asyncio.wait_for(reader, 10)
                        assert [type(item) for item in committed_frames] == [ToolCompleted]
                        [saved] = await rows(engine, run_id)
                        assert saved["status"] == "succeeded"
                    result = await runtime.result(run_id, rig.principal())
                    assert result.status.value == ("cancelled" if cancelling else "completed")
                    assert result.unresolved_operations == ((operation["op_id"],) if phase == "cancel-error" else ())
                    assert len(rig.census.requests) == (1 if cancelling else 2)
                finally:
                    release.set()
                    allow_end.set()
                    if not reader.done():
                        reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                    if not task.done():
                        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
    runtime_db.run(go)


def test_already_cancelled_live_call_invokes_body_without_frames_or_previews(monkeypatch):
    from types import SimpleNamespace
    from agentogami.kernel.dispatch import live
    from agentogami.kernel.dispatch.cancellation import CallCancellation, call_cancellation
    from agentogami.kernel.events.tool_progress import tool_progress_scope
    from agentogami.testing.db import run_async

    previews, invoked = [], []
    original = live.preview_text
    monkeypatch.setattr(live, "preview_text", lambda value: previews.append(value) or original(value))

    async def go():
        channel = DeltaChannel()
        owner = (1, "segment")
        channel.begin("run", owner)
        signal = CallCancellation()
        signal.admitted = True
        signal.request()
        async def body(args):
            invoked.append(args)
            return "retained-result"
        async with channel.subscribe("run") as feed:
            with call_cancellation(signal):
                async with tool_progress_scope(channel, "run", owner):
                    result = await live.live_tool_call(SimpleNamespace(tool_call_id="call", tool_name="write"),
                                                       {"text": "retained-args"}, body, 10, retain_on_cancel=True)
            channel.end("run", owner=owner)
            frames = [item async for item in feed]
        assert result == "retained-result" and invoked == [{"text": "retained-args"}]
        assert frames == [] and previews == []
    run_async(go())


def test_cancelled_live_waiter_closes_exception_frame_and_preview(monkeypatch):
    from types import SimpleNamespace
    from agentogami.kernel.dispatch import live
    from agentogami.kernel.events.tool_progress import tool_progress_scope
    from agentogami.testing.db import run_async

    cancelling, late_previews = [], []
    original = live.preview_text
    def preview(value):
        if cancelling:
            late_previews.append(value)
        return original(value)
    monkeypatch.setattr(live, "preview_text", preview)

    async def go():
        channel = DeltaChannel()
        owner = (1, "segment")
        channel.begin("run", owner)
        entered = asyncio.Event()
        async def body(args):
            entered.set()
            await asyncio.Future()
        async with channel.subscribe("run") as feed:
            async with tool_progress_scope(channel, "run", owner):
                task = asyncio.create_task(live.live_tool_call(
                    SimpleNamespace(tool_call_id="call", tool_name="read"), {"text": "args"}, body, 10))
                await asyncio.wait_for(entered.wait(), 10)
                cancelling.append(True)
                task.cancel("private-cancel-error-must-not-leak")
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
            channel.end("run", owner=owner)
            frames = [item async for item in feed]
        assert [type(item) for item in frames] == [ToolStarted, ToolCompleted]
        assert frames[1].error is True and frames[1].preview == "Tool execution aborted"
        assert frames[1].tool_call_id == frames[0].tool_call_id == "call"
        assert "private-cancel-error" not in frames[1].preview
        assert late_previews == []
    run_async(go())
