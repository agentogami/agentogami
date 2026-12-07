"""03.19 B5: actual SDK, host approval and destination; F5/F6 receipt replay.

The recovery transition is the existing runtime-test seam, not a scanner claim.
Hermes tool_executor.py:_commit_tool_result publishes only after its flush; our
design 7.3 additionally puts spill after the bounded outcome receipt COMMIT.
"""
from unittest.mock import patch
from dataclasses import replace

from sqlalchemy import select, update

from agentogami.hosts.task_artifacts import OwnedArtifactWrites
from agentogami.contracts import OutcomeKind, ToolOutcome
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.state import tables
from agentogami.testing.fakes import FakeConnector
from agentogami.testing.reference import refund_tools as refunds
from agentogami.testing.reference.writes import DESTINATION, bind


class PresentationLost(BaseException):
    """The worker disappears after the failed spill's inline fallback, before checkpoint."""


def check_presentation_failure(kernel, failure):
    """A reusable check against the act reference composition's host/runtime ports."""
    assert failure in {"formatter_raises", "artifact_store_down_at_spill", "omitted_result", "known_failure"}
    destination = FakeConnector("WRITE_UNSAFE")
    marker = "b5-committed-result"
    result = marker
    if failure == "artifact_store_down_at_spill":
        result += "\nbody" * 2400
    if failure == "omitted_result":
        result += "\nbody" * 20000
    expected = "failed" if failure == "known_failure" else "succeeded"
    invocations, presentation_calls, puts = [], [], []
    put_states = []
    run_id = None
    current_engine = None

    async def body(action, context):
        invocations.append(action.prepared.op_id)
        transport = DESTINATION.get()
        receipt = ({"rejected": True} if failure == "known_failure" else
                   await (destination if transport is None else transport).send(
                       dict(action.prepared.args), key=action.idempotency_key))
        return ToolOutcome(kind=OutcomeKind.NO_EFFECT_FAILURE if failure == "known_failure" else OutcomeKind.SUCCESS,
                           receipt=receipt, model_result=result, artifact_refs=(), usage=None)

    async def snapshot(engine):
        async with engine.connect() as conn:
            operation = (await conn.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().one()
            events = (await conn.execute(select(tables.outbox_events.c.type).where(
                tables.outbox_events.c.run_id == run_id))).scalars().all()
            return dict(operation), events

    original_present = KernelToolCapability._present
    original_put = OwnedArtifactWrites.write

    async def present(capability, deps, call_id, value, limit):
        operation, events = await snapshot(current_engine)
        assert operation["status"] == expected, "formatter ran before outcome COMMIT"
        assert events.count("operation.outcome") == 1
        presentation_calls.append(value)
        if len(presentation_calls) == 1 and failure != "artifact_store_down_at_spill":
            raise RuntimeError("B5 formatter failed after COMMIT")
        shown = await original_present(capability, deps, call_id, value, limit)
        if len(presentation_calls) == 1:
            assert puts == ["failed"], "artifact-store failure was not exercised"
            assert "<persisted-output>" not in shown
            raise PresentationLost()
        return shown

    # S3: a native spill's bytes go through the owned write port, after its intent commits.
    async def put(store, scope, workspace, intent, data):
        operation, events = await snapshot(current_engine)
        put_states.append(operation["status"])
        assert operation["status"] == expected, "spill ran before outcome COMMIT"
        assert events.count("operation.outcome") == 1
        if not puts:
            puts.append("failed")
            raise OSError("B5 artifact store unavailable")
        puts.append("stored")
        return await original_put(store, scope, workspace, intent, data)

    async def begin(host):
        nonlocal run_id, current_engine
        current_engine = host.host.engine
        run_id = await kernel._admit(host, "refund o-1", (("refund_order", {"order_id": "o-1"}),), None)
        [lease] = await host.runtime.claim("b5-initial", 1)
        await host.runtime.execute(lease)
        return await host.runtime.result(run_id, kernel.principal)

    async def execute(host, *, recover=False):
        nonlocal current_engine
        current_engine = host.host.engine
        if recover:
            # Reuse the fenced recovery seam from runtime_harness.recover_by_hand.
            # Scanner reconciliation is deliberately left to 03.16/17.
            async with current_engine.begin() as conn:
                runs = tables.runs
                generation = (await conn.execute(select(runs.c.generation).where(runs.c.run_id == run_id))).scalar_one()
                moved = await conn.execute(update(runs).where(
                    runs.c.run_id == run_id, runs.c.generation == generation).values(
                    status="interrupted", generation=generation + 1, resume_requested=True,
                    active_since=None, revision=runs.c.revision + 1))
                assert moved.rowcount == 1
        else:
            await host.runtime.resume(run_id, kernel.principal)
        [lease] = await host.runtime.claim("b5-replay" if recover else "b5-write", 1)
        await host.runtime.execute(lease)
        return await host.runtime.result(run_id, kernel.principal)

    binding = refunds.refund_order
    declaration = binding.spec.model_copy(update={"max_result_tokens": 1000})
    [fixture] = binding.fixtures
    replacement = binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (replace(fixture, spec=declaration, callback=body, bind=bind),)})
    try:
        with patch.object(refunds, "refund_order", replacement), patch.object(
            KernelToolCapability, "_present", present), patch.object(OwnedArtifactWrites, "write", put):
            paused = kernel._drive(begin)
            assert paused.status.value == "waiting_approval"
            [approval] = paused.pending_approvals
            kernel.decide(approval, "approved", reviewer="reviewer-1", resume=False)
            try:
                kernel._drive(execute)
            except (RuntimeError, PresentationLost) as error:
                assert isinstance(error, PresentationLost) or str(error) == "B5 formatter failed after COMMIT"
            else:
                raise AssertionError("presentation fault was not reached")
            before, events = kernel._on_store(snapshot)
            assert all(status == expected for status in put_states), "spill ran before outcome COMMIT"
            assert before["status"] == expected
            assert events.count("operation.attempt") == events.count("operation.outcome") == 1
            assert len(kernel._transports[run_id].requests) == 1
            assert len(invocations) == 1
            assert destination.effect_count() == (0 if failure == "known_failure" else 1)
            final = kernel._drive(lambda host: execute(host, recover=True))
            assert final.status.value == "completed"
            after, events = kernel._on_store(snapshot)
            assert after == before, "presentation must not rewrite committed outcome or receipt"
            assert events.count("operation.attempt") == events.count("operation.outcome") == 1
            assert len(invocations) == 1
            assert destination.effect_count() == (0 if failure == "known_failure" else 1)
            assert len(presentation_calls) == 2
            sent = kernel._transports[run_id].requests[-1].body.decode()
            if failure == "omitted_result":
                assert "full result was not retained" in sent and marker not in sent
                assert "model_result" in before["receipt"]["omitted"]
            else:
                assert marker in sent
                assert before["receipt"]["model_result"] == result
            if failure == "artifact_store_down_at_spill":
                assert puts == ["failed", "stored"]
                assert "<persisted-output>" in sent
                assert events.count("artifact.stored") == 1
    finally:
        kernel.close()
