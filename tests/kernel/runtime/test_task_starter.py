"""04.42: actual Tasks creation, durable claims and the existing run admission."""
import asyncio

import httpx
import pytest
from sqlalchemy import select, update

from agentogami.kernel.runtime import Runtime
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest
from test_tasks import task_rig, task_rows, task_start


def approved_task(db, monkeypatch, **kwargs):
    from test_tasks import task_decide
    from test_dispatch_admission import resume
    rig, authority = task_rig(db, monkeypatch, max_runs=2, **kwargs)
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    return rig, authority, task


async def starter_for(rig, authority, engine, client):
    from agentogami.hosts.task_starter import TaskStarter
    runtime = await rig.wired(engine, client)
    assembled = await runtime._assembler.assemble(runtime._spec_ref)
    tools, _ = runtime._assembler._assembled_tools(runtime._spec_ref, engine=assembled.engine)
    return runtime, TaskStarter(runtime, authority=authority, tools=tools, controls=runtime._assembler._tasks.controls)


@pytest.mark.postgres
def test_task_runs_in_own_session_and_start_is_idempotent(runtime_db, monkeypatch):
    rig, authority = task_rig(runtime_db, monkeypatch, max_runs=2)
    # First creation is ordinary within allowance. A second run is an approved
    # task limit, so use the existing real approval path rather than seeding rows.
    from test_tasks import task_decide
    from test_dispatch_admission import resume
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    assert callable(getattr(Runtime, "_start_task", None)), "task claims need a private atomic runtime admission binding"
    from agentogami.hosts.task_starter import TaskStarter

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            assembled = await runtime._assembler.assemble(runtime._spec_ref)
            tools, _ = runtime._assembler._assembled_tools(runtime._spec_ref, engine=assembled.engine)
            starter = TaskStarter(runtime, authority=authority, tools=tools, controls=runtime._assembler._tasks.controls)
            first, second = await asyncio.gather(
                starter.claim(rig.principal(), task["task_id"]),
                starter.claim(rig.principal(), task["task_id"]))
            assert first == second and first.seq == 1
            # Lose the starter after its durable claim but before admission.
            restarted = TaskStarter(runtime, authority=authority, tools=tools, controls=runtime._assembler._tasks.controls)
            recovered = await restarted.claim(rig.principal(), task["task_id"])
            assert recovered == first
            left, right = await asyncio.gather(runtime._start_task(first), runtime._start_task(recovered))
            assert left == right
            async with engine.connect() as conn:
                run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == left))).mappings().one()
                request = (await conn.execute(select(tables.run_requests).where(
                    tables.run_requests.c.run_id == left))).mappings().one()
            assert run["session_id"] == task["task_session_id"] != rig.session_id
            assert request["request_key"] == request_key_digest("task:" + task["task_id"] + ":1")
            assert task["objective"] in run["input"]
            assert set(run["scope"]["allowed_tools"]) <= set(task["scope_snapshot"]["allowed_tools"])
            assert run["deadline"].isoformat().replace("+00:00", "Z") == task["scope_snapshot"]["deadline"]
            caller = await runtime._start_authenticated(rig.principal(), rig.session_id, "Continue our conversation", "caller-next")
            assert caller != left
            return left
    started = runtime_db.run(scenario)
    assert len(runtime_db.rows("runs", "session_id=:s", {"s": task["task_session_id"]})) == 1
    assert runtime_db.rows("session_grants", "session_id=:s", {"s": task["task_session_id"]}) == []
    assert runtime_db.rows("outbox_events", "run_id=:r AND type='run.admitted'", {"r": started})[0]["payload"]["origin"] == "unclassified"


@pytest.mark.postgres
def test_task_claim_replay_is_exact_after_ack_loss(runtime_db, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import Conflict, GuardViolation
    from agentogami.hosts.task_start_schema import starts
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            # Real COMMIT, then discard the response and reconstruct both host objects.
            await runtime._start_task(claim)
            runtime, starter = await starter_for(rig, authority, engine, client)
            same = await starter.claim(rig.principal(), task["task_id"])
            run_id = await runtime._start_task(same)
            assert await runtime._start_task(claim) == run_id
            with pytest.raises(Conflict):
                await runtime._start_task(replace(claim, input="changed request"))
            with pytest.raises(Conflict):
                await runtime.start(claim.principal, claim.session_id, claim.input, claim.request_key)
            # Corruption of a frozen request must not be blessed by reconstructing
            # a new host object from the row with its old digest.
            async with engine.begin() as conn:
                await conn.execute(update(starts).where(starts.c.task_id == task["task_id"])
                                   .values(input="changed stored brief"))
            with pytest.raises(GuardViolation, match="frozen"):
                await starter.claim(rig.principal(), task["task_id"])
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_continue_task_reserves_the_critic_claim_key_prefix_for_the_critic_host(runtime_db, monkeypatch):
    """04.99 F5: `critic:` claims are hidden from every worker, so an ordinary caller must not be able to make one."""
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_start_schema import starts
    from agentogami.hosts.task_starter import CRITIC_HOST
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            for key in ("critic:x", "critic:"):
                with pytest.raises(GuardViolation, match="reserved for the critic host"):
                    await starter.continue_task(rig.principal(), task["task_id"], "Continue", key)
            with pytest.raises(GuardViolation, match="reserved for the critic host"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "critic:y", critic_host=object())
            # any other key is judged by the ordinary rules (the first run is still active), never as reserved
            with pytest.raises(GuardViolation, match="active"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "criticism")
            # the critic host's sentinel passes the prefix gate and meets the same ordinary rules
            with pytest.raises(GuardViolation, match="active"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "critic:z", critic_host=CRITIC_HOST)
            async with engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_task_uncertain_committed_write_blocks_resume_and_new_start(runtime_db, monkeypatch):
    from contextlib import asynccontextmanager
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_start_schema import starts, automatic_resumes
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.kernel.state.namespaces import NamespaceStore
    from agentogami.testing.fakes.connector import ResponseLost
    from execute_harness import StreamCensus, Turn, Call
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=True, spend=5_000_000)
    rig.census = StreamCensus([Turn(calls=(Call("attach_task", {"task": task["task_id"],
        "session": task["task_session_id"]}),)), Turn(text="done")])
    original = NamespaceStore.transaction
    holder, committed = {}, []
    @asynccontextmanager
    async def lose_reply(store):
        action = authorized_action()
        async with original(store) as tx:
            yield tx
        if action is not None and action.prepared.tool == "attach_task":
            from agentogami.hosts.task_schema import links
            async with holder["engine"].connect() as conn:
                committed.extend((await conn.execute(select(links).where(
                    links.c.task_id == task["task_id"], links.c.target == task["task_session_id"]))).mappings())
            assert len(committed) == 1, "observe destination commit before losing reply"
            await holder["remote"].cancel(action.prepared.call_key[0], rig.principal())
            raise ResponseLost("task effect committed; acknowledgement lost")
    monkeypatch.setattr(NamespaceStore, "transaction", lose_reply)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            holder.update(remote=await rig.wired(engine, client), engine=engine)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("uncertain-write", 1)
            await runtime.execute(lease)
            assert (await runtime.result(run_id, rig.principal())).status.value == "needs_reconciliation"
            await Scanner(runtime).scan_once()
            with pytest.raises(GuardViolation, match="active"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "unsafe-next")
            assert await runtime.claim("must-not-replay", 1) == []
            async with engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
                assert (await conn.execute(select(automatic_resumes).where(automatic_resumes.c.task_id == task["task_id"]))).all() == []
                operations = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()
            assert len(committed) == 1 and len(operations) == 1 and operations[0]["status"] == "unknown"
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_task_revoked_owner_cannot_strand_context_terminal_transaction(runtime_db, monkeypatch):
    from agentogami.hosts.task_schema import tasks, todos
    from agentogami.hosts.task_start_schema import starts
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=True)
    rig.window = 64_000
    async def scenario(engine):
        async with engine.begin() as conn:
            await conn.execute(update(todos).where(todos.c.task_id == task["task_id"]).values(
                items=[{"id": "checkpoint", "content": "x" * 260_000, "status": "pending"}]))
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("losing-owner", 1)
            original = starter.context_exhausted
            revoked = []
            async def revoke_at_terminal(uow, run):
                # Fresh context must be read while owned. Revoke only at the
                # fenced terminal callback whose transaction this case proves.
                assert run.run_id == run_id and run.generation == lease.generation
                await uow.session.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                    owner_subject_id="new-owner", members=[]))
                revoked.append(run_id)
                await original(uow, run)
            monkeypatch.setattr(starter, "context_exhausted", revoke_at_terminal)
            sent_before = len(rig.census.requests)
            await runtime.execute(lease)
            assert (await runtime.result(run_id, rig.principal())).status.value == "limit_reached"
            assert revoked == [run_id] and len(rig.census.requests) == sent_before
            async with engine.connect() as conn:
                assert (await conn.execute(select(starts.c.context_exhausted_generation).where(
                    starts.c.run_id == run_id))).scalar_one() is None
                assert (await conn.execute(select(tasks.c.owner_subject_id, tasks.c.members).where(
                    tasks.c.task_id == task["task_id"]))).one() == ("new-owner", [])
                assert (await conn.execute(select(tables.reservations.c.attempt_id).where(
                    tables.reservations.c.run_id == run_id,
                    tables.reservations.c.status != "settled"))).all() == []
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_task_approval_wake_keeps_run_and_does_not_charge_automation(runtime_db, monkeypatch):
    from agentogami.contracts import PolicyApprovalSpec
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_start_schema import starts, automatic_resumes
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from execute_harness import StreamCensus, Turn, Call
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=True, spend=5_000_000)
    rig.agent = rig.agent.model_copy(update={"policy": rig.agent.policy.model_copy(update={"approvals": {
        "attach_task": PolicyApprovalSpec(reviewers={"role": "supervisor"})}})})
    rig.census = StreamCensus([Turn(calls=(Call("attach_task", {"task": task["task_id"],
        "session": task["task_session_id"]}),)), Turn(text="done")])
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("approval-task", 1)
            await runtime.execute(lease)
            assert (await runtime.result(run_id, rig.principal())).status.value == "waiting_approval"
            await Scanner(runtime).scan_once()
            assert await runtime.claim("approval-still-pending", 1) == []
            async with engine.connect() as conn:
                approval = (await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id == run_id))).mappings().one()
            tools, _ = runtime._assembler._assembled_tools(runtime._spec_ref)
            service = ApprovalDecisions(runtime._units, authority, tools=tools, clock=rig.clock,
                approvals_decided=runtime.approvals_decided)
            await service.decide(approval["approval_id"], rig.principal().model_copy(update={"subject_id": "reviewer"}),
                                 "approve", approval["revision"])
            [resumed] = await runtime.claim("approved-task", 1)
            assert resumed.run_id == run_id
            await runtime.execute(resumed)
            assert (await runtime.result(run_id, rig.principal())).status.value == "completed"
            async with engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
                assert (await conn.execute(select(automatic_resumes).where(automatic_resumes.c.task_id == task["task_id"]))).all() == []
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["paused", "creator", "deadline"])
def test_task_admission_rechecks_state_and_creator(runtime_db, monkeypatch, change):
    from datetime import timedelta
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_schema import tasks
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            if change == "paused":
                async with engine.begin() as conn:
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"])
                                       .values(state="paused", revision=tasks.c.revision + 1))
            elif change == "creator":
                authority.missing = True
            else:
                runtime._clock = lambda: rig.deadline + timedelta(seconds=1)
            with pytest.raises(GuardViolation):
                await runtime._start_task(claim)
            async with engine.connect() as conn:
                assert (await conn.execute(select(tables.run_requests.c.run_id).where(
                    tables.run_requests.c.request_key == request_key_digest(claim.request_key)))).first() is None
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("automatic", [True, False])
def test_task_interrupted_resume_charges_one_approved_generation(runtime_db, monkeypatch, automatic):
    from agentogami.hosts.task_start_schema import automatic_resumes
    from agentogami.hosts.scanner import Scanner
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=automatic)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("killed-task-worker", 1)
            assert lease.run_id == run_id
            rig.clock.advance(runtime._lease.total_seconds() + 1)
            # Recover a genuinely expired worker, then lose and rediscover wake.
            await runtime.recover(run_id)
            runtime, starter = await starter_for(rig, authority, engine, client)
            errors = []
            resume_request = runtime._request_resume
            async def observe(*args, **kwargs):
                try:
                    return await resume_request(*args, **kwargs)
                except Exception as error:
                    errors.append(error)
                    raise
            runtime._request_resume = observe
            await asyncio.gather(Scanner(runtime).scan_once(), Scanner(runtime).scan_once())
            assert errors == [], str(errors)
            async with engine.connect() as conn:
                row = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
                charges = (await conn.execute(select(automatic_resumes).where(
                    automatic_resumes.c.task_id == task["task_id"]))).mappings().all()
            assert row["resume_requested"] is automatic, "scanner must rediscover only approved interrupted task work"
            assert len(charges) == int(automatic)
            if not automatic:
                assert await runtime.claim("must-wait", 1) == []
                return
            [second] = await runtime.claim("replacement", 1)
            # Recovery fences the dead worker once; the replacement claim advances again.
            assert charges[0]["generation"] == lease.generation + 1
            assert second.run_id == run_id and second.generation == charges[0]["generation"] + 1
            rig.clock.advance(runtime._lease.total_seconds() + 1)
            await runtime.recover(run_id)
            await Scanner(runtime).scan_once()
            assert await runtime.claim("cap-exhausted", 1) == []
            async with engine.connect() as conn:
                assert len((await conn.execute(select(automatic_resumes).where(
                    automatic_resumes.c.task_id == task["task_id"]))).all()) == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["disable", "pause", "reviewer", "creator"])
def test_task_automatic_wake_rechecks_before_worker_claim(runtime_db, monkeypatch, change):
    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.scanner import Scanner
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=True)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("lost", 1)
            rig.clock.advance(runtime._lease.total_seconds() + 1)
            await runtime.recover(run_id)
            await Scanner(runtime).scan_once()
            async with engine.connect() as conn:
                assert (await conn.execute(select(tables.runs.c.resume_requested).where(
                    tables.runs.c.run_id == run_id))).scalar_one() is True
            if change in {"disable", "pause"}:
                async with engine.begin() as conn:
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                        **({"auto_resume": False, "resume_cap": 0} if change == "disable" else {"state": "paused"}),
                        revision=tasks.c.revision + 1))
            elif change == "reviewer":
                authority.roles = frozenset()
            else:
                authority.missing = True
            assert await runtime.claim("must-not-reactivate", 1) == [], "revocation must beat a queued automatic wake"
            if change == "disable":
                # Disabling automation must not confiscate the human's existing
                # explicit resume path. The old automatic charge remains evidence.
                await runtime.resume(run_id, rig.principal())
                [manual] = await runtime.claim("explicit-human", 1)
                assert manual.run_id == run_id
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("automatic", [True, False])
def test_task_context_relation_preserves_goal_and_scope(runtime_db, monkeypatch, automatic):
    import test_tasks
    from agentogami.contracts import NotFound
    from agentogami.hosts.task_start_schema import starts
    from agentogami.hosts.scanner import Scanner
    original = "  Preserve this goal exactly.\nخط دوم  "
    monkeypatch.setattr(test_tasks, "OBJECTIVE", original)
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=automatic)
    rig.window = 64_000  # Smallest validated window, as test_runtime_stop's actual fit test.
    async def scenario(engine):
        from agentogami.hosts.task_schema import todos
        async with engine.begin() as conn:
            await conn.execute(update(todos).where(todos.c.task_id == task["task_id"]).values(
                items=[{"id": "checkpoint", "content": "x" * 260_000, "status": "pending"}]))
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            first = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("actual-context-limit", 1)
            sent = len(rig.census.requests)
            await runtime.execute(lease)
            assert len(rig.census.requests) == sent
            async with engine.connect() as conn:
                before = (await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).mappings().one()
                prior = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == first))).mappings().one()
            assert prior["status"] == "limit_reached" and prior["limit_reason"] == "context"
            assert before["context_exhausted_generation"] == lease.generation, "only genuine exhaustion records continuation authority"
            await asyncio.gather(Scanner(runtime).scan_once(), Scanner(runtime).scan_once())
            if not automatic:
                async with engine.connect() as conn:
                    assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
                claim = await starter.continue_task(rig.principal(), task["task_id"], "Please continue", "human-next")
                await runtime._start_task(claim)
            links = await starter.continuations(rig.principal(), task["task_id"])
            [link] = links
            assert link.notice == "Continued in a new session because the conversation got too long"
            assert link.previous_session_id == task["task_session_id"]
            assert link.session_id != task["task_session_id"]
            async with engine.connect() as conn:
                successor = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == link.run_id))).mappings().one()
                count = (await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()
                grants = (await conn.execute(select(tables.session_grants).where(
                    tables.session_grants.c.session_id == link.session_id))).all()
            assert len(count) == 2 and grants == []
            assert successor["input"].startswith(original + "\n\nTask brief:")
            assert successor["deadline"] == prior["deadline"]
            assert successor["scope"]["limits"]["spend"] <= task["spend_limit"]
            with pytest.raises(NotFound):
                await starter.continuations(rig.principal().model_copy(update={"tenant_id": "other"}), task["task_id"])
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("bound", [0, 10])
def test_task_successor_waits_for_immutable_accounting(runtime_db, monkeypatch, bound):
    from uuid import uuid4
    from agentogami.kernel.budget import Admitted
    from agentogami.contracts import (Conflict, Cost, GuardViolation, ReservationPurpose,
                                   RunIdentity, StaleGeneration)
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_start_schema import starts
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            first = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("accounting", 1)
            async with runtime._units(lease.scope) as uow:
                run = await uow.runs.get(first)
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                    run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=None, segment_id=lease.segment_id,
                    policy_revision=run.policy_revision, generation=lease.generation)
                attempt = uuid4().hex
                held = await runtime._budget.admit(uow, attempt, runtime._budget.scope_keys(identity),
                    Cost(amount=bound, currency="USD"), ReservationPurpose.MAIN,
                    fence=lease.fence, segment_id=lease.segment_id)
                assert isinstance(held, Admitted)
            # An explicit cancellation is terminal but never a refund or a usage answer.
            await runtime.cancel(first, rig.principal())
            requests_before_recovery = len(rig.census.requests)
            assert await runtime.release(lease)
            await Scanner(runtime).scan_once()
            assert (await runtime.result(first, rig.principal())).status.value == "cancelled"
            async with runtime._units(lease.scope) as uow:
                recovered = await uow.runs.get(first)
                assert recovered.generation > lease.generation
                with pytest.raises(StaleGeneration):
                    await runtime.fence(uow, lease.fence)
            assert len(rig.census.requests) == requests_before_recovery
            with pytest.raises(GuardViolation, match="accounting"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "next")
            async with engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).all()) == 1
            # Late actual usage above the original bound is charged in full.
            async with runtime._units(lease.scope) as uow:
                await runtime._budget.settle(uow, attempt, Cost(amount=80, currency="USD"))
            claim = await starter.continue_task(rig.principal(), task["task_id"], "Continue", "next")
            assert claim.seq == 2
            with pytest.raises(GuardViolation):
                await starter.continue_task(rig.principal(), task["task_id"], "another", "other-key")
            second = await runtime._start_task(claim)
            with pytest.raises(Conflict):
                await runtime.resume(first, rig.principal())
            async with runtime._units(lease.scope) as uow:
                # Once SETTLED, a contradictory late result cannot change the ledger.
                settled = await runtime._budget.settle(uow, attempt, Cost(amount=99, currency="USD"))
                assert settled.actual.amount == 80
                successor = await uow.runs.get(second)
                assert successor.scope.limits.spend == 20
            with pytest.raises(GuardViolation):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "next-changed")
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["disable", "reviewer"])
def test_task_fresh_automatic_session_rechecks_before_first_worker(runtime_db, monkeypatch, change):
    from agentogami.hosts.task_schema import tasks, todos
    from agentogami.hosts.task_start_schema import starts
    from agentogami.hosts.scanner import Scanner
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=True)
    rig.window = 64_000
    async def scenario(engine):
        async with engine.begin() as conn:
            await conn.execute(update(todos).where(todos.c.task_id == task["task_id"]).values(
                items=[{"id": "checkpoint", "content": "x" * 260_000, "status": "pending"}]))
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("exhausted", 1)
            await runtime.execute(lease)
            await Scanner(runtime).scan_once()
            async with engine.connect() as conn:
                successor = (await conn.execute(select(starts).where(
                    starts.c.task_id == task["task_id"], starts.c.seq == 2))).mappings().one()
            assert successor["authorization_op_id"] is not None and successor["status"] == "admitted"
            if change == "disable":
                async with engine.begin() as conn:
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                        auto_resume=False, resume_cap=0, revision=tasks.c.revision + 1))
            else:
                authority.roles = frozenset()
            assert await runtime.claim("revoked-before-first-worker", 1) == [], "fresh automatic work must recheck its approved authority"
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_task_pair_integrity_refusal_does_not_authorize_fresh_session(runtime_db, monkeypatch):
    from dataclasses import replace
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from agentogami.kernel.context.pairs import PairIntegrity
    from agentogami.hosts.task_start_schema import starts
    from agentogami.hosts.scanner import Scanner
    rig, authority, task = approved_task(runtime_db, monkeypatch, auto_resume=True)
    original = PairIntegrity.wrap_model_request
    async def malformed(self, ctx, *, request_context, handler):
        broken = replace(request_context, messages=[*request_context.messages,
            ModelResponse(parts=[ToolCallPart("read_task", {"task": task["task_id"]}, "missing-result")])])
        return await original(self, ctx, request_context=broken, handler=handler)
    monkeypatch.setattr(PairIntegrity, "wrap_model_request", malformed)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("broken-pairs", 1)
            sent = len(rig.census.requests)
            await runtime.execute(lease)
            assert len(rig.census.requests) == sent
            await Scanner(runtime).scan_once()
            async with engine.connect() as conn:
                run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
                claims = (await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).mappings().all()
            assert run["status"] == "limit_reached" and run["limit_reason"] == "context"
            assert len(claims) == 1 and claims[0]["context_exhausted_generation"] is None
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_task_successor_waits_for_descendant_and_counts_root_once(runtime_db, monkeypatch):
    from uuid import uuid4
    from agentogami.contracts import AuthorizedAction, Cost, GuardViolation, ReservationPurpose, RunDeps, RunIdentity, StaleGeneration
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.dispatch.prepare import prepare
    from agentogami.kernel.runtime.stop import RunStop
    from agentogami.kernel.budget import Admitted
    from agentogami.kernel.budget.children import ChildAdmission
    from agentogami.hosts.task_schema import todos
    from test_child_admission import DECLARATION
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    rig.window = 64_000
    async def scenario(engine):
        async with engine.begin() as conn:
            await conn.execute(update(todos).where(todos.c.task_id == task["task_id"]).values(
                items=[{"id": "checkpoint", "content": "x" * 260_000, "status": "pending"}]))
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            first = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            [lease] = await runtime.claim("parent", 1)
            async with runtime._units(lease.scope) as uow:
                parent = await uow.runs.get(first)
            identity = RunIdentity(principal=parent.principal, acting_as=None, session_id=parent.session_id,
                run_id=first, root_run_id=first, parent_run_id=None, segment_id=lease.segment_id,
                generation=lease.generation, policy_revision=parent.policy_revision)
            deps = RunDeps(identity=identity, scope=parent.scope, stop=RunStop())
            scope = parent.scope.model_copy(update={"depth": 1, "allowed_tools": frozenset(),
                "limits": parent.scope.limits.model_copy(update={"spend": 90})})
            prepared = prepare(identity, DECLARATION, tool_call_id="accounted-child", args={
                "spec_ref": runtime._spec_ref.model_dump(mode="json"), "input": "child work"})
            action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
                idempotency_key=prepared.op_id, generation=lease.generation)
            async def authorize(uow, stored, passed_deps, passed_action, ref):
                # Existing trusted fixture port; real child admission/allocation.
                assert stored == parent and passed_deps == deps and passed_action == action and ref == runtime._spec_ref
                return ChildAdmission(scope, 1)
            runtime._child_authorize = authorize
            runtime._run_spec_resolver = runtime._assembler.resolve_run_spec
            child = await runtime.start_child(deps, action, runtime._spec_ref, "child work", scope)
            [child_lease] = await runtime.claim("child", 1)
            assert child_lease.run_id == child
            async with runtime._units(child_lease.scope) as uow:
                stored = await uow.runs.get(child)
                child_identity = identity.model_copy(update={"run_id": child, "session_id": stored.session_id,
                    "parent_run_id": first, "generation": child_lease.generation, "segment_id": child_lease.segment_id})
                attempt = uuid4().hex
                held = await runtime._budget.admit(uow, attempt, runtime._budget.scope_keys(child_identity),
                    Cost(amount=0, currency="USD"), ReservationPurpose.MAIN,
                    fence=child_lease.fence, segment_id=child_lease.segment_id)
                assert isinstance(held, Admitted)
            # Admit child work while the task is active. Parent exhaustion then
            # makes it wait for input; no new child work may enter after that,
            # but this existing receipt must remain settleable and count once.
            await runtime.execute(lease)
            with pytest.raises(GuardViolation, match="active"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "next")
            await runtime.cancel(child, rig.principal())
            # This claimed worker never started executing. Hand it back through
            # the host/scanner path rather than launching work after cancellation.
            requests_before_recovery = len(rig.census.requests)
            assert await runtime.release(child_lease)
            await Scanner(runtime).scan_once()
            assert (await runtime.result(child, rig.principal())).status.value == "cancelled"
            async with runtime._units(child_lease.scope) as uow:
                recovered = await uow.runs.get(child)
                assert recovered.generation > child_lease.generation
                with pytest.raises(StaleGeneration):
                    await runtime.fence(uow, child_lease.fence)
            assert len(rig.census.requests) == requests_before_recovery
            with pytest.raises(GuardViolation, match="accounting"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "next")
            async with runtime._units(child_lease.scope) as uow:
                await runtime._budget.settle(uow, attempt, Cost(amount=80, currency="USD"))
            with pytest.raises(GuardViolation, match="accounting"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "next")
            async with runtime._units(child_lease.scope) as uow:
                assert await runtime._budget.release_child(uow, child)
            next_run = await runtime._start_task(await starter.continue_task(
                rig.principal(), task["task_id"], "Continue", "next"))
            async with runtime._units(child_lease.scope) as uow:
                successor = await uow.runs.get(next_run)
                assert successor.scope.limits.spend == 20
    runtime_db.run(scenario)
