"""03.12: committed uncertainty stops the step; replay never repeats an effect."""
from __future__ import annotations

import asyncio
import httpx

import pytest
from sqlalchemy import select, update

from agentogami.contracts import ApprovalStatus, GuardViolation, StateUnavailable, ToolOutcome
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.testing.fakes import FakeConnector
from execute_harness import committed
from runtime_harness import recover_by_hand
from test_dispatch_admission import write_rig, write_fixture, resume
from agentogami.testing.reference.writes import DESTINATION
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("status", ["succeeded", "awaiting_approval"])
@pytest.mark.parametrize("stored_quantity", [True, 1.0], ids=["bool-int", "float-int"])
def test_canonical_replay_substitution_is_refused_before_result_or_approval(
    runtime_db, monkeypatch, status, stored_quantity,
):
    from types import SimpleNamespace
    from pydantic import BaseModel
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.dispatch.operation_rows import insert_operation
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.receipt import bounded_receipt
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from execute_harness import Call, Rig, Turn, spec as agent_spec
    from test_dispatch_admission import authorize_rig
    import ask_probe_tools

    class QuantityInput(BaseModel):
        key: str
        quantity: int

    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"input_model": QuantityInput})
    destination = FakeConnector("WRITE_UNSAFE")
    seen, recorded = [], []

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="unexpected-effect")
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(model_result="unexpected-effect")

    binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration, "fn": body,
        "fixtures": (write_fixture(declaration, body, {"key": "0", "quantity": 1}, "probe:0",
                                   {"key": "0", "quantity": 1}),)}))
    raw = agent_spec(tools=("ask_probe_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    rig = Rig(runtime_db, [Turn(calls=(Call("probe.write", {"key": "0", "quantity": stored_quantity}),)), Turn(text="done")],
        allowed_tools=frozenset({"probe.write"}), scopes=frozenset({"tools.write"}), agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    original = KernelToolCapability.wrap_tool_execute

    async def replay(capability, ctx, **kwargs):
        assert type(kwargs["args"]["quantity"]) is type(stored_quantity)
        spec = capability.registry.resolve(kwargs["call"].tool_name)
        stored_args = {**kwargs["args"], "quantity": stored_quantity}
        prepared = await prepare_write(ctx.deps.identity, spec, tool_call_id=kwargs["call"].tool_call_id,
            args=stored_args, context=SimpleNamespace(deps=rig.probe))
        # A replaying caller/hook substitutes an int for the recorded canonical value.
        kwargs["args"] = {**kwargs["args"], "quantity": 1}
        submitted = await prepare_write(ctx.deps.identity, spec, tool_call_id=kwargs["call"].tool_call_id,
            args=kwargs["args"], context=SimpleNamespace(deps=rig.probe))
        assert prepared.digest != submitted.digest
        values = {} if status == "awaiting_approval" else dict(idempotency_key=prepared.op_id,
            generation=ctx.deps.identity.generation, admitted_at=rig.clock())
        async with SqlUnitOfWorkFactory(rig.probe.engine)(scope_of(rig.principal())) as uow:
            operation = await insert_operation(uow, prepared, status=status, **values)
            if status == "succeeded":
                await uow.session.execute(update(tables.operations).where(
                    tables.operations.c.op_id == operation.op_id).values(
                    receipt=bounded_receipt(ToolOutcome.success(model_result="canonical-stored-marker"))))
        recorded.append(prepared)
        result = await original(capability, ctx, **kwargs)
        # Dispatch refuses the substituted binding without changing its row.
        # Terminal finalization subsequently closes any pending row (03.08).
        async with rig.probe.engine.connect() as connection:
            unchanged = (await connection.execute(select(tables.operations).where(
                tables.operations.c.run_id == ctx.deps.identity.run_id))).mappings().one()
        assert unchanged["status"] == status and unchanged["digest"] == prepared.digest
        assert type(unchanged["args"]["quantity"]) is type(stored_quantity)
        seen.append(result)
        return result

    monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", replay)
    result = rig.execute()
    assert result.error is None
    assert seen == ['{"error": "This call could not be authorized."}']
    assert destination.effect_count() == 0
    assert runtime_db.rows("approvals", "run_id=:r", {"r": result.lease.run_id}) == []
    assert not [event for event in rig.events(result.lease.run_id) if event["type"] == "operation.attempt"]
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": result.lease.run_id})
    expected = "rejected" if status == "awaiting_approval" else status
    assert operation["status"] == expected and operation["digest"] == recorded[0].digest
    assert type(operation["args"]["quantity"]) is type(stored_quantity)


@pytest.mark.parametrize("fault,stop_mode", [(None, None), ("rollback", None), ("lost_ack", None),
                                             (None, "lost_transient"), (None, "earlier_limit"), ("guard", None)])
def test_unknown_stops_run_and_replay_never_reexecutes(runtime_db, monkeypatch, fault, stop_mode):
    destination = FakeConnector("WRITE_UNSAFE")
    entered = queued = None
    observed = []
    stopped = []
    original_dispatch = KernelToolCapability._durable
    original_outcome = Admission.outcome
    original_exit = SqlUnitOfWork.__aexit__

    async def queued_call(capability, ctx, call, *args):
        if call.tool_call_id == "toolu_0_1":
            await asyncio.wait_for(entered.wait(), 5)
            queued.set()
        try:
            return await original_dispatch(capability, ctx, call, *args)
        finally:
            stopped.append(ctx.deps.stop.is_set())

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        entered.set()
        await asyncio.wait_for(queued.wait(), 5)
        if fault == "guard":
            raise GuardViolation("write guard refused after destination effect")
        raise TimeoutError("destination applied; response lost")

    async def outcome(service, deps, admission, *args, **kwargs):
        assert service.lock(deps.identity.run_id).locked()
        if stop_mode == "earlier_limit":
            deps.stop.set("tool_calls")
        try:
            await original_outcome(service, deps, admission, *args, **kwargs)
        finally:
            observed.append((service.lock(deps.identity.run_id).locked(), deps.stop.is_set()))
        if stop_mode == "lost_transient":
            deps.stop._reason = None  # model a lost in-memory signal; durable predicate must still fence

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True, calls=2)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    monkeypatch.setattr(KernelToolCapability, "_durable", queued_call)
    monkeypatch.setattr(Admission, "outcome", outcome)
    injected = []

    async def exit_unit(uow, kind, error, tb):
        found = None
        if kind is None and not injected:
            found = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id, tables.operations.c.status == "unknown"))).first()
        if found:
            rows = await committed(rig.probe.engine,
                "SELECT status FROM operations WHERE run_id=:r ORDER BY tool_call_id", {"r": run_id})
            assert rows == [{"status": "admitted"}, {"status": "awaiting_approval"}]
            injected.append(found[0])
            if fault == "rollback":
                failure = StateUnavailable(commit_unknown=False)
                await original_exit(uow, type(failure), failure, None)
                raise failure
        result = await original_exit(uow, kind, error, tb)
        if found and fault == "lost_ack":
            raise StateUnavailable(commit_unknown=True)
        return result

    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", exit_unit)

    async def before(engine, lease):
        nonlocal entered, queued
        entered, queued = asyncio.Event(), asyncio.Event()

    if fault == "guard":
        with pytest.raises(GuardViolation):
            resume(rig, run_id, before)
    elif fault:
        with pytest.raises(StateUnavailable):
            resume(rig, run_id, before)
    else:
        resume(rig, run_id, before)
        assert observed == [(True, True)], "unknown COMMIT must set stop before releasing the run lock"
    assert destination.effect_count() == 1
    assert stopped == [False, True] if stop_mode == "lost_transient" else stopped and all(stopped)
    assert len(rig.census.requests) == 1, "no model request after uncertainty"
    [run] = runtime_db.rows("runs", "run_id=:r", {"r": run_id})
    assert run["status"] == ("running" if fault in {"rollback", "lost_ack"} else "needs_reconciliation")
    assert run["limit_reason"] is None
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    original = next(op for op in operations if op["tool_call_id"] == "toolu_0_0")
    assert original["status"] == ("admitted" if fault == "rollback" else "unknown")
    assert all(op["status"] not in {"succeeded", "failed"} for op in operations)
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1
    holds = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert len(holds) == 1 and holds[0]["status"] == "held"
    assert not [e for e in rig.events(run_id) if e["type"] in {"run.completed", "run.failed", "run.limit_reached"}]


@pytest.mark.parametrize("status", ["succeeded", "failed", "resolved", "rejected", "admitted", "unknown"])
@pytest.mark.parametrize("lost_authority", [False, True, "args"])
def test_recorded_call_replays_current_authority_without_repreparation(runtime_db, monkeypatch, status, lost_authority):
    from agentogami.kernel.dispatch.receipt import bounded_receipt
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    destination = FakeConnector("WRITE_UNSAFE")
    seen = []
    stopped = []

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="stored-result-marker")
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(model_result="stored-result-marker")

    rig, authority = write_rig(runtime_db, monkeypatch, body=body)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = KernelToolCapability.wrap_tool_execute

    async def replay(capability, ctx, **kwargs):
        if ctx.tool_call_approved:
            values = dict(status=status, reason="recorded refusal", idempotency_key="original-key",
                generation=ctx.deps.identity.generation, admitted_at=rig.clock(),
                receipt=bounded_receipt(ToolOutcome.success(model_result="stored-result-marker")))
            if status == "resolved":
                values.update(resolution="applied", evidence={"receipt": "recorded"}, resolved_by="operator", resolved_at=rig.clock())
            async with SqlUnitOfWorkFactory(rig.probe.engine)(scope_of(rig.principal())) as uow:
                await uow.session.execute(update(tables.operations).where(tables.operations.c.run_id == run_id).values(**values))
            authority.missing = lost_authority is True
            if lost_authority == "args":
                kwargs["args"] = {"key": "different"}
            result = await original(capability, ctx, **kwargs)
            seen.append(result)
            stopped.append(ctx.deps.stop.is_set())
            return result
        return await original(capability, ctx, **kwargs)

    monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", replay)
    resume(rig, run_id)
    assert destination.effect_count() == 0
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]
    assert len(seen) == 1
    if lost_authority == "args":
        assert "could not be authorized" in seen[0]
        if status in {"admitted", "unknown"}:
            assert stopped == [True], "stored uncertainty stops even a mismatched replay"
        return
    if status in {"succeeded", "failed", "resolved"}:
        # Review H2-06: a resolved operation's stored result is the operator's resolution; its receipt is the
        # unknown outcome's, which the model must not read as the answer.
        stored = ("An operator recorded this action as applied; do not repeat it without asking."
                  if status == "resolved" else "stored-result-marker")
        assert ("result withheld" in seen[0].lower()) if lost_authority else seen == [stored]
    elif status == "rejected":
        assert "recorded refusal" in seen[0]
    else:
        assert "reconciliation" in seen[0]
        assert rig.result(run_id).status.value == "needs_reconciliation"


@pytest.mark.parametrize("status", ["admitted", "unknown"])
def test_restart_unresolved_write_stops_before_sdk_or_model(runtime_db, monkeypatch, status):
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    run_id = first.lease.run_id
    runtime_db.execute(update(tables.operations).where(tables.operations.c.run_id == run_id).values(
        status=status, generation=first.lease.generation, admitted_at=rig.clock(), idempotency_key="original-key"))

    async def restart(engine):
        await recover_by_hand(engine, run_id, first.lease.generation)
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            [lease] = await runtime.claim("restart-worker", 1)
            await runtime.execute(lease)
    runtime_db.run(restart)
    assert rig.result(run_id).status.value == "needs_reconciliation"
    assert len(rig.census.requests) == 1 and rig.probe.looked == []
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]


@pytest.mark.parametrize("change", [None, "authority", "scopes", "policy", "args", "presentation", "omitted", "stopped"])
def test_receipt_committed_before_crash_replays_without_a_second_effect(runtime_db, monkeypatch, change):
    from agentogami.contracts import PolicySpec
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.revisions import record_revision
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from execute_harness import SimulatedCrash
    import ask_probe_tools
    destination = FakeConnector("WRITE_UNSAFE")

    async def body(action, context):
        transport = DESTINATION.get() if DESTINATION.get() is not None else destination
        receipt = await transport.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="committed-result-marker")

    rig, authority = write_rig(runtime_db, monkeypatch, body=body)
    first = rig.execute()
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original_present = KernelToolCapability._present
    crashed = []
    async def present(capability, deps, call_id, result, limit):
        if result == "committed-result-marker":
            if not crashed:
                crashed.append(deps.identity.generation)
                raise SimulatedCrash()
            if change == "presentation":
                raise RuntimeError("stored presentation failed")
        return await original_present(capability, deps, call_id, result, limit)
    monkeypatch.setattr(KernelToolCapability, "_present", present)
    with pytest.raises(SimulatedCrash):
        resume(rig, run_id)
    assert destination.effect_count() == 1
    [original_op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert original_op["status"] == "succeeded"
    authority.missing = change == "authority"
    if change == "scopes":
        authority.scopes = frozenset()
    if change in {"args", "stopped"}:
        original_dispatch = KernelToolCapability.wrap_tool_execute
        async def changed_args(capability, ctx, **kwargs):
            if change == "args":
                kwargs["args"] = {"key": "different-resource"}
            else:
                ctx.deps.stop.set("tool_calls")
            return await original_dispatch(capability, ctx, **kwargs)
        monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", changed_args)
    def no_preparation(*args):
        raise AssertionError("replay must not run preparation callbacks")
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(
        update={"resolve_resource": no_preparation, "resolve_preconditions": no_preparation})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))

    async def restart(engine):
        if change == "policy":
            raw = rig.agent.policy.model_dump(mode="json")
            raw["controls"] = [{"mode": "emergency_stop"}]
            async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
                await record_revision(uow, rig.client_id, PolicySpec.model_validate(raw),
                                      author="operator", effective_at=rig.clock())
        if change == "omitted":
            async with engine.begin() as conn:
                await conn.execute(update(tables.operations).where(tables.operations.c.run_id == run_id).values(
                    receipt={"version": 1, "destination": None, "model_result": None,
                             "omitted": {"model_result": {"sha256": "0" * 64}}}))
        await recover_by_hand(engine, run_id, crashed[0])
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            [lease] = await runtime.claim("receipt-replay-worker", 1)
            await runtime.execute(lease)
    if change == "presentation":
        with pytest.raises(RuntimeError, match="stored presentation failed"):
            runtime_db.run(restart)
    else:
        runtime_db.run(restart)
        sent = rig.census.requests[-1].body.decode()
        if change in {"authority", "scopes", "policy"}:
            assert "result withheld" in sent and "committed-result-marker" not in sent
        elif change == "args":
            assert "could not be authorized" in sent and "committed-result-marker" not in sent
        elif change == "omitted":
            assert "full result was not retained" in sent and "committed-result-marker" not in sent
        else:
            assert "committed-result-marker" in sent
    assert destination.effect_count() == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1
    [final_op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert final_op["status"] == "succeeded" and final_op["digest"] == original_op["digest"]


@pytest.mark.parametrize("requested", ["completed", "failed", "limit_reached"])
@pytest.mark.parametrize("unresolved", ["admitted", "unknown"])
def test_segment_end_cannot_hide_an_unresolved_write(runtime_db, monkeypatch, requested, unresolved):
    from agentogami.contracts import RunStatus, LimitReason
    from agentogami.kernel.runtime.lifecycle import Runtime
    original = Runtime._end
    async def request_terminal(runtime, step, status, result, **kwargs):
        if status is RunStatus.NEEDS_RECONCILIATION:
            status = RunStatus(requested)
            kwargs["limit_reason"] = LimitReason.TOOL_CALLS if requested == "limit_reached" else None
        return await original(runtime, step, status, result, **kwargs)
    monkeypatch.setattr(Runtime, "_end", request_terminal)
    test_restart_unresolved_write_stops_before_sdk_or_model(runtime_db, monkeypatch, unresolved)


def test_unknown_boundary_waits_for_an_already_admitted_read(runtime_db, monkeypatch):
    from agentogami.contracts import AgentSpec, ApprovalNever
    from execute_harness import Call, Rig, Turn, spec
    from test_dispatch_admission import authorize_rig
    import ask_probe_tools
    entered = release = None
    finished = []
    original = Admission.outcome

    async def read(prepared):
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
        finished.append("read completed")
        return "inflight-read-result"

    async def write(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        await asyncio.wait_for(entered.wait(), 5)
        raise TimeoutError("write response lost")

    async def outcome(service, deps, admission, *args, **kwargs):
        await original(service, deps, admission, *args, **kwargs)
        assert deps.stop.is_set() and not finished
        release.set()

    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"approval": ApprovalNever()})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": write, "spec": declaration,
        "fixtures": (write_fixture(declaration, write, {"key": "write"}, "probe:write", {"key": "write"}),)}))
    raw = spec(tools=("runtime_probe_tools", "ask_probe_tools"), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {}
    rig = Rig(runtime_db, [Turn(calls=(Call("probe.look", {"key": "read"}), Call("probe.write", {"key": "write"})))],
        allowed_tools=frozenset({"probe.look", "probe.write"}), scopes=frozenset({"tools.read", "tools.write"}),
        agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    rig.probe.on_look = read
    monkeypatch.setattr(Admission, "outcome", outcome)
    async def before(lease):
        nonlocal entered, release
        entered, release = asyncio.Event(), asyncio.Event()
    result = rig.execute(before_execute=before)
    assert result.error is None
    assert finished == ["read completed"]
    assert rig.result(result.lease.run_id).status.value == "needs_reconciliation"
    assert len(rig.census.requests) == 1
    assert "inflight-read-result" in str(rig.messages(result.lease.run_id))
