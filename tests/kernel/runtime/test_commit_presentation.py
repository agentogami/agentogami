"""03.19 / reference-1: SDK and live observers cross only the outcome COMMIT fence."""
import asyncio
import json

import httpx

import pytest
from sqlalchemy import select

from agentogami.contracts import ApprovalStatus, StateUnavailable, ToolOutcome
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolStarted
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.testing.fakes import FakeConnector
from execute_harness import committed
from test_dispatch_admission import write_rig
from test_runtime_approval_resume import decide
from runtime_harness import recover_by_hand

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("commit", ["acknowledged", "rollback", "lost_ack", "lost_ack_busy", "lost_ack_busy_late"])
def test_acme_result_not_shown_before_outcome_commits(runtime_db, monkeypatch, commit):
    """`lost_ack_busy`: the recovered run only
    replays the stored result (`Admission.replay_authorized`, design 7.5), and its unit meets a held policy lock
    (bounded): the refusal wrote nothing, so the unit runs again after a backoff and the stored result is
    shown, never a run failed by the raw store error. Plant: no retry.

    `lost_ack_busy_late` (re-look M-5): a backoff that would reach the run's time left is not slept: the replay
    stops at once with `StateUnavailable(commit_unknown=False)` (the run is interrupted and recovered), the stored
    result unshown. Plant: the replay sleeps its whole backoff whatever the time left."""
    destination = FakeConnector("WRITE_UNSAFE")
    marker = "b5-private-destination-result"

    async def body(action, context):
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result=marker)

    rig, _ = write_rig(runtime_db, monkeypatch, body=body)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = SqlUnitOfWork.__aexit__
    barriers = []
    viewed = []
    generations = []

    async def inspect_pending():
        rows = await committed(rig.probe.engine,
            "SELECT status FROM operations WHERE run_id=:r", {"r": run_id})
        assert rows == [{"status": "admitted"}]
        events = await committed(rig.probe.engine,
            "SELECT type FROM outbox_events WHERE run_id=:r AND type='operation.outcome'", {"r": run_id})
        assert events == []
        messages = await committed(rig.probe.engine,
            "SELECT payload FROM messages WHERE run_id=:r", {"r": run_id})
        assert marker not in json.dumps(messages)
        assert len(rig.census.requests) == 1
        frames = [entry[2] for entry in rig.deltas.calls if entry[0] == "publish"]
        assert any(isinstance(item, ToolStarted) for item in frames)
        assert not any(isinstance(item, ToolCompleted) for item in frames), "write preview escaped before outcome COMMIT"

    async def end(uow, kind, error, tb):
        found = None
        if kind is None and not barriers:
            found = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id, tables.operations.c.status == "succeeded"))).first()
        if found:
            barriers.append(found[0])
            try:
                await asyncio.wait_for(inspect_pending(), timeout=5)
            except BaseException as failure:
                await original(uow, type(failure), failure, failure.__traceback__)
                raise
            if commit == "rollback":
                failure = StateUnavailable(commit_unknown=False)
                await original(uow, type(failure), failure, failure.__traceback__)
                raise failure
        result = await original(uow, kind, error, tb)
        if found and commit in ("lost_ack", "lost_ack_busy", "lost_ack_busy_late"):
            raise StateUnavailable(commit_unknown=True)
        return result

    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
    async def execute(engine, *, recover=False):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if recover:
                await recover_by_hand(engine, run_id, generations[-1])
            else:
                await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("b5-stream-observer", 1)
            generations.append(lease.generation)
            async with rig.deltas.subscribe(run_id) as feed:
                async def watch():
                    async for frame in feed:
                        viewed.append(frame)
                watcher = asyncio.create_task(watch())
                try:
                    await runtime.execute(lease)
                finally:
                    # Runtime ends/abandons the segment on both success and fault.
                    await asyncio.wait_for(watcher, timeout=5)

    if commit == "acknowledged":
        runtime_db.run(execute)
    else:
        with pytest.raises(StateUnavailable):
            runtime_db.run(execute)
    assert len(barriers) == 1 and destination.effect_count() == 1
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == ("admitted" if commit == "rollback" else "succeeded")
    completions = [entry[2] for entry in rig.deltas.calls
                   if entry[0] == "publish" and isinstance(entry[2], ToolCompleted)]
    if commit == "acknowledged":
        assert len(completions) == 1 and completions[0].preview == marker
        assert [item for item in viewed if isinstance(item, ToolCompleted)] == completions
        assert marker in rig.census.requests[-1].body.decode()
    else:
        assert completions == [] and len(rig.census.requests) == 1
        assert not any(isinstance(item, ToolCompleted) for item in viewed)
        assert marker not in json.dumps([row["payload"] for row in rig.messages(run_id)])
        if commit == "lost_ack_busy_late":
            import agentogami.kernel.dispatch.admission as admission
            from agentogami.testing.lock_busy import contended
            seen, waits = [], []
            monkeypatch.setattr(admission, "current_revision",
                                contended(admission.current_revision, rig.client_id, seen=seen))
            monkeypatch.setattr(admission, "busy_retry_delay", lambda retry: waits.append(retry) or 10.0 ** 9)
            with pytest.raises(StateUnavailable) as stopped:
                runtime_db.run(lambda engine: asyncio.wait_for(execute(engine, recover=True), 60))
            assert stopped.value.commit_unknown is False and waits == [1], (stopped.value, waits)
            assert len(seen) == 1 and seen[0] is not None, "the replay never met the held lock"
            assert marker not in rig.census.requests[-1].body.decode()
            return
        if commit in ("lost_ack", "lost_ack_busy"):
            seen = []
            if commit == "lost_ack_busy":
                import agentogami.kernel.dispatch.admission as admission
                from agentogami.testing.lock_busy import contended
                monkeypatch.setattr(admission, "current_revision",
                                    contended(admission.current_revision, rig.client_id, seen=seen))
            runtime_db.run(lambda engine: execute(engine, recover=True))
            if commit == "lost_ack_busy":
                assert len(seen) == 1 and seen[0] is not None, "the replay never met the held lock"
            assert marker in rig.census.requests[-1].body.decode()
            assert destination.effect_count() == 1
            [after] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
            assert after == operation
            assert len([event for event in rig.events(run_id) if event["type"] == "operation.attempt"]) == 1


def test_q5_committed_write_replay_fits_spill_before_publishing_reference(runtime_db, monkeypatch, tmp_path):
    from pydantic_ai.messages import ToolReturnPart
    from agentogami.contracts import BlobRef
    from execute_harness import Call, StreamCensus, Turn
    from test_runtime_spill_progress import store_of
    import ask_probe_tools

    payload = "HEAD-Q5-WRITE\n" + "x" * 20000 + "\nTAIL-Q5-WRITE"
    destination = FakeConnector("WRITE_UNSAFE")
    binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={
        "spec": binding.spec.model_copy(update={"max_result_tokens": 2000, "untrusted": True})}))

    async def body(action, context):
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result=payload)

    rig, _ = write_rig(runtime_db, monkeypatch, body=body)
    store = store_of(rig, tmp_path / "store")
    references = []
    run_id = None

    async def continuation(sent):
        rows = await committed(rig.probe.engine, "SELECT artifact_id FROM artifacts WHERE run_id=:r", {"r": run_id})
        assert len(rows) == 1 and rows[0]["artifact_id"] in sent.body.decode()
        references.append(rows[0]["artifact_id"])
        return Turn(text="done")

    rig.census = StreamCensus([Turn(calls=(Call("probe.write", {"key": "0"}),)), continuation])
    first = rig.execute(artifacts=store)
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = SqlUnitOfWork.__aexit__
    lost, generations = [], []

    async def end(uow, kind, error, tb):
        found = None if kind is not None or lost else (await uow.session.execute(select(tables.operations.c.op_id).where(
            tables.operations.c.run_id == run_id, tables.operations.c.status == "succeeded"))).first()
        await original(uow, kind, error, tb)
        if found:
            lost.append(found[0])
            raise StateUnavailable(commit_unknown=True)

    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)

    async def execute(engine, recover=False):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, artifacts=store)
            if recover:
                await recover_by_hand(engine, run_id, generations[-1])
            else:
                await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("q5-write-spill", 1)
            generations.append(lease.generation)
            await runtime.execute(lease)

    with pytest.raises(StateUnavailable):
        runtime_db.run(execute)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded" and operation["receipt"]["model_result"] == payload
    assert runtime_db.rows("artifacts", "run_id=:r", {"r": run_id}) == [] and references == []
    runtime_db.run(lambda engine: execute(engine, recover=True))
    assert destination.effect_count() == 1
    assert runtime_db.rows("operations", "run_id=:r", {"r": run_id}) == [operation]
    [row] = runtime_db.rows("artifacts", "run_id=:r", {"r": run_id})
    assert references == [row["artifact_id"]]
    saved = runtime_db.run(lambda engine: store.open(BlobRef(name=row["name"], sha256=row["sha256"], size=row["size"])))
    assert saved == payload.encode()
    [returned] = [part for message in rig.stored(run_id) for part in message.parts if isinstance(part, ToolReturnPart)]
    assert row["artifact_id"] in returned.content and "<persisted-output>" in returned.content
    [wire] = [part for message in rig.census.bodies()[-1]["messages"] for part in message.get("content", [])
              if isinstance(part, dict) and part.get("type") == "tool_result"]
    text = wire["content"] if isinstance(wire["content"], str) else "".join(item["text"] for item in wire["content"])
    assert len(text.encode()) <= 2000 and "HEAD-Q5-WRITE" in text and "TAIL-Q5-WRITE" in text
    assert "untrusted_tool_result" in text
    assert len([event for event in rig.events(run_id) if event["type"] == "operation.attempt"]) == 1
