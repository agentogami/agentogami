"""04.46 review: price never exempts a new physical resend from host controls."""
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import select

from agentogami.contracts import Cancelled, EffectClass
from agentogami.kernel.state import tables
from test_dispatch_followup import run_approved, uncertain_rig
from test_mcp_execution import Server, attempts, execute, make_rig
import ask_probe_tools

pytestmark = pytest.mark.postgres


def unprice_write(monkeypatch):
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"cost": None})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={
        "spec": declaration, "fixtures": tuple(replace(fixture, spec=declaration) for fixture in binding.fixtures)}))


def install_resend_barrier(rig, monkeypatch, state, mode, checks):
    if mode == "absent":
        return
    wired = rig.wired
    async def installed(engine, client):
        runtime = await wired(engine, client)
        async def barrier(uow, run):
            if state["after_first"]:
                outcome = (await uow.session.execute(select(tables.outbox_events.c.seq).where(
                    tables.outbox_events.c.run_id == run.run_id,
                    tables.outbox_events.c.type == "operation.outcome").limit(1))).first()
                if outcome is None:
                    checks.append(run.run_id)
                if mode == "blocked":
                    raise Cancelled()
        runtime._budget._admission_guard = barrier
        return runtime
    monkeypatch.setattr(rig, "wired", installed)


@pytest.mark.parametrize("paid", [False, True], ids=["unpriced", "paid"])
@pytest.mark.parametrize("mode", ["blocked", "allowed", "absent"])
def test_write_f2_resend_checks_current_host_barrier_once(runtime_db, monkeypatch, paid, mode):
    state, checks = {"after_first": False}, []
    async def activate(rig, action, context):
        state["after_first"] = True
    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch,
        EffectClass.WRITE_IDEMPOTENT, point="F2", change=activate)
    if not paid:
        unprice_write(monkeypatch)
    install_resend_barrier(rig, monkeypatch, state, mode, checks)
    run_id = run_approved(rig)
    expected = 1 if mode == "blocked" else 2
    assert [kind for kind, _ in calls] == ["send"] * expected, "resend crossed the activated host barrier"
    assert destination.effect_count() == int(mode != "blocked"), "F2 must create no effect after a control refuses"
    recorded = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    assert len(recorded) == expected
    assert checks == ([] if mode == "absent" else [run_id]), "each ordinary resend checks the guard exactly once"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == ("unknown" if mode == "blocked" else "succeeded")
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert len(reservations) == (expected if paid else 0)
    if paid:
        assert sorted(row["status"] for row in reservations) == (["held"] if mode == "blocked" else ["held", "settled"])


@pytest.mark.parametrize("mode", ["blocked", "allowed", "absent"])
def test_unpriced_mcp_read_resend_checks_current_host_barrier_once(runtime_db, monkeypatch, mode):
    state, checks = {"after_first": False}, []
    async def activate(server):
        state["after_first"] = True
    server = Server(drop=1, after_call=activate)
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    install_resend_barrier(rig, monkeypatch, state, mode, checks)
    result = execute(rig, server)
    assert result.error is None
    expected = 1 if mode == "blocked" else 2
    assert len(server.calls) == expected, "MCP READ resend crossed the activated host barrier"
    recorded = attempts(rig, result)
    assert len(recorded) == expected and server.acknowledged == [
        tuple(event["attempt_id"] for event in recorded[:index + 1]) for index in range(expected)]
    assert checks == ([] if mode == "absent" else [result.lease.run_id]), "one barrier check per MCP READ resend"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": result.lease.run_id})
    assert operation["status"] == ("failed" if mode == "blocked" else "succeeded")


@pytest.mark.parametrize("paid", [False, True], ids=["unpriced", "paid"])
@pytest.mark.parametrize("point", ["F2", "F3"])
def test_followup_control_allows_lookup_and_settlement_but_refuses_new_send(runtime_db, monkeypatch, paid, point):
    state, checks = {"after_first": False}, []
    async def activate(rig, action, context):
        state["after_first"] = True
    rig, _, destination, calls = uncertain_rig(runtime_db, monkeypatch,
        EffectClass.WRITE_RECONCILABLE, point=point, change=activate)
    if not paid:
        unprice_write(monkeypatch)
    install_resend_barrier(rig, monkeypatch, state, "blocked", checks)
    run_id = run_approved(rig)
    assert [kind for kind, _ in calls] == ["send", "lookup"], "observation must remain available after a control"
    assert destination.effect_count() == int(point == "F3")
    assert checks == ([run_id] if point == "F2" else []), "only a new resend consults the control"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == ("failed" if point == "F2" else "succeeded")
    recorded = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    assert len(recorded) == 2 and recorded[0]["payload"]["tool"] == "probe.write"
    assert recorded[1]["payload"]["purpose"] == "lookup"
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose IN ('tool','lookup')", {"r": run_id})
    assert sorted((row["purpose"], row["status"]) for row in reservations) == (
        [("lookup", "settled"), ("tool", "held")] if paid else [])


@pytest.mark.parametrize("paid", [False, True], ids=["unpriced", "paid"])
def test_recovered_write_resend_and_settlement_ignore_new_work_barrier(runtime_db, monkeypatch, paid):
    from test_dispatch_admission import write_rig
    from test_operation_reconciliation import admitted_write, recovery
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
        "idempotency_window_s": 3600.0})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
        "fixtures": tuple(replace(fixture, spec=declaration) for fixture in binding.fixtures)}))
    rig, _ = write_rig(runtime_db, monkeypatch, paid=paid)
    rig, run_id, held = admitted_write(runtime_db, monkeypatch, rig=rig)
    requests = len(rig.census.requests)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            async def refuse(uow, run):
                pytest.fail("new-work barrier reached recovered resend or admitted settlement")
            runtime._budget._admission_guard = refuse
            rig.clock.advance(31)
            await runtime.recover(run_id)
            before = await runtime.result(run_id, rig.principal())
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
            assert (await runtime.result(run_id, rig.principal())).status == before.status
    runtime_db.run(scenario)
    assert len(rig.probe.looked) == 1 and len(rig.census.requests) == requests
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded"
    recorded = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    assert len(recorded) == 2 and recorded[-1]["payload"]["generation"] > operation["generation"]
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert sorted(row["status"] for row in reservations) == (["held", "settled"] if paid else [])
