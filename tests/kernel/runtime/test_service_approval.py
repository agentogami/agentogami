"""03.26/I5: a real human decision cannot be consumed by a service identity."""
from agentogami.contracts import PrincipalKind
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.state import SqlUnitOfWorkFactory
from test_dispatch_admission import write_rig, resume


def test_consumption_rechecks_that_the_real_human_reviewer_is_still_human(runtime_db, monkeypatch):
    rig, authority = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    original = authority.current
    async def decide(engine):
        async def notified(*_args):
            pass
        actor = (await original(rig.client_id, "t1", "reviewer")).principal
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority,
            tools=[binding.spec for binding in collect_bindings(rig.agent.tools.modules)],
            clock=rig.clock, approvals_decided=notified)
        await service.decide(approval["approval_id"], actor, "approve", approval["revision"])
    runtime_db.run(decide)
    async def changed(client_id, tenant_id, subject_id):
        current = await original(client_id, tenant_id, subject_id)
        if current is not None and subject_id == "reviewer":
            return CurrentIdentity(current.principal.model_copy(update={"kind": PrincipalKind.SERVICE}), current.roles)
        return current
    authority.current = changed
    resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "rejected", "service identity consumed a human approval"
    assert rig.probe.looked == []
    [unconsumed] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert unconsumed["status"] != "consumed"
