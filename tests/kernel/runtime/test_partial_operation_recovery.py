"""D178: real admitted operation, recovered scanner, and partial remote effects."""
import asyncio
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import select, update

from agentogami import contracts as c
from agentogami.kernel.state import tables, SqlUnitOfWork
from agentogami.kernel.state.repositories import run_from_row
from agentogami.kernel.policy import scope_of
from agentogami.testing.reference.writes import DESTINATION, lookup as fixture_lookup
from execute_harness import committed
from test_dispatch_admission import write_rig, write_fixture
from test_operation_reconciliation import admitted_write, recovery
import ask_probe_tools

pytestmark = pytest.mark.postgres
PARTIAL = {"repository": "owner/repo", "branch": "work", "base_branch": "main",
           "base": "a" * 40, "head": "b" * 40, "tree": "c" * 40, "completed_phase": "branch"}


def partial_answer(operation, *, attack=None):
    cls = getattr(c, "LookupResumable", None)
    if cls is None:
        return c.LookupIndeterminate(reason="partial continuation not implemented")
    value = {"op_id": operation["op_id"], "digest": operation["digest"], "receipt": PARTIAL}
    if attack == "op_id":
        value["op_id"] = "another-operation"
    elif attack == "digest":
        value["digest"] = "0" * 64
    elif attack == "oversized":
        value["receipt"] = {"blob": "x" * 65536}
    elif attack == "envelope_overflow":
        value["receipt"] = {"blob": "x" * 65490}
    elif attack == "malformed":
        value["receipt"] = {"not_json": object()}
    elif attack == "empty":
        value["receipt"] = {}
    elif attack == "substituted":
        value["receipt"] = {**PARTIAL, "branch": "different-work"}
    return cls.model_construct(**value) if attack else cls(**value)


def partial_rig(db, monkeypatch, *, after_lookup=None, result="success", attack=None, pause=None,
                initial=False):
    sends, observations = [], []

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return c.ToolOutcome.success(receipt=receipt, model_result="ok")
        [stored] = await committed(context.deps.engine,
            "SELECT * FROM operations WHERE op_id=:o", {"o": action.prepared.op_id})
        if initial and stored["status"] == "admitted":
            raise TimeoutError("branch applied; final phase not started")
        assert stored["status"] == "unknown", "partial UNKNOWN must commit before continuation"
        assert stored["receipt"]["destination"] == PARTIAL
        attempts = await committed(context.deps.engine,
            "SELECT * FROM outbox_events WHERE op_id=:o AND type='operation.attempt' ORDER BY seq",
            {"o": action.prepared.op_id})
        assert len(attempts) >= 3 and attempts[-1]["attempt_id"] == action.reservation_id
        assert attempts[-1]["payload"]["purpose"] == "tool"
        sends.append(action)
        if pause:
            pause[0].set()
            await pause[1].wait()
        if result == "exception":
            raise RuntimeError("transport failed after branch publication")
        if result == "uncertain":
            return c.ToolOutcome.uncertain(receipt={"new": "unconfirmed"}, model_result="pending")
        if result == "no_effect":
            return c.ToolOutcome.no_effect_failure(model_result="no additional effect")
        return c.ToolOutcome.success(receipt={**PARTIAL, "number": 7}, model_result="created")

    async def observe(key, context):
        if DESTINATION.get() is not None:
            return await fixture_lookup(key, context)
        [operation] = await committed(context.deps.engine,
            "SELECT * FROM operations WHERE idempotency_key=:k", {"k": key})
        observations.append(operation)
        if after_lookup:
            await after_lookup(rig, operation, context)
        return partial_answer(operation, attack=attack(len(observations)) if callable(attack) else attack)

    rig, authority = write_rig(db, monkeypatch, body=body, paid=True)
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": c.EffectClass.WRITE_RECONCILABLE,
                                                 "lookup_outcome": observe})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    run_id, held = None, None
    if not initial:
        rig, run_id, held = admitted_write(db, monkeypatch, rig=rig)
    return rig, authority, run_id, held, sends, observations


async def scan(runtime, rig, run_id):
    rig.clock.advance(31)
    await runtime.recover(run_id)
    return await recovery(runtime, rig).reconcile_admitted(run_id)


def run_scan(db, rig, run_id):
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            return await scan(runtime, rig, run_id)
    return db.run(go)


def test_d178_scanner_partial_checkpoint_and_fresh_attempt(runtime_db, monkeypatch):
    rig, _, run_id, held, sends, observations = partial_rig(runtime_db, monkeypatch)
    approvals = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert run_scan(runtime_db, rig, run_id) == (), "verified partial operation must continue"
    assert len(sends) == len(observations) == 1
    action = sends[0]
    original = held["admitted"].operation
    assert action.generation > original.generation
    assert action.prepared == held["prepared"] and action.idempotency_key == original.idempotency_key
    assert action.reservation_id != held["admitted"].attempt_id
    assert runtime_db.rows("approvals", "run_id=:r", {"r": run_id}) == approvals
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "succeeded" and op["receipt"]["destination"]["number"] == 7


@pytest.mark.parametrize("refusal", ["cancel", "revoke", "deadline", "budget"])
def test_d178_partial_refusal_keeps_resource_block(runtime_db, monkeypatch, refusal):
    async def refuse(rig, operation, context):
        if refusal == "revoke":
            authority.missing = True
            return
        if refusal == "deadline":
            [run] = await committed(context.deps.engine, "SELECT deadline FROM runs WHERE run_id=:r",
                                    {"r": operation["run_id"]})
            rig.clock.advance((run["deadline"] - rig.clock()).total_seconds())
            return
        async with context.deps.engine.begin() as conn:
            if refusal == "budget":
                await conn.execute(update(tables.budget_scopes).where(
                    tables.budget_scopes.c.key == operation["run_id"]).values(allowance=0))
            else:
                values = {"cancel_requested": True}
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == operation["run_id"]).values(**values))
    rig, authority, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch, after_lookup=refuse)
    assert run_scan(runtime_db, rig, run_id) == (held["admitted"].operation.op_id,)
    assert not sends
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] == PARTIAL
    assert op["resource_key"] == "probe:0"


@pytest.mark.parametrize("result", ["no_effect", "exception", "uncertain"])
def test_d178_partial_continuation_failure_preserves_evidence(runtime_db, monkeypatch, result):
    rig, _, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch, result=result)
    assert run_scan(runtime_db, rig, run_id) == (held["admitted"].operation.op_id,)
    assert len(sends) == 1, "partial lookup must authorize one governed continuation"
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] == PARTIAL


@pytest.mark.parametrize("attack", ["op_id", "digest", "oversized", "envelope_overflow", "malformed", "empty"])
def test_d178_hostile_partial_lookup_cannot_authorize(runtime_db, monkeypatch, attack):
    rig, _, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch, attack=attack)
    assert run_scan(runtime_db, rig, run_id) == (held["admitted"].operation.op_id,)
    assert not sends
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] is None


@pytest.mark.parametrize("lost_ack", [False, True])
def test_d178_partial_checkpoint_commit_crash(runtime_db, monkeypatch, lost_ack):
    rig, _, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch)
    injected = []
    original = SqlUnitOfWork.__aexit__
    async def broken(uow, kind, error, tb):
        row = None
        if kind is None and not injected:
            row = (await uow.session.execute(select(tables.operations.c.status, tables.operations.c.receipt).where(
                tables.operations.c.op_id == held["admitted"].operation.op_id))).first()
        if row and row.status == "unknown" and row.receipt["destination"] == PARTIAL:
            injected.append(True)
            if lost_ack:
                await original(uow, kind, error, tb)
            else:
                failure = c.StateUnavailable(commit_unknown=False)
                await original(uow, type(failure), failure, None)
            raise c.StateUnavailable(commit_unknown=bool(lost_ack))
        return await original(uow, kind, error, tb)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            with monkeypatch.context() as fault:
                fault.setattr(SqlUnitOfWork, "__aexit__", broken)
                with pytest.raises(c.StateUnavailable):
                    await scan(runtime, rig, run_id)
            assert injected and not sends
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
    runtime_db.run(go)
    assert len(sends) == 1


def test_d178_late_no_effect_does_not_erase_committed_partial(runtime_db, monkeypatch):
    rig, _, run_id, held, _, _ = partial_rig(runtime_db, monkeypatch, result="no_effect")
    run_scan(runtime_db, rig, run_id)
    async def go(engine):
        from agentogami.kernel.dispatch.receipt import bounded_receipt
        from agentogami.kernel.state import SqlUnitOfWorkFactory
        service = held["service"]
        service.units, service.budget = SqlUnitOfWorkFactory(engine), rig.budget
        late = c.ToolOutcome.no_effect_failure(receipt={"new_phase": "not applied"}, model_result="no effect")
        await service.outcome(held["deps"], held["admitted"], late, bounded_receipt(late))
    runtime_db.run(go)
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] == PARTIAL
    late = [e for e in rig.events(run_id) if e["type"] == "operation.late_receipt"]
    assert late[-1]["payload"]["receipt"]["destination"] == {"new_phase": "not applied"}
    assert late[-1]["payload"]["conflict"] is True


def test_d178_real_scanner_fences_partial_unknown_from_original_worker(runtime_db, monkeypatch):
    from agentogami.hosts.scanner import Scanner
    from test_dispatch_admission import resume
    from test_runtime_approval_resume import decide
    async def revoke_once(rig, operation, context):
        if len(observations) == 1:
            authority.missing = True
    rig, authority, _, _, sends, observations = partial_rig(runtime_db, monkeypatch,
        initial=True, after_lookup=revoke_once)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, c.ApprovalStatus.APPROVED)
    resume(rig, run_id)
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] == PARTIAL
    assert not sends
    authority.missing = False
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            scanner = Scanner(runtime, reconcile=recovery(runtime, rig).reconcile_admitted)
            assert run_id in await runtime.reconciliation_candidates()
            await scanner.scan_once()
    runtime_db.run(go)
    assert len(sends) == 1, "host scanner must fence and continue partial UNKNOWN"
    assert sends[0].generation > op["generation"]


def test_d178_reobserved_absence_cannot_erase_or_resend_partial(runtime_db, monkeypatch):
    rig, _, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch, result="no_effect")
    run_scan(runtime_db, rig, run_id)
    binding = ask_probe_tools.write
    async def absent(key, context):
        if DESTINATION.get() is not None:
            return await fixture_lookup(key, context)
        return c.LookupAbsent()
    declaration = binding.spec.model_copy(update={"lookup_outcome": absent})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
        "fixtures": tuple(replace(f, spec=declaration) for f in binding.fixtures)}))
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == (held["admitted"].operation.op_id,)
    runtime_db.run(go)
    assert len(sends) == 1
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] == PARTIAL


def test_d178_previous_major_decodes_but_cannot_resume(runtime_db):
    from test_contract_provenance import seed
    from runtime_harness import make_runtime, Ports, principal
    run = seed(runtime_db, "3.1.0")
    assert run_from_row(runtime_db.run_row(run["run_id"])).contracts_version == "3.1.0"
    before = runtime_db.snapshot()
    with pytest.raises(c.IncompatibleContract):
        runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"]).resume(
            run["run_id"], principal(client_id=run["client_id"])))
    assert runtime_db.snapshot() == before


def test_d178_substituted_checkpoint_receipt_cannot_authorize(runtime_db, monkeypatch):
    rig, _, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch,
        attack=lambda index: None if index == 1 else "substituted")
    from agentogami.kernel.dispatch.admission import Admission
    original = Admission.outcome
    async def lost(service, *args, **kwargs):
        result = await original(service, *args, **kwargs)
        if kwargs.get("_continuation"):
            raise c.StateUnavailable(commit_unknown=True)
        return result
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            with monkeypatch.context() as fault:
                fault.setattr(Admission, "outcome", lost)
                with pytest.raises(c.StateUnavailable):
                    await scan(runtime, rig, run_id)
            assert not sends
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == (held["admitted"].operation.op_id,)
    runtime_db.run(go)
    assert not sends, "substituted receipt must not authorize a physical continuation"
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] == PARTIAL


@pytest.mark.parametrize("lost_ack", [False, True, "missing_purpose"])
def test_d178_partial_continuation_admission_requires_commit_ack(runtime_db, monkeypatch, lost_ack):
    rig, _, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch)
    original = SqlUnitOfWork.__aexit__
    injected = []
    async def broken(uow, kind, error, tb):
        from agentogami.kernel.events.outbox import _queues
        queued = _queues.get(uow)
        pending = queued is not None and any(draft.type == "operation.attempt"
            and payload.get("purpose") == "tool"
            and payload.get("generation") > held["admitted"].operation.generation
            for draft, payload in queued.events)
        if pending and kind is None:
            injected.append(True)
            if lost_ack:
                await original(uow, kind, error, tb)
            else:
                failure = c.StateUnavailable(commit_unknown=False)
                await original(uow, type(failure), failure, None)
            raise c.StateUnavailable(commit_unknown=bool(lost_ack))
        return await original(uow, kind, error, tb)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            with monkeypatch.context() as fault:
                fault.setattr(SqlUnitOfWork, "__aexit__", broken)
                with pytest.raises(c.StateUnavailable):
                    await scan(runtime, rig, run_id)
            assert injected and not sends
            if lost_ack == "missing_purpose":
                # A legacy/unknown purpose is not proof of a read-only attempt.
                async with engine.begin() as connection:
                    await connection.execute(update(tables.outbox_events).where(
                        tables.outbox_events.c.op_id == held["admitted"].operation.op_id,
                        tables.outbox_events.c.payload["purpose"].as_string() == "tool",
                        tables.outbox_events.c.payload["generation"].as_integer() > held["admitted"].operation.generation,
                    ).values(payload=tables.outbox_events.c.payload.op("-")("purpose")))
            unresolved = await recovery(runtime, rig).reconcile_admitted(run_id)
            assert unresolved == ((held["admitted"].operation.op_id,) if lost_ack else ())
    runtime_db.run(go)
    assert len(sends) == (0 if lost_ack else 1)


def test_d178_whole_receipt_winning_checkpoint_race_keeps_late_partial(runtime_db, monkeypatch):
    async def complete(rig, operation, context):
        from agentogami.kernel.dispatch.receipt import bounded_receipt
        from agentogami.kernel.state import SqlUnitOfWorkFactory
        service = held["service"]
        service.units, service.budget = SqlUnitOfWorkFactory(context.deps.engine), rig.budget
        whole = c.ToolOutcome.success(receipt={**PARTIAL, "number": 7}, model_result="created")
        await service.outcome(held["deps"], held["admitted"], whole, bounded_receipt(whole))
    rig, _, run_id, held, sends, _ = partial_rig(runtime_db, monkeypatch, after_lookup=complete)
    with pytest.raises(c.GuardViolation):
        run_scan(runtime_db, rig, run_id)
    assert not sends
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "succeeded" and op["receipt"]["destination"]["number"] == 7
    late = [e for e in rig.events(run_id) if e["type"] == "operation.late_receipt"]
    assert late[-1]["payload"]["receipt"]["destination"] == PARTIAL


def test_d178_stale_partial_observation_keeps_evidence_but_never_sends(runtime_db, monkeypatch):
    from test_dispatch_admission import resume
    from test_runtime_approval_resume import decide
    async def supersede(rig, operation, context):
        async with context.deps.engine.begin() as connection:
            await connection.execute(update(tables.runs).where(tables.runs.c.run_id == operation["run_id"])
                                     .values(generation=tables.runs.c.generation + 1))
    rig, _, _, _, sends, _ = partial_rig(runtime_db, monkeypatch, initial=True, after_lookup=supersede)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, c.ApprovalStatus.APPROVED)
    with pytest.raises(c.StaleGeneration):
        resume(rig, run_id)
    assert not sends
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "unknown" and op["receipt"]["destination"] == PARTIAL
    late = [e for e in rig.events(run_id) if e["type"] == "operation.late_receipt"]
    assert late[-1]["payload"]["receipt"]["destination"] == PARTIAL


def test_d178_partial_competing_scanners(runtime_db, monkeypatch):
    pause = [None, None]
    rig, _, run_id, _, sends, _ = partial_rig(runtime_db, monkeypatch, pause=pause)
    async def go(engine):
        pause[:] = [asyncio.Event(), asyncio.Event()]
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            first = asyncio.create_task(scan(runtime, rig, run_id))
            try:
                await asyncio.wait_for(pause[0].wait(), 5)
                with pytest.raises(c.StaleGeneration):
                    await recovery(runtime, rig).reconcile_admitted(run_id)
            finally:
                pause[1].set()
                assert await first == ()
    runtime_db.run(go)
    assert len(sends) == 1
