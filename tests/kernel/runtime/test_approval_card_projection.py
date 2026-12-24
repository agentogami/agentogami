"""05.14: advisory list metadata reuses the actual grant predicate, never grants."""

import pytest
from test_session_grants import grant_rig, start_human
import ask_probe_tools

from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres


def test_t0514_pending_list_reports_current_grant_eligibility_without_issuing(runtime_db, monkeypatch):
    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)
    before = runtime_db.snapshot()

    async def check(engine):
        async def notified(run_id, scope):
            raise AssertionError("listing must never decide or resume")
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority,
                                    tools=[ask_probe_tools.write.spec], clock=rig.clock,
                                    approvals_decided=notified)
        actor = rig.principal().model_copy(update={"subject_id": "reviewer"})
        rows, next_offset = await service.list_pending(actor)
        [row] = [row for row in rows if row["run_id"] == run_id]
        assert row.get("allow_for_session", False) is True
        assert next_offset is None

    runtime_db.run(check)
    assert runtime_db.snapshot() == before
    assert not runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})


@pytest.mark.parametrize("boundary", ["execute", "expired", "stale", "revoked", "policy_revision"])
def test_t0514_grant_hint_cannot_bypass_current_decision_checks(runtime_db, monkeypatch, boundary, tmp_path):
    from agentogami.contracts import NotFound, PolicySpec
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import DecisionConflict
    from agentogami.kernel.policy.revisions import record_revision

    if boundary == "execute":
        _execute_card_with_current_task_scope(runtime_db, monkeypatch, tmp_path)
        return

    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})

    async def check(engine):
        async def notified(run_id, scope):
            raise AssertionError("refused decision must not resume")
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority,
                                    tools=[ask_probe_tools.write.spec], clock=rig.clock,
                                    approvals_decided=notified)
        actor = rig.principal().model_copy(update={"subject_id": "reviewer"})
        [initial] = (await service.list_pending(actor))[0]
        assert initial["allow_for_session"] is True
        if boundary == "expired":
            rig.clock.now = approval["expires_at"]
        elif boundary == "revoked":
            authority.roles = frozenset()
        elif boundary == "policy_revision":
            raw = rig.agent.policy.model_dump(mode="json")
            raw["controls"] = [{"mode": "read_only", "tool": "other.tool"}]
            async with SqlUnitOfWorkFactory(engine)(scope_of(actor)) as uow:
                await record_revision(uow, rig.client_id, PolicySpec.model_validate(raw),
                                      author="operator", effective_at=rig.clock())
        rows, _ = await service.list_pending(actor)
        if boundary in {"expired", "revoked"}:
            assert rows == []
        elif boundary != "stale":
            assert rows[0]["allow_for_session"] is False
        with pytest.raises(NotFound if boundary == "revoked" else DecisionConflict):
            await service.decide(approval["approval_id"], actor, "approve_for_session",
                                 9 if boundary == "stale" else approval["revision"])

    runtime_db.run(check)
    [after] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert after == approval
    assert not runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert rig.probe.looked == []


def _execute_card_with_current_task_scope(runtime_db, monkeypatch, tmp_path):
    from dataclasses import replace
    from datetime import timedelta
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.contracts import AgentSpec, ExecLimits, NotFound
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.kernel.compose import DeploySpec
    from agentogami.kernel.policy.decisions import DecisionConflict
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.reference.harness import ReferenceKernel
    import agentogami.testing.reference.harness as reference_host

    # Reuse 04.59/04.90's real task/scope admission and host binding. The task
    # approves a different image, so EXECUTE needs its own exact staff decision.
    client = tasks.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(audience="internal")
    raw["capabilities"]["exec"] = {"timeout_s": 5.0}
    raw["policy"]["approvals"] = {
        name: {"reviewers": {"role": "supervisor", "not_requester": True}} for name in ("create_task", "run_in_sandbox")}
    deploy = client.deploy.model_dump(mode="json")
    deploy["identity"]["tokens"][0]["scopes"].append("tools.execute")
    for token in deploy["identity"]["tokens"]:
        if token["user"] == "reviewer-1":
            token["client_staff"] = True
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(runtime_db.schema, client=client, catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={
        "scopes": frozenset({"tasks.read", "tasks.write", "tools.execute"})})

    class PendingOnlySandbox(TaskSandboxHost):
        def backend(self, journal, **kwargs):
            if journal is None:
                return super().backend(journal, **kwargs)  # Pure trusted-option validation.
            raise AssertionError("listing or a refused grant must never start an EXECUTE backend")

    sandbox = PendingOnlySandbox(
        image_digest="sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e",
        image="python@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e", staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=1,
                          wall_time_s=5.0, output_bytes=1024),
        scratch_quota_bytes=0, manifest_limit_bytes=65536, sandbox_python="python")
    original_open = reference_host.open_kernel
    monkeypatch.setattr(reference_host, "open_kernel",
        lambda *args, **kwargs: original_open(*args, **kwargs, _task_sandbox=sandbox))

    async def scenario(kernel):
        session = "approval-execute-" + uuid4().hex
        created = await tasks.admit(harness, kernel, (("create_task", {
            **tasks.CREATE, "scope": ["read_task", "run_in_sandbox"],
            "execution_scope": {"goal": tasks.OBJECTIVE, "image_digest": "sha256:" + "a" * 64,
                "egress_hosts": [], "credential_refs": [], "package_index": None,
                "expires_at": (harness.clock() + timedelta(hours=1)).isoformat()}}),),
            session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, created)
        [task] = (await tasks.rows(kernel, harness))["tasks"]
        run_id = await tasks.admit(harness, kernel, (("run_in_sandbox", {
            "task": task["task_id"], "argv": ["report"], "timeout_s": 2.0}),),
            session=session, key=uuid4().hex)
        [lease] = await kernel.runtime.claim("approval-execute-fixture", 1)
        assert lease.run_id == run_id
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as connection:
            [operation] = (await connection.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().all()
            [approval] = (await connection.execute(select(tables.approvals).where(
                tables.approvals.c.run_id == run_id))).mappings().all()
            [scope_operation] = (await connection.execute(select(tables.operations).where(
                tables.operations.c.op_id == task["execution_scope_operation"]))).mappings().all()
            [scope_approval] = (await connection.execute(select(tables.approvals).where(
                tables.approvals.c.approval_id == scope_operation["approval_id"]))).mappings().all()
        assert operation["effect"] == "execute" and operation["status"] == "awaiting_approval"
        assert approval["status"] == "pending" and operation["grant_id"] is None
        assert operation["preconditions"]["scope_operation"] == task["execution_scope_operation"]
        assert task["execution_scope_operation"] is not None
        assert scope_operation["status"] == "succeeded" and scope_operation["grant_id"] is None
        assert scope_approval["status"] == "consumed" and scope_approval["digest"] == scope_operation["digest"]

        async def notified(run_id, scope):
            raise AssertionError("refused decision must not resume")
        declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        authority = kernel.composer._authority
        original_current, staff = authority.current, True
        async def current(*key):
            identity = await original_current(*key)
            return replace(identity, client_staff=staff) if identity is not None and key[-1] == "reviewer-1" else identity
        monkeypatch.setattr(authority, "current", current)
        actor = (await authority.current(harness.client_id, "t1", "reviewer-1")).principal
        service = ApprovalDecisions(kernel.host.units, authority, tools=declarations,
            clock=harness.clock, approvals_decided=notified)
        [card] = (await service.list_pending(actor))[0]
        assert card["approval_id"] == approval["approval_id"] and card["allow_for_session"] is False
        staff = False
        assert await service.list_pending(actor) == ([], None)
        with pytest.raises(NotFound):
            await service.decide(approval["approval_id"], actor, "approve_for_session", approval["revision"])
        staff = True
        assert (await service.list_pending(actor))[0][0]["allow_for_session"] is False
        with pytest.raises(DecisionConflict):
            await service.decide(approval["approval_id"], actor, "approve_for_session", approval["revision"])
        async with kernel.host.engine.connect() as connection:
            [after] = (await connection.execute(select(tables.approvals).where(
                tables.approvals.c.approval_id == approval["approval_id"]))).mappings().all()
            [after_operation] = (await connection.execute(select(tables.operations).where(
                tables.operations.c.op_id == operation["op_id"]))).mappings().all()
            grants = (await connection.execute(select(tables.session_grants).where(
                tables.session_grants.c.client_id == harness.client_id))).all()
        assert after == approval and after_operation == operation
        assert grants == []

    harness._drive(scenario)


def test_a_card_the_owner_answers_only_in_their_own_try_out_offers_no_session_allow(runtime_db, monkeypatch):
    """The person who asked answers this card only because the run is their own try-out (`own_trial`). A grant they gave themselves ends
    at the next call (`session_grants`: nobody allows their own later calls), so the button is not shown, and asking for it is refused."""
    from dataclasses import replace

    from agentogami.kernel.policy.decisions import SessionAllowRefused
    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)

    async def check(engine):
        async def notified(run_id, scope):
            raise AssertionError("a refused decision must not resume")

        class EveryoneReviews:   # the person who asked holds the reviewer's role too, as an account's owner does
            async def current(self, *key):
                return replace(await authority.current(*key), roles=frozenset({"supervisor"}))

        async def own_trial(run, operation):
            return replace(await EveryoneReviews().current(run.client_id, run.tenant_id, run.principal.subject_id), own_trial=True)
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), EveryoneReviews(), tools=[ask_probe_tools.write.spec], clock=rig.clock,
                                    approvals_decided=notified, _own_trial=own_trial)
        [mine] = (await service.list_pending(rig.principal()))[0]
        assert (mine["run_id"], mine["own_trial"], mine["allow_for_session"]) == (run_id, True, False)
        [peers] = (await service.list_pending(rig.principal().model_copy(update={"subject_id": "reviewer"})))[0]
        assert (peers["own_trial"], peers["allow_for_session"]) == (False, True), "another reviewer's card is as before"
        with pytest.raises(SessionAllowRefused):
            await service.decide(mine["approval_id"], rig.principal(), "approve_for_session", mine["revision"])

    runtime_db.run(check)
    assert not runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    [row] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert (row["status"], row["decided_by"]) == ("pending", None)
