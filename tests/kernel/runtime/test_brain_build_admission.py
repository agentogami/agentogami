"""T03.24 / the real native destination through composed human admission."""
import hashlib
import json

import pytest

from agentogami.contracts import AgentSpec, OutcomeKind
from brain import build
from agentogami.testing.brain_build import _BindOnlyHost
from brain.ext.workspace import WorkspaceStore
from agentogami.kernel.compose import Composer
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.state import SqlUnitOfWorkFactory
from execute_harness import Call, FixedRootScope, Rig, Turn, spec
from test_dispatch_admission import Authority, resume
from test_session_grants import start_human


@pytest.mark.postgres
@pytest.mark.parametrize("recover_grant", [False, True], ids=["live", "recovered-grant"])
def test_native_brain_build_consumed_approval_then_grant_reaches_confirmation(runtime_db, tmp_path, monkeypatch, recover_grant):
    ws = WorkspaceStore(tmp_path)
    wid = ws.create("t1")
    proposals = [json.dumps({"v": 1, "toggles": {}, "system_prompt": text}) for text in ("first", "second")]
    hashes = ["sha256:" + hashlib.sha256(text.encode()).hexdigest() for text in proposals]
    ws.write_file(wid, "design/proposed-spec.json", proposals[0], authority="brain")
    host = _BindOnlyHost()
    destination = build.BrainBuildDestination(ws, host, tenant_id="t1", workspace_id=wid)
    raw = spec(tools=("brain.build",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"brain.build_agent": {"reviewers": {"role": "client", "not_requester": True}}}
    rig = Rig(runtime_db, [Turn(calls=(Call("brain.build_agent", {"workspace_id": wid, "spec_hash": h}),))
                          for h in hashes] + [Turn(text="done")],
        allowed_tools=frozenset({"brain.build_agent"}), scopes=frozenset({"workspace.build"}),
        agent=AgentSpec.model_validate(raw))
    authority = Authority(rig)
    authority.roles = frozenset({"client"})
    from agentogami.kernel.policy.revisions import current_revision
    async def root(uow, principal, now, *, mode="work"):
        scope, _ = await FixedRootScope(rig.allowed_tools, rig.limits, rig.deadline)(uow, principal, now, mode=mode)
        return scope, (await current_revision(uow)).revision
    rig.root_scope = root
    original = Composer.__init__
    def wired(self, **kwargs):
        original(self, **{**kwargs, "client_deps": destination, "authority": authority})
    monkeypatch.setattr(Composer, "__init__", wired)
    seen = []
    binding = build.build_agent
    original_execute = destination.execute
    def observed_execute(action):
        outcome = original_execute(action)
        seen.append((action, outcome))
        if len(seen) == 1:
            ws.write_file(wid, "design/proposed-spec.json", proposals[1], authority="brain")
        return outcome
    monkeypatch.setattr(destination, "execute", observed_execute)
    assert build.build_agent is binding and binding.fixtures[0].callback is binding.fn
    run_id = start_human(rig)
    assert seen == []
    [approval] = runtime_db.rows("approvals", "run_id=:r AND status='pending'", {"r": run_id})
    async def decide(engine):
        async def notified(*args):
            pass
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority, tools=[binding.spec],
                                    clock=rig.clock, approvals_decided=notified)
        await service.decide(approval["approval_id"], rig.principal().model_copy(update={"subject_id": "reviewer"}),
                             "approve_for_session", approval["revision"])
    runtime_db.run(decide)
    if recover_grant:
        import httpx
        from agentogami.contracts import StateUnavailable
        from agentogami.kernel.dispatch.admission import Admission
        from execute_harness import committed
        from test_operation_reconciliation import recovery
        original_admit = Admission.admit
        held = []

        async def lost_grant_admission(service, *args, **kwargs):
            admitted = await original_admit(service, *args, **kwargs)
            if admitted.operation.grant_id is not None:
                held.append(admitted.operation)
                raise StateUnavailable(commit_unknown=True)
            return admitted

        with monkeypatch.context() as fault:
            fault.setattr(Admission, "admit", lost_grant_admission)
            with pytest.raises(StateUnavailable):
                resume(rig, run_id)
        assert len(seen) == len(held) == 1
        recovered_generation = []

        async def reconcile(engine):
            async with httpx.AsyncClient(transport=rig.census) as client:
                runtime = await rig.wired(engine, client)
                rig.clock.advance(31)
                await runtime.recover(run_id)
                recovered_generation.append((await committed(engine,
                    "SELECT generation FROM runs WHERE run_id=:r", {"r": run_id}))[0]["generation"])
                assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
        runtime_db.run(reconcile)
        assert held[0].grant_id == seen[1][0].grant_id
        assert seen[1][0].generation == recovered_generation[0] > held[0].generation
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "completed"
    assert len(seen) == 2 and all(result.kind is OutcomeKind.SUCCESS for _, result in seen)
    [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert seen[0][0].approval_id == approval["approval_id"] and seen[0][0].grant_id is None
    assert seen[1][0].approval_id is None and seen[1][0].grant_id == grant["grant_id"]
    confirms = [e for e in ws._events(wid) if e["type"] == "user_confirmed"]
    assert len(confirms) == 2
    assert confirms[0]["payload"]["request_id"] == approval["approval_id"]
    assert confirms[1]["payload"]["request_id"] == seen[1][0].prepared.op_id
    assert confirms[1]["payload"]["grant_id"] == grant["grant_id"]
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert len(operations) == 2 and all(o["status"] == "succeeded" for o in operations)
    assert len(ws.status(wid)["build_keys"]) == 2
    assert len(runtime_db.rows("approvals", "run_id=:r", {"r": run_id})) == 1
    [consumed] = runtime_db.rows("approvals", "approval_id=:a", {"a": approval["approval_id"]})
    assert consumed["status"] == "consumed"
