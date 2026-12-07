"""T03.17: durable scanner rediscovery, real recovery and generation ownership."""
import asyncio
import httpx
import pytest
from sqlalchemy import update
from dataclasses import replace

from agentogami.contracts import EffectClass, RunStatus, ToolOutcome
from agentogami.hosts.scanner import Scanner
from agentogami.kernel.state import tables
from test_operation_reconciliation import admitted_write, recovery
from test_dispatch_admission import write_fixture, write_rig
from agentogami.testing.reference.writes import DESTINATION

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("effect,expected", [("write_unsafe", "unknown"), ("read", "failed")])
def test_scanner_l2_and_history_repair(runtime_db, monkeypatch, effect, expected):
    import ask_probe_tools
    binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={
        "spec": binding.spec.model_copy(update={"effect": EffectClass(effect)})}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            scanner = Scanner(runtime, reconcile=recovery(runtime, rig).reconcile_admitted)
            await scanner.scan_once()
            result = await runtime.result(run_id, rig.principal())
            assert result.status is (RunStatus.NEEDS_RECONCILIATION if effect != "read" else RunStatus.INTERRUPTED)
            assert await runtime.claim("scanner-must-not-resume", 1) == []
    runtime_db.run(go)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == expected
    assert not rig.probe.looked
    assert len(rig.census.requests) == 1


@pytest.mark.parametrize("gap", ["after_recover", "after_reconcile", "cancelled_generation", "after_cancel_fence"])
def test_scanner_rediscovery_survives_committed_gaps(runtime_db, monkeypatch, gap):
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            if gap in {"cancelled_generation", "after_cancel_fence"}:
                # Persist the worker's CANCELLED end shape: its generation has
                # not advanced, but its admitted operation still needs recovery.
                async with engine.begin() as conn:
                    await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
                        status="cancelled", cancel_requested=True, lease_owner=None, lease_expires_at=None,
                        active_since=None))
                if gap == "after_cancel_fence":
                    await runtime.prepare_reconciliation(run_id)
            else:
                await runtime.recover(run_id)
            if gap == "after_reconcile":
                await recovery(runtime, rig).reconcile_admitted(run_id)
            # New process objects, with no in-memory list of recovered runs.
            restarted = await rig.wired(engine, client)
            scanner = Scanner(restarted, reconcile=recovery(restarted, rig).reconcile_admitted)
            await scanner.scan_once()
            result = await restarted.result(run_id, rig.principal())
            assert result.unresolved_operations == (held["admitted"].operation.op_id,)
            assert result.status is (RunStatus.CANCELLED if gap in {"cancelled_generation", "after_cancel_fence"}
                                     else RunStatus.NEEDS_RECONCILIATION)
    runtime_db.run(go)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown", "stopped pending operations must be rediscovered"
    assert runtime_db.run_row(run_id)["generation"] == held["deps"].identity.generation + 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1


@pytest.mark.parametrize("successor", ["resume", "claim", "late_receipt"])
def test_scanner_finalization_cannot_overwrite_successor_or_late_receipt(runtime_db, monkeypatch, successor):
    from agentogami.kernel.dispatch.receipt import bounded_receipt
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            reconciler = recovery(runtime, rig)

            async def settle_then_race(candidate):
                unknown = await reconciler.reconcile_admitted(candidate)
                service = held["service"]
                service.units, service.budget = runtime._units, rig.budget
                outcome = ToolOutcome.success(receipt={"saved": True}, model_result="stored success")
                await service.outcome(held["deps"], held["admitted"], outcome, bounded_receipt(outcome))
                if successor in {"resume", "claim"}:
                    await runtime.resume(run_id, rig.principal())
                if successor == "claim":
                    assert len(await runtime.claim("successor", 1)) == 1
                return unknown  # stale observation must never determine the result

            await Scanner(runtime, reconcile=settle_then_race).scan_once()
            result = await runtime.result(run_id, rig.principal())
            assert result.status is (RunStatus.RUNNING if successor == "claim" else RunStatus.INTERRUPTED)
            assert result.unresolved_operations == ()
    runtime_db.run(go)
    row = runtime_db.run_row(run_id)
    assert row["resume_requested"] is (successor == "resume")
    assert row["generation"] == held["deps"].identity.generation + (2 if successor == "claim" else 1)


def competing_scanner_write(monkeypatch, entered, release, effects):
    import ask_probe_tools

    async def body(action, context):
        destination = DESTINATION.get()
        if destination is not None:
            receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        effects.append(action)
        entered.set()
        await release.wait()
        return ToolOutcome.success(receipt={"saved": True}, model_result="saved")

    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
                                                  "idempotency_window_s": 3600})
    fixture = write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"})
    selected = binding.model_copy(update={"fn": body, "spec": declaration, "fixtures": (fixture,)})
    monkeypatch.setattr(ask_probe_tools, "write", selected)
    return selected


def test_scanner_waiting_callback_f3_uses_exact_fixture_and_one_effect(runtime_db, pg_schema, monkeypatch):
    import ask_probe_tools
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.reference import writes

    entered, release = asyncio.Event(), asyncio.Event()
    effects = []
    # The proof host retains its real identities; the rig authority is local.
    with monkeypatch.context() as constructor:
        original = competing_scanner_write(constructor, entered, release, effects)
        write_rig(runtime_db, constructor, paid=True)
        binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", binding)
    [fixture] = binding.fixtures
    assert fixture.spec == binding.spec and fixture.callback is original.fn is binding.fn
    assert fixture.bind is original.fixtures[0].bind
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
    assert checked_evidence(proof) and proof.calls == ("send", "send")
    assert proof.effects == 1 and proof.status == "succeeded"
    assert len(proof.attempt_ids) == len(set(proof.attempt_ids)) == 2
    assert effects == [] and not entered.is_set() and not release.is_set()


def test_competing_l2_scanners_send_one_recovery_attempt(runtime_db, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []
    competing_scanner_write(monkeypatch, entered, release, effects)
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            one, two = await rig.wired(engine, client), await rig.wired(engine, client)
            rig.clock.advance(31)
            first = asyncio.create_task(Scanner(one, reconcile=recovery(one, rig).reconcile_admitted).scan_once())
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await Scanner(two, reconcile=recovery(two, rig).reconcile_admitted).scan_once()
            finally:
                release.set()
                await first
            assert (await two.result(run_id, rig.principal())).status is RunStatus.INTERRUPTED
    runtime_db.run(go)
    assert len(effects) == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 2


def test_scanner_failed_reconciliation_cannot_deadline_close_unknown_work(runtime_db, monkeypatch):
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)

    async def unavailable(_run_id):
        raise RuntimeError("recovery unavailable")

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(10000)
            await Scanner(runtime, reconcile=unavailable).scan_once()
            result = await runtime.result(run_id, rig.principal())
            assert result.status is RunStatus.INTERRUPTED
            assert result.unresolved_operations == (held["admitted"].operation.op_id,)
    runtime_db.run(go)


def test_scanner_recovers_actual_cancelled_worker_then_preserves_late_receipt(runtime_db, monkeypatch):
    from agentogami.contracts import ApprovalStatus
    from agentogami.kernel.dispatch.admission import Admission
    from test_dispatch_admission import write_rig
    from test_runtime_approval_resume import decide
    entered, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects = []
    async def body(action, context):
        entered.set()
        await release.wait()
        effects.append(action)
        return ToolOutcome.success(receipt={"saved": True}, model_result="late saved")
    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    run_id = rig.execute().lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = Admission.outcome
    async def outcome(service, *args, **kwargs):
        result = await original(service, *args, **kwargs)
        if release.is_set():
            settled.set()
        return result
    monkeypatch.setattr(Admission, "outcome", outcome)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("cancel-worker", 1)
            task = asyncio.create_task(runtime.execute(lease))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await runtime.cancel(run_id, rig.principal())
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
                async def unavailable(_run):
                    raise RuntimeError("process died after cancelled generation fence")
                await Scanner(runtime, reconcile=unavailable).scan_once()
                restarted = await rig.wired(engine, client)
                await Scanner(restarted, reconcile=recovery(restarted, rig).reconcile_admitted).scan_once()
                result = await restarted.result(run_id, rig.principal())
                assert result.status is RunStatus.CANCELLED and len(result.unresolved_operations) == 1
                assert effects == []
                release.set()
                await asyncio.wait_for(settled.wait(), 10)
                assert (await restarted.result(run_id, rig.principal())).unresolved_operations == ()
                assert (await restarted.result(run_id, rig.principal())).status is RunStatus.CANCELLED
                return lease.generation
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    generation = runtime_db.run(go)
    assert runtime_db.run_row(run_id)["generation"] == generation + 1
    assert len(effects) == 1 and len(rig.census.requests) == 1
