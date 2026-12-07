"""03.08 lifecycle: real SDK frontier, PostgreSQL, scanner and terminal transactions."""

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import update

from agentogami.hosts.scanner import Scanner
from agentogami.kernel.state import tables
from test_runtime_ask import asking_rig

pytestmark = pytest.mark.postgres


def scan(rig, run_id, *, execute=False, cancel=False):
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if cancel:
                await runtime.cancel(run_id, rig.principal())
            else:
                await Scanner(runtime).scan_once()
            if execute:
                [lease] = await runtime.claim("expiry-worker", 1)
                await runtime.execute(lease)
    rig.db.run(go)


@pytest.mark.parametrize("ending", ["expiry", "deadline", "cancel"])
def test_expiry_version_change_and_terminal_supersede_pending(runtime_db, ending):
    rig = asking_rig(runtime_db, expires="1s")
    outcome = rig.execute()
    assert outcome.error is None
    run_id = outcome.lease.run_id
    before = runtime_db.run_row(run_id)
    if ending == "expiry":
        rig.clock.advance(2)
    elif ending == "deadline":
        rig.clock.now = rig.deadline + timedelta(seconds=1)
    scan(rig, run_id, cancel=ending == "cancel")
    if ending == "expiry":
        assert runtime_db.run_row(run_id)["resume_requested"] is True
        scan(rig, run_id, execute=True)
    result = rig.result(run_id)
    assert result.status.value == {"expiry": "completed", "deadline": "limit_reached", "cancel": "cancelled"}[ending]
    assert result.pending_approvals == ()
    assert result.limit_reason == ("deadline" if ending == "deadline" else None)
    assert rig.probe.looked == []
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert approval["status"] == ("expired" if ending == "expiry" else "superseded")
    assert operation["status"] == "rejected"
    assert runtime_db.run_row(run_id)["policy_denials"] == 0
    if ending != "expiry":
        assert runtime_db.run_row(run_id)["active_time_s"] == before["active_time_s"]


def test_expiry_waits_for_last_pending_approval(runtime_db):
    rig = asking_rig(runtime_db, calls=2, expires="1s")
    outcome = rig.execute()
    run_id = outcome.lease.run_id
    rows = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.approval_id == rows[1]["approval_id"])
                       .values(expires_at=rig.clock() + timedelta(seconds=10)))
    rig.clock.advance(2)
    scan(rig, run_id)
    assert sorted(a["status"] for a in runtime_db.rows("approvals", "run_id=:r", {"r": run_id})) == ["expired", "pending"]
    assert runtime_db.run_row(run_id)["resume_requested"] is False
    rig.clock.advance(9)
    scan(rig, run_id, execute=True)
    assert rig.result(run_id).status.value == "completed"
    assert rig.probe.looked == [] and runtime_db.run_row(run_id)["policy_denials"] == 0


@pytest.mark.parametrize("tamper", [False, True])
def test_changed_tool_supersession_cannot_execute_or_weaken_binding(runtime_db, monkeypatch, tamper):
    import runtime_probe_tools
    from execute_harness import LOOK

    rig = asking_rig(runtime_db)
    outcome = rig.execute()
    run_id = outcome.lease.run_id
    original = runtime_probe_tools.look
    monkeypatch.setattr(runtime_probe_tools, "look", original.model_copy(update={
        "spec": original.spec.model_copy(update={"version": "2"})}))
    if tamper:
        runtime_db.execute(update(tables.operations).where(tables.operations.c.run_id == run_id)
                           .values(digest="f" * 64))
        runtime_db.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id)
                           .values(digest="f" * 64))
    # Keep database reads independent from the boot transaction.
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            assembled = await runtime._assembler.assemble(runtime._spec_ref)
            registry = runtime._assembler._entry(assembled.engine).kernel.registry
            assert registry.resolve(LOOK).version == "2"
            await runtime.sweep_approvals(tool_version=lambda name: registry.resolve(name).version if registry.resolve(name) else None)
            leases = await runtime.claim("version-worker", 1)
            if tamper:
                assert leases == []
            elif leases:
                await runtime.execute(leases[0])
    runtime_db.run(go)
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "superseded"
    assert rig.probe.looked == []
    assert rig.result(run_id).status.value == ("waiting_approval" if tamper else "completed")


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_approval_expiry_retries_after_rollback_or_lost_wakeup(runtime_db, monkeypatch, fault):
    from sqlalchemy import select
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.state import SqlUnitOfWork

    rig = asking_rig(runtime_db, expires="1s")
    run_id = rig.execute().lease.run_id
    rig.clock.advance(2)
    original = SqlUnitOfWork.__aexit__
    reached = []

    async def fail(uow, kind, error, tb):
        expired = False
        if kind is None and not reached:
            expired = (await uow.session.execute(select(tables.approvals.c.status).where(
                tables.approvals.c.run_id == run_id))).scalar_one_or_none() == "expired"
        if expired:
            reached.append(True)
            if fault == "rollback":
                failure = RuntimeError("expiry transaction rolls back")
                await original(uow, type(failure), failure, failure.__traceback__)
                raise failure
        result = await original(uow, kind, error, tb)
        if expired:
            raise StateUnavailable(commit_unknown=True)
        return result

    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", fail)
    scan(rig, run_id)
    assert reached == [True]
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == ("pending" if fault == "rollback" else "expired")
    assert runtime_db.run_row(run_id)["resume_requested"] is False
    scan(rig, run_id, execute=True)
    assert rig.result(run_id).status.value == "completed"
    assert rig.probe.looked == []
    assert len([e for e in rig.events(run_id) if e["type"] == "run.resume_requested"]) == 1


@pytest.mark.parametrize("status", ["admitted", "unknown"])
def test_terminal_approval_closure_preserves_unresolved_effects(runtime_db, status):
    from agentogami.contracts import ApprovalStatus
    from test_runtime_approval_resume import decide

    rig = asking_rig(runtime_db, calls=2)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    ops = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    runtime_db.execute(update(tables.operations).where(tables.operations.c.op_id == ops[0]["op_id"])
        .values(status=status, generation=1, admitted_at=rig.clock(), idempotency_key="unresolved-effect"))
    before = runtime_db.rows("operations", "op_id=:o", {"o": ops[0]["op_id"]})
    scan(rig, run_id, cancel=True)
    assert runtime_db.rows("operations", "op_id=:o", {"o": ops[0]["op_id"]}) == before
    assert runtime_db.rows("operations", "op_id=:o", {"o": ops[1]["op_id"]})[0]["status"] == "rejected"
    assert {a["status"] for a in runtime_db.rows("approvals", "run_id=:r", {"r": run_id})} == {"approved"}
    assert runtime_db.run_row(run_id)["policy_denials"] == 0


def test_expired_progress_deadline_retains_first_durable_stop(runtime_db, monkeypatch):
    from test_approved_progress_restart import progress_rig

    rig, _, run_id = progress_rig(runtime_db, monkeypatch)
    rig.clock.now = rig.deadline + timedelta(seconds=1)
    scan(rig, run_id)
    result = rig.result(run_id)
    assert result.status.value == "limit_reached" and result.limit_reason.value == "no_progress"
    assert result.pending_approvals == () and len(rig.probe.looked) == 4


@pytest.mark.parametrize("contender", ["scanner", "decision", "cancel", "claim"])
def test_approval_expiry_serializes_with_decision_cancel_and_claim(runtime_db, monkeypatch, contender):
    import asyncio
    import runtime_probe_tools
    from agentogami.kernel.policy import approval_lifecycle
    from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionConflict
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from runtime_harness import new_id, wait_until_one_waits_on_a_lock
    from test_dispatch_admission import Authority

    rig = asking_rig(runtime_db, expires="1s")
    run_id = rig.execute().lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    rig.clock.advance(2)
    original = approval_lifecycle.set_approval_status
    tag = new_id("approval-race")

    async def race(engine):
        held, release = asyncio.Event(), asyncio.Event()

        async def gate(*args, **kwargs):
            changed = await original(*args, **kwargs)
            if not held.is_set():
                held.set()
                await asyncio.wait_for(release.wait(), 10)
            return changed

        monkeypatch.setattr(approval_lifecycle, "set_approval_status", gate)
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), Authority(rig),
                tools=[runtime_probe_tools.look.spec], clock=rig.clock, approvals_decided=runtime.approvals_decided)
            first = asyncio.create_task(runtime.sweep_approvals())
            await asyncio.wait_for(held.wait(), 10)
            if contender == "claim":
                # The pre-COMMIT expiry is invisible and has no durable wake-up.
                assert await runtime.claim("too-early", 1) == []
                release.set()
                await first
            else:
                action = {
                    "scanner": lambda: runtime.sweep_approvals(),
                    "cancel": lambda: runtime.cancel(run_id, rig.principal()),
                    "decision": lambda: service.decide(approval["approval_id"],
                        rig.principal().model_copy(update={"subject_id": "reviewer"}), "approve", 0),
                }[contender]
                second = asyncio.create_task(action())
                try:
                    await wait_until_one_waits_on_a_lock(engine, tag)
                finally:
                    release.set()
                answers = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 10)
                if contender == "decision":
                    assert isinstance(answers[1], DecisionConflict)
                else:
                    assert answers == [None, None]
            groups = await asyncio.gather(runtime.claim("one", 1), runtime.claim("two", 1))
            leases = [lease for group in groups for lease in group]
            assert len(leases) == (0 if contender == "cancel" else 1)
            if leases:
                await runtime.execute(leases[0])
    runtime_db.run(race, application_name=tag)
    assert rig.probe.looked == []
    assert rig.result(run_id).status.value == ("cancelled" if contender == "cancel" else "completed")
    [row] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert row["status"] == "expired" and row["revision"] == 1


@pytest.mark.parametrize("decision", ["deny", "request_changes"])
def test_reviewer_decision_wins_before_expiry_without_denial_budget(runtime_db, decision):
    import runtime_probe_tools
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from test_dispatch_admission import Authority

    rig = asking_rig(runtime_db, expires="1s")
    run_id = rig.execute().lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), Authority(rig),
                tools=[runtime_probe_tools.look.spec], clock=rig.clock, approvals_decided=runtime.approvals_decided)
            await service.decide(approval["approval_id"],
                rig.principal().model_copy(update={"subject_id": "reviewer"}), decision, 0, "Human instructions.")
            rig.clock.advance(2)
            await Scanner(runtime).scan_once()
            [lease] = await runtime.claim("decision-worker", 1)
            await runtime.execute(lease)
    runtime_db.run(go)
    assert rig.result(run_id).status.value == "completed"
    assert rig.probe.looked == [] and runtime_db.run_row(run_id)["policy_denials"] == 0
    assert "Human instructions." in rig.census.requests[-1].body.decode()
    [row] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert row["status"] == ("denied" if decision == "deny" else "superseded")
    assert row["revision"] == 1


@pytest.mark.parametrize("neighbor_scope", ["client", "tenant"])
def test_terminal_approval_closure_rolls_back_all_rows_and_is_scoped(runtime_db, monkeypatch, neighbor_scope):
    from agentogami.kernel.dispatch.pending_actions import PendingActions

    rig = asking_rig(runtime_db)
    neighbor = asking_rig(runtime_db)
    if neighbor_scope == "tenant":
        neighbor.client_id = rig.client_id
        neighbor.principal = lambda: rig.principal().model_copy(update={"tenant_id": "another-tenant"})
    run_id, other = rig.execute().lease.run_id, neighbor.execute().lease.run_id
    before_run = runtime_db.run_row(run_id)
    before_approvals = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    before_ops = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    before_other = runtime_db.run_row(other), runtime_db.rows("approvals", "run_id=:r", {"r": other})
    original = PendingActions.reject_pending

    async def broken(self, uow, target):
        await original(self, uow, target)
        raise RuntimeError("terminal closure before COMMIT")

    monkeypatch.setattr(PendingActions, "reject_pending", broken)
    with pytest.raises(RuntimeError, match="before COMMIT"):
        scan(rig, run_id, cancel=True)
    assert runtime_db.run_row(run_id) == before_run
    assert runtime_db.rows("approvals", "run_id=:r", {"r": run_id}) == before_approvals
    assert runtime_db.rows("operations", "run_id=:r", {"r": run_id}) == before_ops
    monkeypatch.setattr(PendingActions, "reject_pending", original)
    scan(rig, run_id, cancel=True)
    assert (runtime_db.run_row(other), runtime_db.rows("approvals", "run_id=:r", {"r": other})) == before_other


@pytest.mark.parametrize("unresolved", ["admitted", "unknown"])
def test_waiting_approval_deadline_never_ends_unresolved_operation(runtime_db, unresolved):
    rig = asking_rig(runtime_db, calls=2)
    run_id = rig.execute().lease.run_id
    ops = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    runtime_db.execute(update(tables.operations).where(tables.operations.c.op_id == ops[0]["op_id"])
        .values(status=unresolved, generation=1, admitted_at=rig.clock(), idempotency_key="still-unresolved"))
    rig.clock.now = rig.deadline + timedelta(seconds=1)
    scan(rig, run_id)
    assert runtime_db.run_row(run_id)["status"] == "waiting_approval"
    assert runtime_db.run_row(run_id)["resume_requested"] is False
    assert runtime_db.rows("operations", "op_id=:o", {"o": ops[0]["op_id"]})[0]["status"] == unresolved


def test_expiry_between_ask_commit_and_waiting_transition_keeps_wakeup(runtime_db, monkeypatch):
    from agentogami.kernel.runtime import Runtime

    rig = asking_rig(runtime_db, expires="1s")
    original = Runtime._end
    observed = []

    async def race(runtime, step, status, result, **kwargs):
        if status.value == "waiting_approval" and not observed:
            observed.append(True)
            rig.clock.advance(2)
            await runtime.sweep_approvals()
        return await original(runtime, step, status, result, **kwargs)

    monkeypatch.setattr(Runtime, "_end", race)
    outcome = rig.execute()
    assert outcome.error is None and observed == [True]
    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["resume_requested"] is True
    scan(rig, run_id, execute=True)
    assert rig.result(run_id).status.value == "completed" and rig.probe.looked == []


def test_boot_version_sweep_does_not_hide_failed_transaction(runtime_db, monkeypatch):
    from agentogami.kernel.policy import approval_lifecycle

    rig = asking_rig(runtime_db)
    run_id = rig.execute().lease.run_id
    original = approval_lifecycle.supersede_versions

    async def fail(*args):
        await original(*args)
        raise RuntimeError("version sweep before COMMIT")

    monkeypatch.setattr(approval_lifecycle, "supersede_versions", fail)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            with pytest.raises(RuntimeError, match="before COMMIT"):
                await runtime.sweep_approvals(tool_version=lambda name: "2")
    runtime_db.run(go)
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "pending" and approval["revision"] == 0
