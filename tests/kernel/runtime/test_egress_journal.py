"""04.52 broker policy persists before effects; interruptions retain holds."""
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from agentogami.adapters.egress_broker import Policy
from agentogami.capabilities.exec.journal import journal as rows
from test_execution_journal import admitted_execution, journal_for, launch_request, container_name

pytestmark = pytest.mark.postgres


def test_egress_journal_binds_immutable_policy_and_never_relaunches(runtime_db, monkeypatch):
    case, _, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held).model_copy(update={"egress_hosts": ("example.test:443",)})
        policy = {"endpoints": ["example.test:443"], "expires_at": case.rig.clock().timestamp() + 60}
        ref = await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(),
                                  network_mode="broker", egress_policy=policy)
        observation = await journal.observe(req.op_id)
        assert observation.network_mode == "broker" and observation.result is None
        assert observation.egress_policy == policy
        policy["endpoints"].append("evil.test:443")
        assert (await journal.observe(req.op_id)).egress_policy["endpoints"] == ["example.test:443"]
        with pytest.raises(PermissionError):
            await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(),
                network_mode="broker", egress_policy=observation.egress_policy)
        async with engine.begin() as connection:
            await connection.execute(update(rows).where(rows.c.op_id == req.op_id).values(
                egress_policy={"endpoints": ["evil.test:443"], "expires_at": policy["expires_at"]}))
        with pytest.raises(PermissionError, match="inconsistent"):
            await journal.observe(req.op_id)
    runtime_db.run(go)


@pytest.mark.parametrize("fault", ["missing", "host", "port", "expired"])
def test_egress_journal_refuses_unbound_scope_before_intent(runtime_db, monkeypatch, fault):
    case, _, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held).model_copy(update={"egress_hosts": ("example.test:443",)})
        policy = {"endpoints": ["example.test:443"], "expires_at": case.rig.clock().timestamp() + 60}
        if fault == "missing": policy = None
        elif fault == "host": policy["endpoints"] = ["other.test:443"]
        elif fault == "port": policy["endpoints"] = ["example.test:444"]
        else: policy["expires_at"] = case.rig.clock().timestamp()
        with pytest.raises(PermissionError):
            await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(),
                                network_mode="broker", egress_policy=policy)
        assert (await journal.observe(req.op_id)).state == "absent"
    runtime_db.run(go)


def test_egress_journal_expiry_bounds_original_deadline_and_schema_pairs_evidence(runtime_db, monkeypatch):
    case, _, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held).model_copy(update={"egress_hosts": ("example.test:443",)})
        expiry = case.rig.clock() + timedelta(seconds=2)
        await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(),
            network_mode="broker", egress_policy={"endpoints": list(req.egress_hosts), "expires_at": expiry.timestamp()})
        assert (await journal.observe(req.op_id)).deadline == expiry
        for change in ({"egress_used": False}, {"egress_policy": None},
                       {"egress_policy_hash": None}, {"network_mode": "none"}):
            with pytest.raises(IntegrityError):
                async with engine.begin() as conn:
                    await conn.execute(update(rows).where(rows.c.op_id == req.op_id).values(**change))
        case.rig.clock.advance(3)
        assert await journal.launch_remaining(req.op_id) == 0
    runtime_db.run(go)


def test_egress_begun_recovery_keeps_unknown_and_reservation_held(runtime_db, monkeypatch, tmp_path):
    from test_execution_journal import recover_journal, adapter_for
    from test_operation_reconciliation import recovery
    from agentogami.hosts.execution import ExecutionRecovery
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held).model_copy(update={"egress_hosts": ("example.test:443",)})
        await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(),
            network_mode="broker", egress_policy={"endpoints": list(req.egress_hosts),
                "expires_at": case.rig.clock().timestamp() + 60})
        recovering = await recover_journal(engine, case, run_id, held)
        runtime = recovering._recovery_fence.__self__
        service = recovery(runtime, case.rig)
        service._execution_recovery = ExecutionRecovery(journal.units, fence=runtime._fence_recovered,
            clock=case.rig.clock, backend=lambda bound: adapter_for(tmp_path, bound, req, case.rig.principal()))
        assert req.op_id in await service.reconcile_admitted(run_id)
        assert (await recovering.observe(req.op_id)).state == "begun"
    runtime_db.run(go)
    [operation] = case.operations(run_id)
    assert operation["status"] == "unknown" and operation["resolution"] is None
    [hold] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert hold["status"] == "held"
