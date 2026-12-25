"""04.46: durable task capacity and controls on actual task/run transactions."""
import asyncio
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agentogami.contracts import Conflict, GuardViolation
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.state import tables
from execute_harness import StreamCensus, Turn
from test_tasks import task_rig, task_rows, task_start
from test_task_starter import starter_for

pytestmark = pytest.mark.postgres


def created_tasks(db, monkeypatch, count=1, **caps):
    rig, authority = task_rig(db, monkeypatch)
    config = {**rig.agent.capabilities["tasks"], **caps}
    rig.agent = rig.agent.model_copy(update={"capabilities": {"tasks": config}})
    for _ in range(count):
        rig.census = StreamCensus(rig.turns)
        task_start(rig)
    result = task_rows(rig)
    assert len(result) == count, "use actual create_task callbacks, not seeded claims"
    return rig, authority, result


@pytest.mark.parametrize("cap", ["max_active_tasks_per_principal", "max_task_runs_per_deployment"])
def test_task_caps_serialize_last_slot_and_pending_replay(runtime_db, monkeypatch, cap):
    rig, authority, tasks = created_tasks(runtime_db, monkeypatch, 2, **{cap: 1})
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            outcomes = await asyncio.gather(*(starter.claim(rig.principal(), task["task_id"])
                for task in tasks), return_exceptions=True)
            claims = [value for value in outcomes if not isinstance(value, Exception)]
            assert len(claims) == 1, "one durable pending claim must own the last capacity slot"
            assert sum(isinstance(value, GuardViolation) for value in outcomes) == 1
            claim = claims[0]
            # Restart before runtime admission: the pending claim itself reserves capacity.
            runtime, starter = await starter_for(rig, authority, engine, client)
            assert await starter.claim(rig.principal(), claim.task_id) == claim
            other = next(task for task in tasks if task["task_id"] != claim.task_id)
            with pytest.raises(GuardViolation):
                await starter.claim(rig.principal(), other["task_id"])
            run_id = await runtime._start_task(claim)
            assert await runtime._start_task(claim) == run_id
            async with engine.connect() as conn:
                rows = (await conn.execute(select(starts).where(starts.c.client_id == rig.client_id))).all()
                assert len(rows) == 1
            # A separate conversation still gets its worker slot while task capacity is full.
            chat = await runtime._start_authenticated(rig.principal(), rig.session_id, "A question", "chat-capacity")
            leases = await runtime.claim("capacity-worker", 2)
            assert {lease.run_id for lease in leases} == {run_id, chat}
    runtime_db.run(scenario)


@pytest.mark.parametrize("deployment_cap", [1, 2])
def test_task_capacity_is_deployment_wide_but_principal_is_tenant_scoped(runtime_db, monkeypatch, deployment_cap):
    from uuid import uuid4
    rig, authority, [first] = created_tasks(runtime_db, monkeypatch,
        max_active_tasks_per_principal=1, max_task_runs_per_deployment=deployment_cap)
    async def claim(engine, task_id):
        async with httpx.AsyncClient(transport=rig.census) as client:
            _, starter = await starter_for(rig, authority, engine, client)
            return await starter.claim(rig.principal(), task_id)
    runtime_db.run(lambda engine: claim(engine, first["task_id"]))
    second_actor = rig.principal().model_copy(update={"tenant_id": "t2"})
    monkeypatch.setattr(rig, "principal", lambda: second_actor)
    rig.session_id = uuid4().hex
    rig.census = StreamCensus(rig.turns)
    task_start(rig)
    [second] = [row for row in task_rows(rig) if row["tenant_id"] == "t2"]
    if deployment_cap == 1:
        with pytest.raises(GuardViolation, match="deployment capacity"):
            runtime_db.run(lambda engine: claim(engine, second["task_id"]))
    else:
        assert runtime_db.run(lambda engine: claim(engine, second["task_id"])).seq == 1


def test_governed_state_tool_cannot_bypass_principal_task_cap(runtime_db, monkeypatch):
    import test_tasks as fixtures
    from test_task_mutations import mutate
    monkeypatch.setattr(fixtures, "TOOLS", fixtures.TOOLS | {"set_task_state"})
    rig, _, tasks = created_tasks(runtime_db, monkeypatch, 2, max_active_tasks_per_principal=1)
    first, second = tasks
    for task in tasks:
        mutate(rig, "set_task_state", {"task": task["task_id"], "expected_revision": task["revision"],
                                     "state": "active", "reason": "begin"})
    stored = {row["task_id"]: row for row in task_rows(rig)}
    assert stored[first["task_id"]]["state"] == "active"
    assert stored[second["task_id"]]["state"] == "open", "real state callback must not bypass host capacity"


def test_p115_a_cancelled_task_run_frees_its_principal_place_for_the_next_task(runtime_db, monkeypatch):
    """P115 (G3 runs 11-12): a task's run ended (here a Stop: `runtime.cancel`), the task stays `active` (task state is
    never run state, L6), and with one place per person every later claim was refused for good. A family that ended and
    quiesced holds no place: the next task of the same person is claimed, and the ended task is left as it is."""
    rig, authority, [first, second] = created_tasks(runtime_db, monkeypatch, 2, max_active_tasks_per_principal=1)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), first["task_id"]))
            with pytest.raises(GuardViolation, match="principal capacity"):   # live work holds the one place
                await starter.claim(rig.principal(), second["task_id"])
            await runtime.cancel(run_id, rig.principal())
            assert (await runtime.result(run_id, rig.principal())).status.value == "cancelled"
            return (await starter.claim(rig.principal(), second["task_id"])).task_id
    assert runtime_db.run(scenario) == second["task_id"]
    stored = {row["task_id"]: row["state"] for row in task_rows(rig)}
    assert stored == {first["task_id"]: "active", second["task_id"]: "active"}


@pytest.mark.parametrize("revoked", ["authority", "membership", "revision"])
def test_task_control_rechecks_current_authority_membership_and_revision(runtime_db, monkeypatch, revoked):
    from sqlalchemy import update
    from agentogami.contracts import NotFound
    from agentogami.hosts.task_schema import tasks
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            _, starter = await starter_for(rig, authority, engine, client)
            if revoked == "authority":
                authority.missing = True
            elif revoked == "membership":
                async with engine.begin() as conn:
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"])
                                       .values(owner_subject_id="new-owner", members=[]))
            revision = task["revision"] + int(revoked == "revision")
            with pytest.raises((GuardViolation, NotFound)):
                await starter.control(rig.principal(), task["task_id"], revision, "paused", "user_pause")
    runtime_db.run(scenario)
    [stored] = task_rows(rig)
    assert stored["state"] == "open" and stored["revision"] == task["revision"]


def test_task_run_limit_commits_paused_reason_before_any_next_start(runtime_db, monkeypatch):
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            await runtime.cancel(run_id, rig.principal())
            entered = []
            async def forbidden_start(claim):
                entered.append(claim)
                pytest.fail("an exhausted task reached runtime start")
            runtime._start_task = forbidden_start
            with pytest.raises(GuardViolation, match="allowance"):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "past-limit")
            await starter.scan()
            assert entered == []
    runtime_db.run(scenario)
    [stored] = task_rows(rig)
    assert (stored["state"], stored["waiting_reason"]) == ("paused", "limits"), \
        "an exhausted allowance must persist its pause, not roll it back with refusal"


def test_authenticated_task_controls_persist_state_and_cancel_current_run(runtime_db, monkeypatch):
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            assert callable(getattr(starter, "control", None)), "task controls need authenticated durable host entry"
            claim = await starter.claim(rig.principal(), task["task_id"])
            run_id = await runtime._start_task(claim)
            paused = await starter.control(rig.principal(), task["task_id"], claim.task_revision,
                                           "paused", "user_pause")
            assert (paused["state"], paused["waiting_reason"]) == ("paused", "user_pause")
            assert (await runtime.result(run_id, rig.principal())).status.value == "cancelled"
            with pytest.raises(Conflict, match="not_resumable"):
                await runtime.resume(run_id, rig.principal())
            stopped = await starter.control(rig.principal(), task["task_id"], paused["revision"],
                                            "stopped", "cancelled")
            assert (stopped["state"], stopped["waiting_reason"]) == ("stopped", "cancelled")
    runtime_db.run(scenario)


def test_tasks_boot_reserves_an_ordinary_worker_slot(pg_schema, monkeypatch):
    from dataclasses import replace
    from agentogami.testing.reference.harness import ReferenceKernel
    from agentogami.testing.tasks import fixture_client
    harness = ReferenceKernel(pg_schema, client=fixture_client())
    settings = harness._settings
    monkeypatch.setattr(harness, "_settings", lambda store: replace(settings(store), claim_limit=3))
    async def entered(kernel):
        return kernel
    with pytest.raises(ValueError, match="task.*capacity"):
        harness._drive(entered)


@pytest.mark.parametrize("ceiling", ["approval", "tool_pause"])
def test_direct_task_control_cannot_bypass_current_policy_ceiling(runtime_db, monkeypatch, ceiling):
    from agentogami.contracts import PolicyApprovalSpec, PolicyControlSpec
    from agentogami.kernel.policy.revisions import record_revision
    from agentogami.kernel.policy import scope_of
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    policy = rig.agent.policy.model_copy(update=({"approvals": {
        "set_task_state": PolicyApprovalSpec(reviewers={"role": "supervisor"})}} if ceiling == "approval" else {
        "controls": (PolicyControlSpec(mode="read_only", tool="set_task_state"),)}))
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            async with runtime._units(scope_of(rig.principal())) as uow:
                await record_revision(uow, rig.client_id, policy, author="test-operator", effective_at=rig.clock())
            with pytest.raises(GuardViolation, match="policy|approval"):
                await starter.control(rig.principal(), task["task_id"], task["revision"], "paused", "user_pause")
    runtime_db.run(scenario)
    [stored] = task_rows(rig)
    assert stored["state"] == "open" and stored["revision"] == task["revision"]


def test_task_pause_commit_survives_crash_before_cancellation(runtime_db, monkeypatch):
    from agentogami.contracts import Cancelled
    from agentogami.kernel.policy import scope_of
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            run_id = await runtime._start_task(claim)
            [lease] = await runtime.claim("pause-crash", 1)
            async def crash(_task):
                raise RuntimeError("lost process after task CAS")
            monkeypatch.setattr(starter, "_cancel_controlled", crash)
            with pytest.raises(RuntimeError, match="after task CAS"):
                await starter.control(rig.principal(), task["task_id"], claim.task_revision,
                                      "paused", "user_pause")
            # The run is still live; only the durable task barrier can refuse
            # a fresh admission in the commit-to-cancellation crash window.
            async with runtime._units(scope_of(rig.principal())) as uow:
                run = await uow.runs.get(run_id)
                assert not run.cancel_requested
                with pytest.raises(Cancelled):
                    await runtime._budget._check_admission(uow, run)
            before = len(rig.census.requests)
            await runtime.execute(lease)
            assert len(rig.census.requests) == before
            # Restarted host rediscovers the committed intent, with no in-memory flag.
            runtime, restarted = await starter_for(rig, authority, engine, client)
            await restarted.scan()
            assert (await runtime.result(run_id, rig.principal())).status.value == "cancelled"
    runtime_db.run(scenario)
    [stored] = task_rows(rig)
    assert (stored["state"], stored["waiting_reason"]) == ("paused", "user_pause")


def test_task_limits_and_stop_cancels_run(runtime_db, monkeypatch):
    from contextlib import asynccontextmanager
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.namespaces import NamespaceStore
    from agentogami.hosts.task_schema import links
    from agentogami.testing.fakes.connector import ResponseLost
    from execute_harness import Call
    from test_task_starter import approved_task
    rig, authority, task = approved_task(runtime_db, monkeypatch, spend=5_000_000)
    rig.census = StreamCensus([Turn(calls=(Call("attach_task", {
        "task": task["task_id"], "session": task["task_session_id"]}),)), Turn(text="done")])
    original = NamespaceStore.transaction
    holder, committed = {}, []
    @asynccontextmanager
    async def stop_after_effect(store):
        action = authorized_action()
        async with original(store) as tx:
            yield tx
        if action is not None and action.prepared.tool == "attach_task":
            async with holder["engine"].connect() as conn:
                committed.extend((await conn.execute(select(links).where(
                    links.c.task_id == task["task_id"], links.c.target == task["task_session_id"]))).mappings())
            assert len(committed) == 1
            paused = await holder["remote"].control(rig.principal(), task["task_id"],
                holder["claim"].task_revision, "paused", "user_pause")
            holder["paused"] = paused
            raise ResponseLost("task effect committed before stop; acknowledgement lost")
    monkeypatch.setattr(NamespaceStore, "transaction", stop_after_effect)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            _, remote = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            holder.update(remote=remote, claim=claim, engine=engine)
            run_id = await runtime._start_task(claim)
            [lease] = await runtime.claim("stop-during-effect", 1)
            await runtime.execute(lease)
            assert (await runtime.result(run_id, rig.principal())).status.value == "needs_reconciliation"
            with pytest.raises(GuardViolation, match="active|unresolved"):
                await starter.control(rig.principal(), task["task_id"], holder["paused"]["revision"], "active", "user_resume")
            with pytest.raises(GuardViolation):
                await starter.continue_task(rig.principal(), task["task_id"], "Continue", "unknown-stop")
            async with engine.connect() as conn:
                operations = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id))).mappings().all()
                occupied = (await conn.execute(select(starts.c.run_id).where(
                    starts.c.task_id == task["task_id"], starter.controls._occupied()))).scalars().all()
            assert len(committed) == 1 and len(operations) == 1 and operations[0]["status"] == "unknown"
            assert occupied == [run_id], "an uncertain stopped family must retain its capacity"
    runtime_db.run(scenario)


def test_expired_pending_task_claim_persists_limits_pause(runtime_db, monkeypatch):
    rig, authority, [task] = created_tasks(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            rig.clock.advance(86400)
            await starter.scan()
            with pytest.raises(GuardViolation):
                await runtime._start_task(claim)
    runtime_db.run(scenario)
    [stored] = task_rows(rig)
    assert (stored["state"], stored["waiting_reason"]) == ("paused", "limits")


def test_task_manual_resume_preserves_late_settlement_and_total_budget(runtime_db, monkeypatch):
    from uuid import uuid4
    from agentogami.contracts import Cost, ReservationPurpose, RunIdentity, StaleGeneration
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.budget import Admitted
    from test_task_starter import approved_task
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            first = await runtime._start_task(claim)
            [lease] = await runtime.claim("control-accounting", 1)
            attempt = uuid4().hex
            async with runtime._units(lease.scope) as uow:
                run = await uow.runs.get(first)
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                    run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=None, segment_id=lease.segment_id,
                    policy_revision=run.policy_revision, generation=lease.generation)
                assert isinstance(await runtime._budget.admit(uow, attempt, runtime._budget.scope_keys(identity),
                    Cost(amount=10, currency="USD"), ReservationPurpose.MAIN,
                    fence=lease.fence, segment_id=lease.segment_id), Admitted)
            paused = await starter.control(rig.principal(), task["task_id"], claim.task_revision,
                                           "paused", "user_pause")
            # Pausing cancelled this claimed run before any worker executed it.
            # Its identity is still current; cancellation prevents fresh context work.
            async with runtime._units(lease.scope) as uow:
                cancelled = await uow.runs.get(first)
                assert cancelled.principal == identity.principal
                assert cancelled.session_id == identity.session_id
                assert cancelled.generation == identity.generation
                assert cancelled.cancel_requested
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
            # The person's own Resume counts the model hold the cut call left at its bound, so it no longer waits for a settle
            # (tests/hosts/test_task_control_routes.py); the governed tool path keeps the strict proof and still refuses here.
            async with runtime._units(lease.scope) as uow:
                with pytest.raises(GuardViolation, match="accounting"):
                    await starter.controls.check_transition(uow, paused, "active")
            async with runtime._units(lease.scope) as uow:
                await runtime._budget.settle(uow, attempt, Cost(amount=80, currency="USD"))
            active = await starter.control(rig.principal(), task["task_id"], paused["revision"], "active", "user_resume")
            assert active["spend_limit"] == task["spend_limit"] == 100
            # The person's Resume of a paused task whose run the pause cancelled writes and starts the continuation itself.
            async with runtime._units(lease.scope) as uow:
                [_, continuation] = await starter._all_starts(uow, task["task_id"])
            assert (continuation["status"], continuation["reason"]) == ("admitted", "input")
            second = continuation["run_id"]
            with pytest.raises(Conflict, match="not_resumable"):
                await runtime.resume(first, rig.principal())
            async with runtime._units(lease.scope) as uow:
                assert (await runtime._budget.settle(uow, attempt, Cost(amount=0, currency="USD"))).actual.amount == 80
                assert (await runtime._budget.settle(uow, attempt, Cost(amount=999, currency="USD"))).actual.amount == 80
                successor = await uow.runs.get(second)
                assert successor.scope.limits.spend == 20
    runtime_db.run(scenario)


def test_task_pause_before_cancel_blocks_actual_unpriced_resend(runtime_db, monkeypatch):
    from contextlib import asynccontextmanager
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.namespaces import NamespaceStore
    from agentogami.hosts.task_schema import links
    from agentogami.testing.fakes.connector import ResponseLost
    from execute_harness import Call
    from test_task_starter import approved_task
    rig, authority, task = approved_task(runtime_db, monkeypatch, spend=5_000_000)
    rig.census = StreamCensus([Turn(calls=(Call("attach_task", {
        "task": task["task_id"], "session": task["task_session_id"]}),)), Turn(text="done")])
    original = NamespaceStore.transaction
    holder, sends = {}, []
    @asynccontextmanager
    async def lose_before_effect(store):
        action = authorized_action()
        if action is not None and action.prepared.tool == "attach_task":
            sends.append(action.prepared.op_id)
            if len(sends) == 1:
                await holder["remote"].control(rig.principal(), task["task_id"],
                    holder["claim"].task_revision, "paused", "user_pause")
                # The durable CAS committed, but the process never reaches
                # cancellation. No run flag can conceal a followup guard bypass.
                raise ResponseLost("first send has no effect; durable pause precedes retry")
        async with original(store) as tx:
            yield tx
    monkeypatch.setattr(NamespaceStore, "transaction", lose_before_effect)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            _, remote = await starter_for(rig, authority, engine, client)
            async def process_gone(_task):
                pass
            monkeypatch.setattr(remote, "_cancel_controlled", process_gone)
            claim = await starter.claim(rig.principal(), task["task_id"])
            holder.update(remote=remote, claim=claim)
            run_id = await runtime._start_task(claim)
            [lease] = await runtime.claim("pause-before-resend", 1)
            await runtime.execute(lease)
            assert len(sends) == 1, "durable task pause must block the actual unpriced F2 resend"
            async with engine.connect() as conn:
                effect = (await conn.execute(select(links).where(links.c.task_id == task["task_id"],
                    links.c.target == task["task_session_id"]))).first()
                operation = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id))).mappings().one()
                attempts = (await conn.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run_id,
                    tables.outbox_events.c.type == "operation.attempt"))).all()
            assert effect is None and operation["status"] == "unknown" and len(attempts) == 1
    runtime_db.run(scenario)


async def _child_of(engine, run_id, child_id):
    """A run under `run_id` that no worker holds, as a delegation leaves one."""
    runs = tables.runs
    async with engine.begin() as conn:
        row = dict((await conn.execute(select(runs).where(runs.c.run_id == run_id))).mappings().one())
        await conn.execute(runs.insert().values({key: value for key, value in row.items() if not runs.c[key].computed}
            | {"run_id": child_id, "parent_run_id": run_id, "session_id": child_id, "status": "admitted",
               "cancel_requested": False, "generation": 0}))


def test_a_settled_stopped_or_paused_task_costs_the_scanner_nothing(runtime_db, monkeypatch):
    """The scanner cancelled every run a stopped or paused task ever had again on every pass, each under the tree's lock and a
    locking read, so an idle host's work grew with every task it had ever stopped."""
    from sqlalchemy import event
    rig, authority, tasks = created_tasks(runtime_db, monkeypatch, 4, max_active_tasks_per_principal=4)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            for number, task in enumerate(tasks):
                claim = await starter.claim(rig.principal(), task["task_id"])
                run_id = await runtime._start_task(claim)
                state = ("paused", "user_pause") if number % 2 else ("stopped", "cancelled")
                await starter.control(rig.principal(), task["task_id"], claim.task_revision, *state)
                assert (await runtime.result(run_id, rig.principal())).status.value == "cancelled"
            cancelled, real = [], runtime.cancel
            async def cancel(run_id, actor):
                cancelled.append(run_id)
                await real(run_id, actor)
            monkeypatch.setattr(runtime, "cancel", cancel)
            seen = []
            def before(conn, cursor, statement, parameters, context, many):
                seen.append(statement)
            event.listen(engine.sync_engine, "before_cursor_execute", before)
            try:
                await starter.scan()
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", before)
            assert cancelled == [], "a run that has ended is not cancelled again"
            assert not [text for text in seen if "FOR UPDATE" in text or "advisory" in text], "and nothing is locked for it"
            # The one read that finds the tasks with something to do: it does not grow with the settled ones.
            assert len(seen) <= 2, f"{len(seen)} statements for {len(tasks)} settled tasks"
    runtime_db.run(scenario)


@pytest.mark.parametrize("state, reason", [("paused", "user_pause"), ("stopped", "cancelled")])
@pytest.mark.parametrize("open_run", ["the run", "a run under it"])
def test_the_scanner_still_cancels_what_is_open_in_a_paused_or_stopped_task(runtime_db, monkeypatch, state, reason, open_run):
    """The attack on the shorter pass: a run that is open when its task was paused or stopped must not slip through, nor one below a
    run that has ended. The next pass cancels it, and nothing else."""
    rig, authority, tasks = created_tasks(runtime_db, monkeypatch, 2, max_active_tasks_per_principal=2)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            ran = []
            for task in tasks:
                claim = await starter.claim(rig.principal(), task["task_id"])
                ran.append((task, claim, await runtime._start_task(claim)))
            (settled, settled_claim, ended), (task, claim, run_id) = ran
            await starter.control(rig.principal(), settled["task_id"], settled_claim.task_revision, state, reason)
            wanted = run_id
            if open_run != "the run":
                await runtime.cancel(run_id, rig.principal())
                wanted = f"run_{uuid4().hex}"
                await _child_of(engine, run_id, wanted)
            async def lost(_task):
                raise RuntimeError("the process was lost after the task's state was saved")
            with monkeypatch.context() as crash:
                crash.setattr(starter, "_cancel_controlled", lost)
                with pytest.raises(RuntimeError, match="process was lost"):
                    await starter.control(rig.principal(), task["task_id"], claim.task_revision, state, reason)
            status = select(tables.runs.c.status).where(tables.runs.c.run_id == wanted)
            async with engine.connect() as conn:
                assert (await conn.execute(status)).scalar_one() == "admitted"
            cancelled, real = [], runtime.cancel
            async def cancel(run_id, actor):
                cancelled.append(run_id)
                await real(run_id, actor)
            monkeypatch.setattr(runtime, "cancel", cancel)
            await starter.scan()
            assert cancelled == [run_id], "the task with an open run, never the settled one"
            async with engine.connect() as conn:
                assert (await conn.execute(status)).scalar_one() == "cancelled"
            await starter.scan()
            assert cancelled == [run_id], "once it has ended, the task is settled too"
    runtime_db.run(scenario)
