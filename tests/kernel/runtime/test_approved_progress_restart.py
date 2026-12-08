"""03.07 approval-bound no-progress continuation, real SDK and Postgres."""

import pytest
from sqlalchemy import select, update

from agentogami.contracts import ApprovalStatus, LimitReason, StateUnavailable, StaleGeneration
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.policy import scope_of
from agentogami.testing.faults.harness import KILLED, wait_for
from agentogami.testing.red_board import reference_kernel
from execute_harness import LOOK, Call, Rig, Turn
from test_dispatch_admission import authorize_rig, resume
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres


def test_approved_progress_restart_executes_held_call_and_counts_next_cycle(runtime_db, monkeypatch):
    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    rig = Rig(runtime_db, [same] * 9 + [Turn(text="must not request again")])
    authorize_rig(rig, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    assert rig.result(run_id).status.value == "waiting_approval"
    assert len(rig.probe.looked) == 4
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    assert len(rig.probe.looked) == 8
    assert rig.result(run_id).status.value == "waiting_approval"
    approvals = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert sorted(a["status"] for a in approvals) == ["consumed", "pending"]
    operations = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    assert sorted((o["tool_call_id"], o["status"]) for o in operations) == [
        ("toolu_4_0", "succeeded"), ("toolu_8_0", "awaiting_approval"),
    ]
    assert rig.counted(run_id) == 9


def progress_rig(db, monkeypatch):
    same = Turn(text="partial work", calls=(Call(LOOK, {"key": "same"}),))
    rig = Rig(db, [same] * 5 + [Turn(text="done")])
    authority = authorize_rig(rig, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    assert rig.result(run_id).status.value == "waiting_approval"
    return rig, authority, run_id


def progress_row(db, run_id):
    [row] = db.rows("budget_scopes", "kind = 'root_run' AND key = :r", {"r": run_id})
    return row


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_approved_progress_admission_atomic_failure_preserves_execution_barrier(runtime_db, monkeypatch, fault):
    from agentogami.kernel.runtime import Runtime
    rig, _, run_id = progress_rig(runtime_db, monkeypatch)
    decide(rig, run_id, ApprovalStatus.APPROVED)
    before = progress_row(runtime_db, run_id)
    original = SqlUnitOfWork.__aexit__
    observed = []
    signals = []
    original_restart = Runtime._resume_progress

    async def restart(runtime, uow, deps, *args):
        signals.append(deps.stop)
        return await original_restart(runtime, uow, deps, *args)

    monkeypatch.setattr(Runtime, "_resume_progress", restart)

    async def end(uow, kind, error, tb):
        admitted = None
        if kind is None and not observed:
            admitted = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id, tables.operations.c.status == "admitted"))).first()
        if admitted:
            # Each assertion observes the actual admission transaction before COMMIT.
            stop = (await uow.session.execute(select(tables.runs.c.stop_reason).where(
                tables.runs.c.run_id == run_id))).scalar_one()
            assert stop is None
            observed.append(admitted[0])
            if fault == "rollback":
                error = RuntimeError("progress before COMMIT")
                await original(uow, type(error), error, error.__traceback__)
                raise error
        result = await original(uow, kind, error, tb)
        if admitted:
            raise StateUnavailable(commit_unknown=True)
        return result

    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
    with pytest.raises(RuntimeError if fault == "rollback" else StateUnavailable):
        resume(rig, run_id)
    assert len(observed) == 1 and len(rig.probe.looked) == 4
    assert len(signals) == 1 and signals[0].reason() == "no_progress"
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    after = progress_row(runtime_db, run_id)
    assert after["tool_calls"] == before["tool_calls"] == 5
    assert after["settled"] == before["settled"]
    if fault == "rollback":
        assert runtime_db.run_row(run_id)["stop_reason"] == "no_progress"
        assert after["recent_fingerprints"] == before["recent_fingerprints"]
        assert approval["status"] == "approved"
    else:
        assert runtime_db.run_row(run_id)["stop_reason"] is None
        assert len(after["recent_fingerprints"]) == 1
        assert after["recent_fingerprints"][0][1] == "pending"
        assert approval["status"] == "consumed"
        [op] = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
        assert op["status"] == "admitted"


@pytest.mark.parametrize("status", [ApprovalStatus.DENIED, ApprovalStatus.EXPIRED])
def test_approved_progress_denial_or_expiry_preserves_partial_work_and_reason(runtime_db, monkeypatch, status):
    rig, _, run_id = progress_rig(runtime_db, monkeypatch)
    before = progress_row(runtime_db, run_id)
    decide(rig, run_id, status)
    resume(rig, run_id)
    result = rig.result(run_id)
    assert result.status.value == "limit_reached" and result.limit_reason.value == "no_progress"
    assert "partial work" in str(result)
    assert len(rig.probe.looked) == 4 and len(rig.census.requests) == 5
    assert progress_row(runtime_db, run_id)["recent_fingerprints"] == before["recent_fingerprints"]


@pytest.mark.parametrize("attack", ["revoked", "stale"])
def test_approved_progress_current_authority_and_fence_cannot_reset(runtime_db, monkeypatch, attack):
    from agentogami.kernel.dispatch.admission import Admission
    rig, authority, run_id = progress_rig(runtime_db, monkeypatch)
    decide(rig, run_id, ApprovalStatus.APPROVED)
    before = progress_row(runtime_db, run_id)
    if attack == "revoked":
        authority.missing = True
        resume(rig, run_id)
    else:
        original = Admission._transaction
        async def stale(service, deps, *args):
            identity = deps.identity.model_copy(update={"generation": deps.identity.generation - 1})
            return await original(service, deps.model_copy(update={"identity": identity}), *args)
        monkeypatch.setattr(Admission, "_transaction", stale)
        with pytest.raises(StaleGeneration):
            resume(rig, run_id)
    assert len(rig.probe.looked) == 4
    assert runtime_db.run_row(run_id)["stop_reason"] == "no_progress"
    assert progress_row(runtime_db, run_id)["recent_fingerprints"] == before["recent_fingerprints"]
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert approval["status"] == "approved"


@pytest.mark.parametrize("stop", ["no_progress", "tool_calls", "denials"])
def test_ordinary_approval_cannot_clear_any_persisted_stop(runtime_db, monkeypatch, stop):
    from test_dispatch_admission import write_rig
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    values = {"policy_denials": rig.limits.policy_denials} if stop == "denials" else {"stop_reason": stop}
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(**values))
    resume(rig, run_id)
    assert rig.probe.looked == []
    assert runtime_db.run_row(run_id)["stop_reason"] == (None if stop == "denials" else stop)
    assert rig.result(run_id).limit_reason.value == stop
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert approval["status"] == "approved"


def test_no_progress_approval_cannot_clear_a_different_persisted_stop(runtime_db, monkeypatch):
    from agentogami.contracts import GuardViolation
    rig, _, run_id = progress_rig(runtime_db, monkeypatch)
    decide(rig, run_id, ApprovalStatus.APPROVED)
    before = progress_row(runtime_db, run_id)
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(stop_reason="tool_calls"))
    with pytest.raises(GuardViolation, match="no-progress decision"):
        resume(rig, run_id)
    assert len(rig.probe.looked) == 4
    assert runtime_db.run_row(run_id)["stop_reason"] == "tool_calls"
    assert progress_row(runtime_db, run_id)["recent_fingerprints"] == before["recent_fingerprints"]


def test_no_progress_candidate_requires_the_same_durable_stop_at_admission(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch.admission import Admission
    rig, _, run_id = progress_rig(runtime_db, monkeypatch)
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = Admission._transaction

    async def mismatched(service, deps, *args):
        async with service.units(scope_of(deps.identity.principal)) as uow:
            await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(stop_reason=None))
        return await original(service, deps, *args)
    monkeypatch.setattr(Admission, "_transaction", mismatched)
    resume(rig, run_id)
    assert len(rig.probe.looked) == 4
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert approval["status"] == "approved"


@pytest.mark.slow
@pytest.mark.parametrize("point", ["after_admission", "after_checkpoint"])
def test_approved_progress_real_kill_preserves_admission_and_new_count(pg_schema, point):
    kernel = reference_kernel(pg_schema, profile="act", progress_crash=point)
    try:
        run = kernel.start("look up order o-1", script=[("lookup_order", {"order_id": "o-1"})] * 9)
        paused = kernel.wait(run.run_id)
        assert paused.status.value == "waiting_approval" and kernel.effects("lookup_order") == 4
        (approval,) = paused.pending_approvals
        assert kernel.kill_worker() == KILLED
        kernel.restart_worker()
        kernel.decide(approval, "approved", reviewer="u1")
        kernel.wait_at_progress_crash()
        before = kernel.progress_state(run.run_id)
        assert before["stop_reason"] is None
        assert before["approval_status"] == "consumed"
        assert before["tool_calls"] == 5
        assert len(before["fingerprints"]) == 1
        assert kernel.effects("lookup_order") == (4 if point == "after_admission" else 5)
        assert before["operation_status"] == ("admitted" if point == "after_admission" else "succeeded")
        assert kernel.kill_worker() == KILLED
        kernel.scan()
        kernel.progress_crash = None
        if point == "after_admission":
            from agentogami.contracts import Conflict, ConflictKind
            # Observe the committed admission before starting the real host's
            # reconciler. The harness-only scan recovers the lease, not the READ.
            assert kernel.inspect(run.run_id).status.value == "interrupted"
            with pytest.raises(Conflict) as refused:
                kernel.request_resume(run.run_id)
            assert refused.value.kind is ConflictKind.RESOLVE_FIRST
            assert kernel.inspect(run.run_id).inspection.run.resume_requested is False
            after = kernel.progress_state(run.run_id)
            assert after == before
            assert kernel.effects("lookup_order") == 4

            async def evidence(engine):
                async with engine.connect() as connection:
                    operation = (await connection.execute(select(tables.operations).where(
                        tables.operations.c.run_id == run.run_id,
                        tables.operations.c.client_id == kernel.client_id,
                        tables.operations.c.tenant_id == kernel.principal.tenant_id))).mappings().one()
                    events = (await connection.execute(select(tables.outbox_events).where(
                        tables.outbox_events.c.run_id == run.run_id,
                        tables.outbox_events.c.op_id == operation["op_id"],
                        tables.outbox_events.c.client_id == kernel.client_id,
                        tables.outbox_events.c.tenant_id == kernel.principal.tenant_id
                    ).order_by(tables.outbox_events.c.seq))).mappings().all()
                # Reuse B9's evidence comparison: only relay export bookkeeping
                # may change; retain every immutable event identity and field.
                return dict(operation), [{key: value for key, value in event.items() if key != "exported_at"}
                                         for event in events]

            async def request_count(engine):
                async with engine.connect() as connection:
                    return (await connection.execute(select(tables.budget_scopes.c.model_requests).where(
                        tables.budget_scopes.c.kind == "root_run", tables.budget_scopes.c.key == run.run_id,
                        tables.budget_scopes.c.client_id == kernel.client_id,
                        tables.budget_scopes.c.tenant_id == kernel.principal.tenant_id))).scalar_one()

            kernel.restart_worker()
            # Worker readiness is not a reconciliation barrier. Wait for the
            # actual production scanner's durable terminal READ outcome.
            wait_for(lambda: kernel.progress_state(run.run_id)["operation_status"] == "failed",
                     what="interrupted approved READ reconciliation", child=kernel._child)
            assert kernel.progress_state(run.run_id) == {**before, "operation_status": "failed"}
            assert kernel.inspect(run.run_id).status.value == "interrupted"
            assert kernel.inspect(run.run_id).inspection.run.resume_requested is False
            assert kernel.effects("lookup_order") == 4
            failed, events = kernel._on_store(evidence)
            consumed = kernel.approval(approval)
            assert failed["receipt"] == {"version": 1, "destination": None, "model_result":
                "Approved read interrupted; a new call needs approval", "omitted": {}}
            assert failed["approval_id"] == approval and consumed.status.value == "consumed"
            for kind in ("operation.admitted", "operation.attempt", "operation.outcome", "tool.audited"):
                assert sum(event["type"] == kind for event in events) == 1
            [outcome] = [event for event in events if event["type"] == "operation.outcome"]
            assert outcome["payload"] == {"status": "failed", "kind": "no_effect_failure"}

            kernel.request_resume(run.run_id)
            continued = kernel.wait(run.run_id)
            continued_operation, continued_events = kernel._on_store(evidence)
            assert (continued.status.value, continued.limit_reason) == ("limit_reached", LimitReason.MODEL_REQUESTS), {
                "status": continued.status.value, "limit_reason": continued.limit_reason,
                "effects": kernel.effects("lookup_order"),
                "tool_calls": kernel.frontier(run.run_id).tool_calls_counted,
                "model_requests": kernel._on_store(request_count),
                "progress": kernel.progress_state(run.run_id),
                "operation": {name: continued_operation[name] for name in
                    ("op_id", "tool_call_id", "approval_id", "status", "receipt")},
                "events": [{name: event[name] for name in ("event_id", "type", "attempt_id")}
                           for event in continued_events],
                "original_evidence_unchanged": (continued_operation, continued_events) == (failed, events),
            }
            # The failed fifth result breaks the identical-success streak;
            # the four remaining ordinary READ calls complete without replaying it.
            # reserves the tenth/last allowed request for the step summary.
            assert kernel._on_store(request_count) == 10
            assert kernel.effects("lookup_order") == 8
            assert kernel.frontier(run.run_id).tool_calls_counted == 9
            assert kernel._on_store(evidence) == (failed, events)
            assert kernel.approval(approval) == consumed
        else:
            kernel.restart_worker()
            kernel.request_resume(run.run_id)
            assert kernel.wait(run.run_id).status.value == "waiting_approval"
            assert kernel.effects("lookup_order") == 8
            assert kernel.frontier(run.run_id).tool_calls_counted == 9
    finally:
        kernel.close()
