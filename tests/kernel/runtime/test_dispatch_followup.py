"""03.11: uncertainty is evidence, and every observation/action is governed."""
from __future__ import annotations

import pytest
from dataclasses import replace
from datetime import timedelta
from sqlalchemy import update, text

from agentogami.contracts import ApprovalStatus, EffectClass, LookupAbsent, LookupFound, LookupIndeterminate, ToolOutcome
from agentogami.testing.fakes import FakeConnector
from agentogami.testing.reference.writes import DESTINATION, lookup as fixture_lookup
from test_dispatch_admission import write_rig, resume
from test_runtime_approval_resume import decide
from agentogami.kernel.state import tables, SqlUnitOfWork, SqlUnitOfWorkFactory
from agentogami.kernel.policy import scope_of
from execute_harness import committed
from agentogami.testing.census import ToolCensus, Minted, Redeemed
import ask_probe_tools

pytestmark = pytest.mark.postgres


def uncertain_rig(db, monkeypatch, effect, *, failure="timeout", point="F3", lookup="found", change=None):
    destination = FakeConnector(effect.name if effect in (EffectClass.WRITE_IDEMPOTENT,
        EffectClass.WRITE_RECONCILABLE) else "WRITE_UNSAFE")
    calls = []

    async def before_call(context):
        rows = await committed(context.deps.engine,
            "SELECT e.attempt_id, r.status FROM outbox_events e LEFT JOIN reservations r USING (attempt_id) "
            "WHERE e.op_id=:o AND e.type='operation.attempt'", {"o": calls[0][1].prepared.op_id})
        assert len(rows) == len(calls)
        assert all(row["status"] in (None, "held") for row in rows)
        context.deps.seen.append(("attempt-visible", len(calls)))

    async def body(action, context):
        calls.append(("send", action))
        transport = DESTINATION.get()
        if transport is not None:
            # The real F3 checker owns reply loss and its committed-attempt
            # witness; retain this callback and substitute only the transport.
            receipt = await transport.send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        await before_call(context)
        if len(calls) == 1:
            if point == "F3":
                await destination.send(dict(action.prepared.args), key=action.idempotency_key)
            if change is not None:
                await change(rig, action, context)
            if failure == "busy":
                from agentogami.kernel.state.advisory import LockBusy
                raise LockBusy()
            raise TimeoutError("response lost") if failure == "timeout" else RuntimeError("unexpected transport error")
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="saved")

    async def observe(key, context):
        calls.append(("lookup", key))
        if DESTINATION.get() is not None:
            return await fixture_lookup(key, context)
        await before_call(context)
        result = await destination.lookup_outcome(key)
        if lookup == "error":
            raise RuntimeError("lookup unavailable")
        if lookup == "indeterminate":
            return LookupIndeterminate(reason="still processing")
        if result.status == "found":
            return LookupFound(receipt=result.receipt)
        return LookupAbsent()

    rig, authority = write_rig(db, monkeypatch, body=body, paid=True)
    rig.observer = ToolCensus()
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={
        "effect": effect, "lookup_outcome": observe if effect is EffectClass.WRITE_RECONCILABLE else None,
        "idempotency_window_s": 60.0})
    # Retain write_rig's callback, transport and reviewed inputs with the final declaration.
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={
        "spec": declaration, "fixtures": tuple(replace(fixture, spec=declaration)
                                                for fixture in binding.fixtures)}))
    return rig, authority, destination, calls


@pytest.mark.parametrize("effect,kinds,status", [
    (EffectClass.WRITE_IDEMPOTENT, ("send", "send"), "succeeded"),
    (EffectClass.WRITE_RECONCILABLE, ("send", "lookup"), "succeeded"),
    (EffectClass.WRITE_UNSAFE, ("send",), "unknown"),
])
def test_followup_exact_callback_f3_keeps_effect_and_attempt_evidence(
    runtime_db, pg_schema, monkeypatch, effect, kinds, status,
):
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.reference import writes

    # The F3 host uses its own real identities, not the rig-only authority.
    with monkeypatch.context() as constructor:
        _, _, destination, calls = uncertain_rig(runtime_db, constructor, effect)
        binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", binding)
    [fixture] = binding.fixtures
    assert fixture.spec == binding.spec and fixture.callback is binding.fn
    assert (fixture.args, fixture.resource_key, fixture.payload) == ({"key": "0"}, "probe:0", {"key": "0"})
    client = writes.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = ["ask_probe_tools"]
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    deployment = client.deploy.model_dump(mode="json")
    deployment["identity"]["tokens"][0]["scopes"] = ["tools.write"]
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [checked] = registered_fixtures(composition)
        assert checked is fixture
        proof = lost_response(composition, pg_schema, checked)
    assert checked_evidence(proof) and proof.calls == kinds and proof.effects == 1 and proof.status == status
    assert len(proof.attempt_ids) == len(set(proof.attempt_ids)) == len(kinds)
    assert tuple(kind for kind, _ in calls) == kinds
    sends = [action for kind, action in calls if kind == "send"]
    assert len({action.idempotency_key for action in sends}) == 1
    assert not destination.calls, "F3 proof must bind the original callback's transport"


def run_approved(rig):
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    events = [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]
    assert rig.probe.seen == [("attempt-visible", n + 1) for n in range(len(events))]
    minted = [e.token for e in rig.observer.of(Minted)]
    redeemed = [e.token for e in rig.observer.of(Redeemed)]
    assert minted == redeemed and len(set(minted)) == len(events)
    return run_id


@pytest.mark.parametrize("effect", [EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE,
                                     EffectClass.WRITE_UNSAFE])
@pytest.mark.parametrize("failure", ["timeout", "exception"])
@pytest.mark.parametrize("point", ["F2", "F3"])
def test_uncertain_write_never_failed_retries_are_attempts(runtime_db, monkeypatch, effect, failure, point):
    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch, effect, failure=failure, point=point)
    run_id = run_approved(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    safe = effect in (EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE)
    assert operation["status"] == ("succeeded" if safe else "unknown")
    attempts = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    expected = 3 if effect is EffectClass.WRITE_RECONCILABLE and point == "F2" else 2 if safe else 1
    assert len(calls) == len(attempts) == expected
    assert len({event["attempt_id"] for event in attempts}) == expected
    [final] = [event for event in rig.events(run_id) if event["type"] == "operation.outcome"]
    assert final["attempt_id"] == attempts[-1]["attempt_id"]
    assert {event["op_id"] for event in attempts} == {operation["op_id"]}
    assert destination.effect_count() == (1 if safe or point == "F3" else 0)
    sends = [action for kind, action in calls if kind == "send"]
    assert len({action.idempotency_key for action in sends}) == 1
    assert len({action.prepared.digest for action in sends}) == 1
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose IN ('tool','lookup')", {"r": run_id})
    assert len(reservations) == expected
    first = next(row for row in reservations if row["attempt_id"] == attempts[0]["attempt_id"])
    assert first["status"] == "held" and first["held"] == 19
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "consumed"


@pytest.mark.parametrize("change_kind", ["cancel", "deadline", "policy", "authority"])
@pytest.mark.parametrize("point", ["F2", "F3"])
def test_lookup_admitted_after_cancel_resend_refused(runtime_db, monkeypatch, change_kind, point):
    changed = []
    async def change(rig, action, context):
        async with SqlUnitOfWorkFactory(context.deps.engine)(scope_of(rig.principal())) as uow:
            if change_kind == "cancel":
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == action.prepared.call_key[0])
                    .values(cancel_requested=True))
            elif change_kind == "deadline":
                rig.clock.advance((rig.deadline - rig.clock()).total_seconds())
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == action.prepared.call_key[0])
                    .values(lease_expires_at=rig.clock() + timedelta(seconds=120)))
        if change_kind == "authority":
            authority.missing = True
        if change_kind == "policy":
            from agentogami.kernel.policy.revisions import record_revision
            from agentogami.contracts import PolicySpec
            raw = rig.agent.policy.model_dump(mode="json")
            raw["controls"] = [{"mode": "emergency_stop"}]
            async with SqlUnitOfWorkFactory(context.deps.engine)(scope_of(rig.principal())) as uow:
                await record_revision(uow, rig.client_id, PolicySpec.model_validate(raw),
                                      author="operator", effective_at=rig.clock())
        changed.append(change_kind)

    rig, authority, destination, calls = uncertain_rig(runtime_db, monkeypatch,
        EffectClass.WRITE_RECONCILABLE, point=point, change=change)
    run_id = run_approved(rig)
    assert changed == [change_kind]
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert [kind for kind, _ in calls] == ["send", "lookup"]
    assert operation["status"] == ("succeeded" if point == "F3" else "failed")
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose IN ('tool','lookup')", {"r": run_id})
    assert sorted((r["purpose"], r["status"]) for r in reservations) == [("lookup", "settled"), ("tool", "held")]


@pytest.mark.parametrize("lookup", ["indeterminate", "error"])
def test_followup_unreadable_lookup_retains_uncertainty_and_usage(runtime_db, monkeypatch, lookup):
    rig, _, _, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_RECONCILABLE, lookup=lookup)
    run_id = run_approved(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown"
    assert [kind for kind, _ in calls] == ["send", "lookup"]
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose='lookup'", {"r": run_id})
    assert reservation["status"] == ("held" if lookup == "error" else "settled")


@pytest.mark.parametrize("age", [59.999, 60.0, 60.001])
def test_followup_resend_uses_original_retention_window(runtime_db, monkeypatch, age):
    # Change clock between admission and first invocation, extending lease to
    # keep the expiry under test separate from worker ownership.
    async def elapsed(rig, action, context):
        rig.clock.advance(seconds=age)
        async with SqlUnitOfWorkFactory(context.deps.engine)(scope_of(rig.principal())) as uow:
            await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == action.prepared.call_key[0])
                .values(lease_expires_at=rig.clock() + timedelta(seconds=120)))

    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_IDEMPOTENT, change=elapsed)
    run_id = run_approved(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == ("succeeded" if age < 60 else "unknown")
    assert len(calls) == (2 if age < 60 else 1)
    assert destination.effect_count() == 1


@pytest.mark.parametrize("effect", [EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE])
def test_followup_budget_denial_holds_original_unknown_usage(runtime_db, monkeypatch, effect):
    async def change(rig, action, context):
        async with SqlUnitOfWorkFactory(context.deps.engine)(scope_of(rig.principal())) as uow:
            await uow.session.execute(update(tables.budget_scopes).where(tables.budget_scopes.c.key == action.prepared.call_key[0])
                .values(allowance=0))
    rig, _, _, calls = uncertain_rig(runtime_db, monkeypatch, effect, change=change)
    run_id = run_approved(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown" and len(calls) == 1
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose IN ('tool','lookup')", {"r": run_id})
    assert reservation["status"] == "held" and reservation["held"] == 19


def test_followup_window_expiring_while_policy_waits_refuses_resend(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch import followup
    async def extend(rig, action, context):
        async with SqlUnitOfWorkFactory(context.deps.engine)(scope_of(rig.principal())) as uow:
            await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == action.prepared.call_key[0])
                .values(lease_expires_at=rig.clock() + timedelta(seconds=120)))
    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_IDEMPOTENT, change=extend)
    read = followup.current_revision
    async def after_wait(uow):
        revision = await read(uow)
        rig.clock.advance(60)
        return revision
    monkeypatch.setattr(followup, "current_revision", after_wait)
    run_id = run_approved(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown" and len(calls) == 1
    assert destination.effect_count() == 1


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
@pytest.mark.parametrize("effect", [EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE])
def test_followup_unacknowledged_commit_never_invokes(runtime_db, monkeypatch, fault, effect):
    from sqlalchemy import select, func
    from agentogami.contracts import StateUnavailable
    rig, _, _, calls = uncertain_rig(runtime_db, monkeypatch, effect)
    first = rig.execute()
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    exit_unit = SqlUnitOfWork.__aexit__
    injected = []
    async def end(uow, kind, error, tb):
        n = 0
        if kind is None and not injected:
            n = await uow.session.scalar(select(func.count()).select_from(tables.reservations).where(
                tables.reservations.c.run_id == run_id, tables.reservations.c.purpose.in_(["tool", "lookup"])))
        if n == 2:
            injected.append(True)
            if fault == "rollback":
                error = StateUnavailable(commit_unknown=False)
                await exit_unit(uow, type(error), error, error.__traceback__)
                raise error
        result = await exit_unit(uow, kind, error, tb)
        if n == 2:
            raise StateUnavailable(commit_unknown=True)
        return result
    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
    with pytest.raises(StateUnavailable):
        resume(rig, run_id)
    assert injected and len(calls) == 1
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "admitted"
    events = [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]
    assert len(events) == (2 if fault == "lost_ack" else 1)
    assert all(r["status"] == "held" for r in runtime_db.rows("reservations",
        "run_id=:r AND purpose IN ('tool','lookup')", {"r": run_id}))


@pytest.mark.parametrize("stale", ["generation", "lease"])
@pytest.mark.parametrize("paid", [True, False])
def test_followup_observation_requires_current_generation_and_lease(runtime_db, monkeypatch, stale, paid):
    from agentogami.contracts import StaleGeneration
    async def change(rig, action, context):
        values = {"generation": tables.runs.c.generation + 1} if stale == "generation" else {"lease_expires_at": rig.clock()}
        async with SqlUnitOfWorkFactory(context.deps.engine)(scope_of(rig.principal())) as uow:
            await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == action.prepared.call_key[0]).values(**values))
    rig, _, _, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_RECONCILABLE, change=change)
    if not paid:
        binding = ask_probe_tools.write
        declaration = binding.spec.model_copy(update={"cost": None})
        monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={
            "spec": declaration, "fixtures": tuple(replace(fixture, spec=declaration)
                                                    for fixture in binding.fixtures)}))
    first = rig.execute()
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    with pytest.raises(StaleGeneration):
        resume(rig, run_id)
    assert len(calls) == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1


@pytest.mark.parametrize("tamper", ["args", "preconditions", "op_id", "version", "principal"])
def test_followup_refuses_foreign_or_changed_admitted_binding(runtime_db, monkeypatch, tamper):
    from dataclasses import replace
    from agentogami.contracts import GuardViolation
    from agentogami.kernel.dispatch import followup
    rig, _, _, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_RECONCILABLE)
    admit = followup.admit_followup
    async def attack(service, deps, prepared, tool, original, **kwargs):
        if tamper == "version":
            tool = tool.model_copy(update={"version": "foreign-v2"})
        elif tamper == "principal":
            original = replace(original, operation=original.operation.model_copy(update={"tenant_id": "foreign"}))
        else:
            changed = {"args": {"key": "foreign"}, "preconditions": {"version": "foreign"}, "op_id": "foreign"}[tamper]
            prepared = prepared.model_copy(update={tamper: changed})
        return await admit(service, deps, prepared, tool, original, **kwargs)
    monkeypatch.setattr(followup, "admit_followup", attack)
    first = rig.execute()
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    with pytest.raises(GuardViolation):
        resume(rig, run_id)
    assert len(calls) == 1
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "admitted"
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1


def test_followup_policy_transaction_lock_lasts_through_attempt_commit(runtime_db, monkeypatch):
    from sqlalchemy import select, func
    from agentogami.kernel.policy.revisions import lock_name
    from agentogami.kernel.state.advisory import advisory_key
    rig, _, _, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_IDEMPOTENT)
    first = rig.execute()
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    exit_unit = SqlUnitOfWork.__aexit__
    observed = []
    async def try_publish():
        async with rig.probe.engine.begin() as connection:
            return await connection.scalar(text("SELECT pg_try_advisory_xact_lock(CAST(:key AS bigint))"),
                {"key": advisory_key(lock_name(rig.client_id))})
    async def end(uow, kind, error, tb):
        n = 0
        if kind is None and not observed:
            n = await uow.session.scalar(select(func.count()).select_from(tables.reservations).where(
                tables.reservations.c.run_id == run_id, tables.reservations.c.purpose == "tool"))
        if n == 2:
            observed.append(await try_publish())
        result = await exit_unit(uow, kind, error, tb)
        if n == 2:
            observed.append(await try_publish())
        return result
    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
    resume(rig, run_id)
    assert observed == [False, True] and len(calls) == 2


@pytest.mark.parametrize("effect", [EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE])
@pytest.mark.parametrize("failure", ["busy", "timeout"])
def test_a_busy_original_failure_waits_its_backoff_before_the_followup(runtime_db, monkeypatch, effect, failure):
    """Re-look I-1(b) of reference run 9's hang fix: a write whose failure was a bounded lock wait that ran out
    (`state.advisory.busy`) is followed up only after `busy_retry_delay(1)` (2 s plus up to half again of jitter), so
    the lookup and the resend do not meet the same held lock at once; any other failure is followed up at once.
    Plant: the follow-up resends with no wait (the code before this fix)."""
    import agentogami.kernel.dispatch.followup as followup
    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch, effect, failure=failure, point="F2")
    waits = []

    async def recorded(delay):
        waits.append((delay, len(calls)))

    monkeypatch.setattr(followup, "_sleep", recorded, raising=False)
    run_id = run_approved(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded"
    if failure == "busy":
        [(delay, sent)] = waits
        assert 2.0 <= delay <= 3.0 and sent == 1, waits   # after the failed send, before the lookup or the resend
    else:
        assert waits == []


def test_the_busy_backoff_never_reaches_the_runs_time_left(runtime_db, monkeypatch):
    """Review F5 of the hang fix (79158cdf): the backoff (2 to 3 s) waits inside the run, so it is capped at half of the time
    the run has left, and the follow-up keeps the rest. Here 1 s is left: the wait is at most 0.5 s.
    Plant: the uncapped `busy_retry_delay(1)`."""
    import agentogami.kernel.dispatch.followup as followup
    from agentogami.kernel.budget import Budget
    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_IDEMPOTENT, failure="busy", point="F2")
    remaining = Budget.remaining

    async def one_second_left(self, uow, run_id):
        return replace(await remaining(self, uow, run_id), time_left_s=1.0)

    monkeypatch.setattr(Budget, "remaining", one_second_left)
    waits = []

    async def recorded(delay):
        waits.append((delay, len(calls)))

    monkeypatch.setattr(followup, "_sleep", recorded, raising=False)
    run_id = run_approved(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded"
    [(delay, sent)] = waits
    assert 0 < delay <= 0.5 and sent == 1, waits


def test_a_cancel_during_the_busy_backoff_commits_the_uncertain_outcome_first_then_propagates(runtime_db, monkeypatch):
    """Review F5 of the hang fix (79158cdf): a cancel that lands while the follow-up waits its backoff must not leave the
    original attempt `admitted` with nothing recorded: the UNCERTAIN outcome is committed first (the operation is
    `unknown`, I7), and only then does the cancellation propagate. No lookup and no resend follow it.
    Plant: the sleep left unguarded (the cancellation skips the commit)."""
    import asyncio
    import agentogami.kernel.dispatch.followup as followup
    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch, EffectClass.WRITE_IDEMPOTENT, failure="busy", point="F2")

    async def cancelled(delay):
        raise asyncio.CancelledError()

    monkeypatch.setattr(followup, "_sleep", cancelled, raising=False)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    with pytest.raises(BaseException) as raised:
        resume(rig, run_id)
    assert isinstance(raised.value, asyncio.CancelledError) or "CancelledError" in repr(raised.value), repr(raised.value)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown", operation["status"]
    assert [kind for kind, _ in calls] == ["send"], "no lookup and no resend after the cancel"
