"""03.30 x 03.22: a genuinely executable tool cannot acquire a session grant."""
import httpx
import pytest

from execution_backend_harness import ExecutionCase
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionConflict
from agentogami.kernel.state import SqlUnitOfWorkFactory
from runtime_harness import new_id


@pytest.mark.postgres
def test_bound_execute_human_session_refuses_grant_then_consumes_single_approval(runtime_db):
    case = ExecutionCase(runtime_db, "isolated")
    rig = case.rig

    async def start(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, execution=case.binding, authority=case.authority)
            run_id = await runtime._start_authenticated(rig.principal(), rig.session_id, "execute", new_id("execute"))
            [lease] = await runtime.claim("grant-execute-worker", 1)
            await runtime.execute(lease)
            return run_id
    run_id = runtime_db.run(start)
    [approval] = case.approvals(run_id)
    [operation] = case.operations(run_id)
    assert operation["effect"] == "execute" and operation["status"] == "awaiting_approval"
    assert case.backend.calls == [] and rig.probe.looked == []

    async def grant(engine):
        async def notified(run, scope):
            pass
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), case.authority,
            tools=tuple(b.spec for b in collect_bindings(rig.agent.tools.modules)),
            clock=rig.clock, approvals_decided=notified)
        return await service.decide(approval["approval_id"],
            rig.principal().model_copy(update={"subject_id": "reviewer"}),
            "approve_for_session", approval["revision"])
    with pytest.raises(DecisionConflict):
        runtime_db.run(grant)
    assert case.state_rows("session_grants") == []
    assert case.approvals(run_id)[0]["status"] == "pending"
    assert case.operations(run_id)[0]["status"] == "awaiting_approval"
    assert case.backend.calls == [] and rig.probe.looked == []
    case.approve(run_id)
    case.resume(run_id)
    assert len(case.backend.calls) == 1 and rig.probe.looked == []
    assert case.operations(run_id)[0]["status"] == "succeeded"
    assert case.operations(run_id)[0]["grant_id"] is None
