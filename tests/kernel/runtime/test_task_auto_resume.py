"""04.42: real governed auto-resume setting and exact durable authority."""
import pytest

from execute_harness import Call, StreamCensus, Turn
from test_task_starter import approved_task
from test_tasks import task_decide, task_rows, task_start
from test_dispatch_admission import resume


def test_auto_resume_declaration_matches_task_revision_contract():
    from agentogami.capabilities.tasks.auto_resume import SetAutoResume
    assert set(SetAutoResume.model_fields) == {"task", "expected_revision", "on", "resume_cap"}


def setter_task(runtime_db, monkeypatch, **kwargs):
    from agentogami.contracts import PolicyApprovalSpec
    from agentogami.kernel.compose import Composer
    import test_tasks
    monkeypatch.setattr(test_tasks, "TOOLS", test_tasks.TOOLS | {"set_auto_resume"})
    original = Composer.__init__
    def defaults(self, **kwargs):
        kwargs["_conditional_approval_defaults"] = {**kwargs.get("_conditional_approval_defaults", {}),
            "set_auto_resume": PolicyApprovalSpec(reviewers={"role": "supervisor"})}
        original(self, **kwargs)
    monkeypatch.setattr(Composer, "__init__", defaults)
    return approved_task(runtime_db, monkeypatch, **kwargs)


@pytest.mark.postgres
def test_set_auto_resume_requires_exact_person_approval_and_binds_operation(runtime_db, monkeypatch):
    rig, authority, task = setter_task(runtime_db, monkeypatch)
    rig.census = StreamCensus([Turn(calls=(Call("set_auto_resume", {"task": task["task_id"],
        "expected_revision": task["revision"], "on": True, "resume_cap": 2}),)),
                              Turn(text="done")])
    run_id = task_start(rig)
    assert rig.result(run_id).status.value == "waiting_approval", "enabling automation requires an exact person approval"
    assert task_rows(rig)[0]["auto_resume"] is False
    task_decide(rig, authority, run_id)
    resume(rig, run_id)
    [changed] = task_rows(rig)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded" and operation["approval_id"] is not None and operation["grant_id"] is None
    assert changed["auto_resume"] is True and changed["resume_cap"] == 2
    assert changed["auto_resume_operation"] == operation["op_id"]
    assert changed["objective"] == task["objective"] and changed["scope_snapshot"] == task["scope_snapshot"]

    rig.census = StreamCensus([Turn(calls=(Call("set_auto_resume", {"task": task["task_id"],
        "expected_revision": task["revision"], "on": False, "resume_cap": 0}),)), Turn(text="done")])
    stale = task_start(rig)
    assert task_rows(rig)[0]["auto_resume"] is True
    assert runtime_db.rows("operations", "run_id=:r", {"r": stale}) == []
    rig.census = StreamCensus([Turn(calls=(Call("set_auto_resume", {"task": task["task_id"],
        "expected_revision": changed["revision"], "on": False, "resume_cap": 0}),)),
                              Turn(text="done")])
    stopped = task_start(rig)
    assert rig.result(stopped).status.value == "completed"
    assert runtime_db.rows("approvals", "run_id=:r", {"r": stopped}) == []
    [changed] = task_rows(rig)
    assert changed["auto_resume"] is False and changed["resume_cap"] == 0 and changed["auto_resume_operation"] is None


@pytest.mark.postgres
def test_auto_resume_session_grant_never_replaces_new_exact_enable(runtime_db, monkeypatch):
    rig, authority, task = setter_task(runtime_db, monkeypatch)
    rig.census = StreamCensus([
        Turn(calls=(Call("set_auto_resume", {"task": task["task_id"], "expected_revision": 0,
                                           "on": True, "resume_cap": 2}),)),
        Turn(calls=(Call("set_auto_resume", {"task": task["task_id"], "expected_revision": 1,
                                           "on": True, "resume_cap": 3}),)), Turn(text="done")])
    run_id = task_start(rig)
    task_decide(rig, authority, run_id, decision="approve_for_session")
    resume(rig, run_id)
    assert len(runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})) == 1
    assert rig.result(run_id).status.value == "waiting_approval"
    assert task_rows(rig)[0]["resume_cap"] == 2
    exact = task_decide(rig, authority, run_id)
    resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "approval_id=:a", {"a": exact.approval_id})
    assert operation["grant_id"] is None and task_rows(rig)[0]["resume_cap"] == 3


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["revision", "acl"])
def test_auto_resume_approved_setting_rechecks_changed_task_before_effect(runtime_db, monkeypatch, change):
    from sqlalchemy import update
    from agentogami.hosts.task_schema import tasks
    rig, authority, task = setter_task(runtime_db, monkeypatch)
    rig.census = StreamCensus([Turn(calls=(Call("set_auto_resume", {"task": task["task_id"],
        "expected_revision": 0, "on": True, "resume_cap": 2}),)), Turn(text="done")])
    run_id = task_start(rig)
    task_decide(rig, authority, run_id)
    async def changed(engine):
        async with engine.begin() as conn:
            values = {"state": "paused", "revision": tasks.c.revision + 1} if change == "revision" else {
                "owner_subject_id": "different-owner", "members": []}
            await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(**values))
    runtime_db.run(changed)
    resume(rig, run_id)
    [current] = task_rows(rig)
    assert current["auto_resume"] is False
    assert current["state"] == ("paused" if change == "revision" else task["state"])
    assert current["revision"] == (1 if change == "revision" else task["revision"])
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "failed"


@pytest.mark.postgres
@pytest.mark.parametrize("child", [False, True])
def test_task_and_child_cannot_enable_automatic_continuation(runtime_db, monkeypatch, child):
    import httpx
    from agentogami.contracts import AuthorizedAction, RunDeps, RunIdentity
    from agentogami.kernel.dispatch.prepare import prepare
    from agentogami.kernel.runtime.stop import RunStop
    from agentogami.kernel.budget.children import ChildAdmission
    from test_child_admission import DECLARATION
    from test_task_starter import starter_for
    rig, authority, task = setter_task(runtime_db, monkeypatch, spend=5_000_000)
    rig.census = StreamCensus([Turn(calls=(Call("set_auto_resume", {"task": task["task_id"],
        "expected_revision": 1, "on": True, "resume_cap": 1}),)), Turn(text="done")])
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("task-parent", 1)
            if child:
                async with runtime._units(lease.scope) as uow:
                    parent = await uow.runs.get(run_id)
                identity = RunIdentity(principal=parent.principal, acting_as=None, session_id=parent.session_id,
                    run_id=run_id, root_run_id=run_id, parent_run_id=None, segment_id=lease.segment_id,
                    generation=lease.generation, policy_revision=parent.policy_revision)
                deps = RunDeps(identity=identity, scope=parent.scope, stop=RunStop())
                prepared = prepare(identity, DECLARATION, tool_call_id="child-setting", args={
                    "spec_ref": runtime._spec_ref.model_dump(mode="json"), "input": "child setting"})
                action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
                    idempotency_key=prepared.op_id, generation=lease.generation)
                scope = parent.scope.model_copy(update={"depth": 1, "limits": parent.scope.limits.model_copy(
                    update={"spend": parent.scope.limits.spend * 9 // 10})})
                async def authorize(uow, stored, passed_deps, passed_action, ref):
                    assert stored == parent and passed_deps == deps and passed_action == action and ref == runtime._spec_ref
                    return ChildAdmission(scope, 1)
                runtime._child_authorize = authorize
                runtime._run_spec_resolver = runtime._assembler.resolve_run_spec
                run_id = await runtime.start_child(deps, action, runtime._spec_ref, "child setting",
                    scope)
                [lease] = await runtime.claim("task-child", 1)
                assert lease.run_id == run_id
            await runtime.execute(lease)
            return run_id
    run_id = runtime_db.run(scenario)
    assert len(rig.census.requests) == 2, "the actual setting call must reach the governed refusal"
    assert runtime_db.rows("operations", "run_id=:r", {"r": run_id}) == []
    assert runtime_db.rows("approvals", "run_id=:r", {"r": run_id}) == []
    assert task_rows(rig)[0]["auto_resume"] is False
