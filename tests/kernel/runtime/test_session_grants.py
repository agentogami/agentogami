"""03.30: durable human session authority, atomic issuance and current use."""
from __future__ import annotations

from dataclasses import replace

import httpx
import pytest
from sqlalchemy import insert, select, update

from agentogami.contracts import EffectClass, LookupIndeterminate
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.reference.writes import bind
from execute_harness import Call, FixedRootScope, StreamCensus, Turn, claim_child
from runtime_harness import new_id
from test_dispatch_admission import resume, write_rig
import ask_probe_tools

pytestmark = pytest.mark.postgres


def grant_declaration(binding, **updates):
    declaration = binding.spec.model_copy(update=updates)
    return binding.model_copy(update={"spec": declaration, "fixtures": tuple(
        replace(fixture, spec=declaration) for fixture in binding.fixtures)})


def grant_rig(db, monkeypatch, effect=EffectClass.WRITE_IDEMPOTENT):
    rig, authority = write_rig(db, monkeypatch, paid=True)
    from agentogami.kernel.policy.revisions import current_revision
    async def root(uow, principal, now, *, mode="work"):
        fixed = FixedRootScope(rig.allowed_tools, rig.limits, rig.deadline)
        scope, _ = await fixed(uow, principal, now, mode=mode)
        return scope, (await current_revision(uow)).revision
    rig.root_scope = root

    async def lookup(key, context):
        return LookupIndeterminate()

    binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", grant_declaration(binding,
        effect=effect, idempotency_window_s=60.0,
        lookup_outcome=lookup if effect is EffectClass.WRITE_RECONCILABLE else None))
    rig.turns[:] = [Turn(calls=(Call("probe.write", {"key": "0"}),)),
                   Turn(calls=(Call("probe.write", {"key": "1"}),)), Turn(text="done")]
    rig.census = StreamCensus(rig.turns)
    return rig, authority


def start_human(rig, *, trusted=True, before_execute=None, child=False):
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            start = runtime._start_authenticated if trusted else runtime.start
            run_id = await start(rig.principal(), rig.session_id, "hello", new_id("human"))
            [lease] = await runtime.claim("grant-worker", 1)
            if child:
                lease = await claim_child(runtime, lease, "hello")
                run_id = lease.run_id
            if before_execute is not None:
                await before_execute(engine, runtime, lease)
            await runtime.execute(lease)
            return run_id
    return rig.db.run(go)


def grant_decision(rig, authority, run_id, decision="approve_for_session"):
    [approval] = rig.db.rows("approvals", "run_id=:r AND status='pending'", {"r": run_id})

    async def go(engine):
        async def notified(run_id, scope):
            pass
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority, tools=[ask_probe_tools.write.spec],
                                    clock=rig.clock, approvals_decided=notified)
        return await service.decide(approval["approval_id"],
            rig.principal().model_copy(update={"subject_id": "reviewer"}), decision, approval["revision"])
    return rig.db.run(go)


@pytest.mark.parametrize("effect", [EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE])
def test_session_grant_scope_and_end(runtime_db, monkeypatch, effect):
    rig, authority = grant_rig(runtime_db, monkeypatch, effect)
    run_id = start_human(rig)
    assert rig.probe.looked == []
    approval = grant_decision(rig, authority, run_id)
    [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert approval.status.value == "approved" and grant["approval_id"] == approval.approval_id
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "completed"
    assert rig.probe.looked == [("toolu_0_0", "WRITE EFFECT"), ("toolu_1_0", "WRITE EFFECT")]
    operations = runtime_db.rows("operations", "run_id=:r ORDER BY admitted_at, op_id", {"r": run_id})
    assert len(operations) == 2 and all(op["status"] == "succeeded" for op in operations)
    initial = next(op for op in operations if op["tool_call_id"] == "toolu_0_0")
    later = next(op for op in operations if op["tool_call_id"] == "toolu_1_0")
    assert initial["approval_id"] == approval.approval_id and initial["grant_id"] is None
    assert later["approval_id"] is None and later["grant_id"] == grant["grant_id"]
    assert len(runtime_db.rows("approvals", "run_id=:r", {"r": run_id})) == 1


@pytest.mark.parametrize("ending", ["authority_lost", "authority_unavailable", "session_ended"])
def test_session_grant_ending_before_next_call(runtime_db, monkeypatch, ending):
    rig, authority = grant_rig(runtime_db, monkeypatch)

    class Destination:
        async def send(self, payload, *, key):
            action = authorized_action()
            rig.probe.looked.append((action.prepared.call_key[1], "WRITE EFFECT"))
            if ending == "authority_lost":
                authority.roles = frozenset()
            elif ending == "authority_unavailable":
                real_current = authority.current

                async def unavailable(client, tenant, subject):
                    if subject == "reviewer":
                        raise OSError("current giver authority unavailable")
                    return await real_current(client, tenant, subject)
                authority.current = unavailable
            else:
                async with httpx.AsyncClient(transport=rig.census) as client:
                    runtime = await rig.wired(rig.probe.engine, client)
                    await runtime._end_session(rig.principal(), rig.session_id)
            return {"key": payload["key"]}

    # Inject after the destination effect; keep the reviewed executable intact.
    with bind(Destination()):
        run_id = start_human(rig)
        grant_decision(rig, authority, run_id)
        resume(rig, run_id)
    [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert grant["end_reason"] == ("authority_lost" if ending == "authority_unavailable" else ending)
    assert grant["ended_at"] is not None
    assert rig.probe.looked == [("toolu_0_0", "WRITE EFFECT")]
    assert rig.result(run_id).status.value == "waiting_approval"


@pytest.mark.parametrize("effect", [EffectClass.EXECUTE, EffectClass.WRITE_UNSAFE, EffectClass.UNKNOWN])
def test_session_grant_refuses_unclassified_effects(runtime_db, monkeypatch, effect, tmp_path):
    from agentogami.kernel.policy.decisions import DecisionConflict
    if effect is EffectClass.EXECUTE:
        # Reuse the real pending EXECUTE and approved task scope, including both
        # nonstaff NotFound and eligible-staff DecisionConflict, without a backend call.
        from test_approval_card_projection import _execute_card_with_current_task_scope
        from agentogami.testing.reference.harness import _store_for
        from runtime_harness import RuntimeDb
        _execute_card_with_current_task_scope(runtime_db, monkeypatch, tmp_path)
        native_db = RuntimeDb(_store_for(runtime_db.schema))
        [operation] = native_db.rows("operations", "tool='run_in_sandbox' AND effect='execute'", {})
        assert operation["status"] == "awaiting_approval" and operation["grant_id"] is None
        assert not native_db.rows("session_grants", "client_id=:c", {"c": operation["client_id"]})
        assert not native_db.rows("outbox_events", "run_id=:r AND type IN "
            "('approval.decided', 'operation.admitted', 'operation.attempt', 'operation.outcome')",
            {"r": operation["run_id"]})
        assert not native_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": operation["run_id"]})
        return
    rig, authority = grant_rig(runtime_db, monkeypatch, effect)
    run_id = start_human(rig)
    with pytest.raises(DecisionConflict):
        grant_decision(rig, authority, run_id)
    assert not runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert rig.probe.looked == []


@pytest.mark.parametrize("ending", ["tool_version", "policy_revision", "pause"])
def test_session_grant_version_and_publication_end(runtime_db, monkeypatch, ending):
    from agentogami.contracts import PolicySpec
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.revisions import record_revision
    rig, authority = grant_rig(runtime_db, monkeypatch)
    rig.census = StreamCensus([rig.turns[0], Turn(text="done")])
    run_id = start_human(rig)
    grant_decision(rig, authority, run_id)
    resume(rig, run_id)
    assert len(rig.probe.looked) == 1
    if ending != "tool_version":
        raw = rig.agent.policy.model_dump(mode="json")
        raw["controls"] = [{"mode": "read_only", "tool": "probe.write" if ending == "pause" else "other.tool"}]

        async def publish(engine):
            async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
                await record_revision(uow, rig.client_id, PolicySpec.model_validate(raw),
                                      author="operator", effective_at=rig.clock())
        runtime_db.run(publish)
        [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
        assert grant["end_reason"] == "policy_revision"  # publication ends it even without another call
    second, _ = grant_rig(runtime_db, monkeypatch)
    second.client_id, second.session_id = rig.client_id, rig.session_id
    if ending == "tool_version":
        binding = ask_probe_tools.write
        monkeypatch.setattr(ask_probe_tools, "write", grant_declaration(binding, version="2"))
    second_id = start_human(second)
    assert second.probe.looked == []
    [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert grant["end_reason"] == ("tool_version" if ending == "tool_version" else "policy_revision")
    assert not any(op["grant_id"] for op in runtime_db.rows("operations", "run_id=:r", {"r": second_id}))


def prime_grant(db, monkeypatch):
    rig, authority = grant_rig(db, monkeypatch)
    rig.census = StreamCensus([rig.turns[0], Turn(text="done")])
    run_id = start_human(rig)
    grant_decision(rig, authority, run_id)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "completed" and len(rig.probe.looked) == 1
    return rig, authority, run_id


@pytest.mark.parametrize("boundary", ["client", "session", "tenant", "tool", "unclassified", "missing_origin", "child", "child_issue", "ended"])
def test_session_grant_durable_scope_and_origin(runtime_db, monkeypatch, boundary):
    from agentogami.kernel.state import tables
    first, _, _ = prime_grant(runtime_db, monkeypatch)
    [parent_grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": first.session_id})
    child_grant = None
    second, authority = grant_rig(runtime_db, monkeypatch)
    if boundary != "client":
        second.client_id = first.client_id
    second.session_id = new_id("another-session") if boundary == "session" else first.session_id
    if boundary == "tenant":
        principal = second.principal().model_copy(update={"tenant_id": "another-tenant"})
        monkeypatch.setattr(second, "principal", lambda: principal)
    if boundary == "tool":
        binding = ask_probe_tools.write
        monkeypatch.setattr(ask_probe_tools, "write", grant_declaration(binding, name="probe.other"))
        raw = second.agent.model_dump(mode="json")
        raw["policy"]["approvals"]["probe.other"] = raw["policy"]["approvals"].pop("probe.write")
        from agentogami.contracts import AgentSpec
        second.agent = AgentSpec.model_validate(raw)
        second.allowed_tools = frozenset({"probe.other"})
        second.census = StreamCensus([Turn(calls=(Call("probe.other", {"key": "1"}),)), Turn(text="done")])

    async def boundary_before(engine, runtime, lease):
        nonlocal child_grant
        if boundary == "ended":
            await runtime._end_session(second.principal(), second.session_id)
        elif boundary == "missing_origin":
            async with engine.begin() as connection:
                events = tables.outbox_events
                await connection.execute(update(events).where(events.c.run_id == lease.run_id,
                    events.c.type == "run.admitted").values(payload=events.c.payload.op("-")("origin")))
        elif boundary in ("child", "child_issue"):
            async with engine.begin() as connection:
                child = (await connection.execute(select(tables.runs).where(
                    tables.runs.c.run_id == lease.run_id))).mappings().one()
                assert child["parent_run_id"] is not None and child["root_run_id"] != lease.run_id
                assert child["session_id"] != first.session_id
                # Adversarial store evidence makes every human-session condition
                # except actual lineage valid. Neither a missing grant nor the
                # child's normal unclassified origin may mask the lineage guard.
                events = tables.outbox_events
                await connection.execute(update(events).where(events.c.run_id == lease.run_id,
                    events.c.type == "run.admitted").values(
                        payload=events.c.payload.op("||")({"origin": "authenticated_human"})))
                child_grant = {**parent_grant, "grant_id": new_id("child-grant"),
                               "session_id": child["session_id"]}
                if boundary == "child":
                    await connection.execute(insert(tables.session_grants).values(**child_grant))
    run_id = start_human(second, trusted=boundary != "unclassified", before_execute=boundary_before,
                         child=boundary in ("child", "child_issue"))
    assert second.probe.looked == []
    assert second.result(run_id).status.value == "waiting_approval"
    assert not any(op["grant_id"] for op in runtime_db.rows("operations", "run_id=:r", {"r": run_id}))
    if boundary == "child_issue":
        # Let the call ask first, then provide the same otherwise valid grant.
        # Its issuance refusal must independently depend on the child's lineage.
        runtime_db.execute(insert(tables.session_grants).values(**child_grant))
    if boundary in ("unclassified", "missing_origin", "child", "child_issue", "ended"):
        from agentogami.kernel.policy.decisions import DecisionConflict
        with pytest.raises(DecisionConflict):
            grant_decision(second, authority, run_id)
    if child_grant is not None:
        assert runtime_db.rows("session_grants", "grant_id=:g", {"g": child_grant["grant_id"]}) == [child_grant]
        assert runtime_db.rows("session_grants", "grant_id=:g", {"g": parent_grant["grant_id"]}) == [parent_grant]


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_session_grant_decision_atomicity(runtime_db, monkeypatch, fault):
    from sqlalchemy.ext.asyncio import AsyncSession
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.policy import decisions
    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    notified = []
    snapshot = runtime_db.snapshot()

    async def check(engine):
        real_commit, real_emit = AsyncSession.commit, decisions.emit

        async def lost_ack(session):
            await real_commit(session)
            raise OSError("injected lost grant COMMIT acknowledgment")

        async def rollback():
            raise RuntimeError("injected grant transaction rollback")

        def fail_outbox(uow, draft):
            real_emit(uow, draft)
            uow.before_commit(rollback)

        async def notified_once(run_id, scope):
            notified.append(run_id)
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority, tools=[ask_probe_tools.write.spec],
                                    clock=rig.clock, approvals_decided=notified_once)
        with monkeypatch.context() as patch:
            if fault == "lost_ack":
                patch.setattr(AsyncSession, "commit", lost_ack)
            else:
                patch.setattr(decisions, "emit", fail_outbox)
            with pytest.raises(StateUnavailable if fault == "lost_ack" else RuntimeError) as caught:
                await service.decide(approval["approval_id"],
                    rig.principal().model_copy(update={"subject_id": "reviewer"}), "approve_for_session", 0)
            if fault == "lost_ack":
                assert caught.value.commit_unknown
    runtime_db.run(check)
    assert notified == [] and rig.probe.looked == []
    if fault == "rollback":
        assert runtime_db.snapshot() == snapshot
    else:
        [after] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
        [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
        assert after["status"] == "approved" and after["consumed_at"] is None
        assert grant["approval_id"] == after["approval_id"]
        from agentogami.kernel.policy.decisions import DecisionConflict
        with pytest.raises(DecisionConflict):
            runtime_db.run(lambda engine: ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority,
                tools=[ask_probe_tools.write.spec], clock=rig.clock, approvals_decided=lambda *args: None).decide(
                    approval["approval_id"], rig.principal().model_copy(update={"subject_id": "reviewer"}),
                    "approve_for_session", 0))


def test_session_grant_expiry_during_issuance_rolls_back(runtime_db, monkeypatch):
    from datetime import timedelta
    from agentogami.kernel.policy import decisions
    from agentogami.kernel.policy.decisions import DecisionConflict
    from agentogami.kernel.state import tables
    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id)
        .values(expires_at=rig.clock() + timedelta(seconds=1)))
    original = decisions.issue

    async def expires_while_issuing(*args, **kwargs):
        grant = await original(*args, **kwargs)
        assert grant is not None
        rig.clock.advance(2)
        return grant
    monkeypatch.setattr(decisions, "issue", expires_while_issuing)
    with pytest.raises(DecisionConflict):
        grant_decision(rig, authority, run_id)
    assert runtime_db.rows("approvals", "run_id=:r", {"r": run_id})[0]["status"] == "pending"
    assert not runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert rig.probe.looked == []


def test_session_grant_followup_rechecks_giver(runtime_db, monkeypatch):
    from agentogami.testing.fakes.connector import FakeConnector
    rig, authority = grant_rig(runtime_db, monkeypatch)
    destination = FakeConnector("WRITE_IDEMPOTENT")
    sends = []

    class Destination:
        async def send(self, payload, *, key):
            sends.append(authorized_action().prepared.call_key)
            receipt = await destination.send(payload, key=key)
            if len(sends) == 2:
                authority.roles = frozenset()
                raise TimeoutError("grant giver lost authority after uncertain write")
            return receipt

    with bind(Destination()):
        run_id = start_human(rig)
        grant_decision(rig, authority, run_id)
        resume(rig, run_id)
    assert len(sends) == 2 and destination.effect_count() == 2
    [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert grant["end_reason"] == "authority_lost"
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert next(op for op in operations if op["grant_id"])["status"] == "unknown"


def test_session_grant_final_declaration_keeps_original_callback_at_f3(runtime_db, pg_schema, monkeypatch):
    from agentogami.contracts import AgentSpec, ToolCost
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.reference.writes import fixture_client

    original = ask_probe_tools.write
    with monkeypatch.context() as constructor:
        grant_rig(runtime_db, constructor)
        binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", binding)
    [fixture] = binding.fixtures
    assert fixture.spec == binding.spec and fixture.callback is binding.fn is original.fn
    assert binding.spec.effect is EffectClass.WRITE_IDEMPOTENT
    assert binding.spec.cost == ToolCost(per_call=19) and binding.spec.idempotency_window_s == 60.0
    assert binding.spec.lookup_outcome is None and fixture.bind is original.fixtures[0].bind
    assert (fixture.args, fixture.resource_key, fixture.payload) == (
        {"key": "fixture"}, "probe:fixture", {"key": "fixture"})
    assert (fixture.principal, fixture.reviewer) == (original.fixtures[0].principal, original.fixtures[0].reviewer)

    client = fixture_client()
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
    assert proof.effects == 1 and proof.status == "succeeded" and proof.result_status == "completed"


@pytest.mark.parametrize("limit", ["deadline", "budget"])
def test_session_grant_cannot_bypass_late_time_or_budget(runtime_db, monkeypatch, limit):
    from agentogami.kernel.state import tables
    from agentogami.kernel.dispatch import admission
    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)
    grant_decision(rig, authority, run_id)
    real_usable = admission.usable
    exercised = []

    async def after_giver(uow, run, *args, **kwargs):
        granted = await real_usable(uow, run, *args, **kwargs)
        if granted is not None:
            exercised.append(granted)
            if limit == "deadline":
                rig.clock.advance((run.deadline - rig.clock()).total_seconds())
            else:
                await uow.session.execute(update(tables.budget_scopes).where(
                    tables.budget_scopes.c.key == run.run_id).values(allowance=0))
        return granted
    monkeypatch.setattr(admission, "usable", after_giver)
    async def lease_outlives_deadline(engine, lease):
        from datetime import timedelta
        async with engine.begin() as connection:
            await connection.execute(update(tables.runs).where(tables.runs.c.run_id == run_id)
                .values(lease_expires_at=rig.deadline + timedelta(seconds=60)))
    resume(rig, run_id, before_execute=lease_outlives_deadline if limit == "deadline" else None)
    assert exercised and len(rig.probe.looked) == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1
    assert not any(op["grant_id"] for op in runtime_db.rows("operations", "run_id=:r", {"r": run_id}))


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_session_grant_admission_commit_is_before_destination(runtime_db, monkeypatch, fault):
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.state import tables
    from sqlalchemy.ext.asyncio import AsyncSession
    rig, authority = grant_rig(runtime_db, monkeypatch)
    run_id = start_human(rig)
    grant_decision(rig, authority, run_id)
    real_commit = AsyncSession.commit
    injected = []

    async def commit(session):
        found = None if injected else (await session.execute(select(tables.operations.c.op_id).where(
            tables.operations.c.run_id == run_id, tables.operations.c.grant_id.is_not(None),
            tables.operations.c.status == "admitted"))).first()
        if found:
            injected.append(True)
            if fault == "rollback":
                raise RuntimeError("injected before grant admission commit")
        await real_commit(session)
        if found:
            raise OSError("injected grant admission lost acknowledgment")
    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", commit)
        with pytest.raises((StateUnavailable, RuntimeError)):
            resume(rig, run_id)
    assert injected and len(rig.probe.looked) == 1
    granted = runtime_db.rows("operations", "run_id=:r AND grant_id IS NOT NULL", {"r": run_id})
    assert len(granted) == (fault == "lost_ack")
    assert all(op["status"] == "admitted" for op in granted)
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == (2 if fault == "lost_ack" else 1)


def test_session_grant_end_unknown_or_foreign_session_is_hidden(runtime_db, monkeypatch):
    from agentogami.contracts import NotFound
    rig, _, run_id = prime_grant(runtime_db, monkeypatch)

    async def check(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            for actor, session in [(rig.principal(), "absent-session"),
                    (rig.principal().model_copy(update={"subject_id": "other"}), rig.session_id),
                    (rig.principal().model_copy(update={"tenant_id": "other"}), rig.session_id)]:
                with pytest.raises(NotFound):
                    await runtime._end_session(actor, session)
            await runtime._end_session(rig.principal(), rig.session_id)
            await runtime._end_session(rig.principal(), rig.session_id)
    runtime_db.run(check)
    assert len([event for event in rig.events(run_id) if event["type"] == "session.ended"]) == 1


@pytest.mark.parametrize("redacted", [False, True])
def test_session_grant_uses_scoped_envelope_when_payload_name_is_redacted(runtime_db, monkeypatch, redacted):
    from agentogami.kernel.policy.decisions import DecisionConflict
    rig, authority = grant_rig(runtime_db, monkeypatch)
    # Synthetic token-shaped session name: payload redaction must not erase the
    # envelope's authoritative session boundary or its irreversible ending.
    if redacted:
        rig.session_id = "sk-ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
    rig.census = StreamCensus([rig.turns[0], Turn(text="done")])
    run_id = start_human(rig)
    admitted = next(e for e in rig.events(run_id) if e["type"] == "run.admitted")
    assert (admitted["payload"]["session_id"] != rig.session_id) is redacted
    grant_decision(rig, authority, run_id)
    resume(rig, run_id)

    async def end(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime._end_session(rig.principal(), rig.session_id)
    runtime_db.run(end)
    second, second_authority = grant_rig(runtime_db, monkeypatch)
    second.client_id, second.session_id = rig.client_id, rig.session_id
    second_id = start_human(second)
    with pytest.raises(DecisionConflict):
        grant_decision(second, second_authority, second_id)
    assert second.probe.looked == []
    assert not runtime_db.rows("session_grants", "session_id=:s AND ended_at IS NULL", {"s": rig.session_id})


@pytest.mark.parametrize("coordinate", ["session_id", "root_run_id", "parent_run_id"])
def test_session_grant_refuses_admission_envelope_from_another_run_boundary(runtime_db, monkeypatch, coordinate):
    from agentogami.contracts import GuardViolation
    from agentogami.kernel.state import tables
    rig, _ = grant_rig(runtime_db, monkeypatch)

    async def forge_envelope(engine, runtime, lease):
        async with engine.begin() as connection:
            events = tables.outbox_events
            await connection.execute(update(events).where(events.c.run_id == lease.run_id,
                events.c.type == "run.admitted").values(**{coordinate: new_id("foreign")}))

    with pytest.raises(GuardViolation, match="workspace admission differs from its run"):
        start_human(rig, before_execute=forge_envelope)
    assert rig.census.requests == [] and rig.probe.looked == []
    assert not runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})


def test_session_end_meeting_a_held_policy_lock_is_a_retryable_unavailable_and_writes_nothing(runtime_db, monkeypatch):
    """Review MINOR-5 of reference run 9's hang fix: ending a session takes the client's policy lock EXCLUSIVE, bounded by
    's 2 s (`lock_exclusive`). A held lock is refused as `StateUnavailable(commit_unknown=False)` (the route answers
    503, the caller may retry), never a raw store error (HTTP 500); nothing is written, and a later end succeeds.
    Plant: the typed busy escapes `_end_session` as it is."""
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.state import tables
    from agentogami.testing.lock_busy import policy_lock_held
    rig, _, run_id = prime_grant(runtime_db, monkeypatch)

    async def check(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            async with policy_lock_held(engine, rig.client_id):
                with pytest.raises(StateUnavailable) as refused:
                    await runtime._end_session(rig.principal(), rig.session_id)
            assert refused.value.commit_unknown is False
            async with engine.connect() as conn:
                ended = (await conn.execute(select(tables.outbox_events.c.seq).where(
                    tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "session.ended"))).all()
            assert ended == [], "a refused session end wrote its event"
            await runtime._end_session(rig.principal(), rig.session_id)
    runtime_db.run(check)
    assert len([event for event in rig.events(run_id) if event["type"] == "session.ended"]) == 1
