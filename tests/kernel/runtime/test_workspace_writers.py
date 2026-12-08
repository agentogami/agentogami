"""D272 actual writer fences on isolated supplemented schema; no migration claim."""
import asyncio
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text, update

from agentogami.contracts import GuardViolation, ToolOutcome
from agentogami.kernel.dispatch.receipt import bounded_receipt
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_lifecycle import register_workspace
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from runtime_harness import Clock, Ports, make_runtime, principal
from test_workspace_origin import origin_db, register, workspace


@pytest.mark.postgres
def test_d272_eventless_fenced_write_defers_origin_check_and_rolls_back(origin_db):
    binding = workspace()
    async def scenario(engine):
        await register(engine, binding)
        runtime = make_runtime(engine, Ports())
        run_id = await runtime._start_authenticated(principal(), 'brain:' + binding.workspace_id,
            'original input', uuid4().hex, _workspace=binding)
        [lease] = await runtime.claim('d272-writer', 1)
        assert lease.run_id == run_id
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"), {'w': binding.workspace_id})
        with pytest.raises(GuardViolation, match='retiring'):
            async with runtime._units(lease.scope) as uow:
                await runtime.fence(uow, lease.fence)
                assert getattr(uow, '_workspace_publication_keys', None) is None
                await uow.session.execute(text('UPDATE runs SET input=:value WHERE run_id=:r'),
                    {'value': 'late private payload', 'r': run_id})
                async def ordinary():
                    assert getattr(uow, '_workspace_publication_keys', None) is None
                uow.before_commit(ordinary)
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT input FROM runs WHERE run_id=:r'), {'r': run_id}) == 'original input'
    origin_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('action', ['claim', 'renew', 'release', 'recover', 'cancel', 'resume',
                                  'prepare_reconciliation', 'finish_reconciliation', 'deadline'])
def test_d272_worker_and_control_transactions_refuse_retired_origin_atomically(origin_db, action):
    from agentogami.contracts import RunFence
    async def scenario(engine):
        actor = principal(client_id='d272-' + uuid4().hex)
        binding = workspace().model_copy(update={'client_id': actor.client_id})
        async with SqlUnitOfWorkFactory(engine)(scope_of(actor)) as uow:
            await register_workspace(uow, binding)
        clock = Clock()
        runtime = make_runtime(engine, Ports(), client_id=actor.client_id, clock=clock)
        run_id = await runtime._start_authenticated(actor, 'brain:' + binding.workspace_id,
            'synthetic control payload', uuid4().hex, _workspace=binding)
        lease = None
        if action not in ('claim', 'cancel'):
            [lease] = await runtime.claim('d272-worker', 1)
            assert lease.run_id == run_id
        if action in ('resume', 'prepare_reconciliation', 'finish_reconciliation', 'deadline'):
            clock.advance(31)
            await runtime.recover(run_id)
        if action == 'deadline':
            clock.advance(10000)
        if action == 'recover':
            clock.advance(31)
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                {'w': binding.workspace_id})
            before = dict((await conn.execute(text('SELECT * FROM runs WHERE run_id=:r'), {'r': run_id})).mappings().one())
        with pytest.raises(GuardViolation, match='retiring'):
            if action == 'claim':
                await runtime.claim('late-worker-payload', 1)
            elif action in ('renew', 'release'):
                await getattr(runtime, action)(lease)
            elif action in ('recover', 'prepare_reconciliation'):
                await getattr(runtime, action)(run_id)
            elif action in ('cancel', 'resume'):
                await getattr(runtime, action)(run_id, actor)
            elif action == 'deadline':
                await runtime._end_overdue(run_id, clock())
            else:
                await runtime.finish_reconciliation(RunFence(run_id=run_id, generation=before['generation']))
        async with engine.connect() as conn:
            assert dict((await conn.execute(text('SELECT * FROM runs WHERE run_id=:r'), {'r': run_id})).mappings().one()) == before
    origin_db.run(scenario)


@pytest.mark.postgres
def test_d272_legacy_null_writer_retains_run_lock_until_verified_adoption_can_publish(origin_db):
    from agentogami.kernel.runtime.workspace_lifecycle import adopt_verified_origins
    async def scenario(engine):
        actor = principal(client_id='d272-null-' + uuid4().hex)
        binding = workspace().model_copy(update={'client_id': actor.client_id})
        units = SqlUnitOfWorkFactory(engine)
        async with units(scope_of(actor)) as uow:
            await register_workspace(uow, binding)
        runtime = make_runtime(engine, Ports(), client_id=actor.client_id)
        run_id = await runtime._start_authenticated(actor, 'brain:' + binding.workspace_id,
            'immutable admission', uuid4().hex, _workspace=binding)
        [lease] = await runtime.claim('legacy-worker', 1)
        async with engine.begin() as conn:
            await conn.execute(text('UPDATE runs SET workspace_id=NULL,workspace_owner_subject_id=NULL WHERE run_id=:r'),
                {'r': run_id})
        pending = None
        try:
            async with units(scope_of(actor)) as writer:
                await runtime.fence(writer, lease.fence)
                assert getattr(writer, '_workspace_pending_publication', None) is None
                pid = await writer.session.scalar(text('SELECT pg_backend_pid()'))
                pending = asyncio.create_task(adopt_verified_origins(units, actor, run_id))
                async def blocked():
                    async with engine.connect() as observer:
                        while not pending.done():
                            if await observer.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_stat_activity '
                                    'WHERE :pid = ANY(pg_blocking_pids(pid)))'), {'pid': pid}):
                                return
                            await asyncio.sleep(0)
                    raise AssertionError('verified adoption did not wait for the retained legacy run lock')
                await asyncio.wait_for(blocked(), 5)
                await writer.session.execute(update(tables.runs).where(tables.runs.c.run_id == run_id)
                    .values(result='last legacy result'))
            assert await asyncio.wait_for(pending, 5) == (run_id,)
            async with engine.begin() as conn:
                assert await conn.scalar(text('SELECT result FROM runs WHERE run_id=:r'), {'r': run_id}) == 'last legacy result'
                await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                    {'w': binding.workspace_id})
            with pytest.raises(GuardViolation, match='retiring'):
                async with units(scope_of(actor)) as writer:
                    await runtime.fence(writer, lease.fence)
                    await writer.session.execute(update(tables.runs).where(tables.runs.c.run_id == run_id)
                        .values(result='late result'))
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    origin_db.run(scenario)


async def fixture_origin(engine, actor, run_id):
    """Synthetic trusted stored origin; this helper claims no host adoption proof."""
    binding = WorkspaceAttribution(workspace_id='ws_' + uuid4().hex[:12], client_id=actor.client_id,
        tenant_id=actor.tenant_id, subject_id=actor.subject_id, kind='user')
    async with SqlUnitOfWorkFactory(engine)(scope_of(actor)) as uow:
        await register_workspace(uow, binding)
    async with engine.begin() as conn:
        await conn.execute(text('UPDATE runs SET workspace_id=:w, workspace_owner_subject_id=:owner WHERE run_id=:r'),
            {'w': binding.workspace_id, 'owner': actor.subject_id, 'r': run_id})
    return binding


@pytest.mark.postgres
@pytest.mark.parametrize('publisher', ['reviewer', 'version_sweep'])
def test_d272_approval_publishers_rollback_notes_and_events_after_retirement(origin_db, publisher):
    from test_runtime_ask import asking_rig
    from test_approval_decisions import auth_for, kernel_for
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    rig = asking_rig(origin_db)
    outcome = rig.execute()
    assert outcome.error is None
    run_id = outcome.lease.run_id
    [approval] = origin_db.rows('approvals', 'run_id=:r', {'r': run_id})
    async def scenario(engine):
        binding = await fixture_origin(engine, rig.principal(), run_id)
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                {'w': binding.workspace_id})
            before = await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE run_id=:r'), {'r': run_id})
        callbacks = []
        async def callback(*args):
            callbacks.append(args)
        with pytest.raises(GuardViolation, match='retiring'):
            if publisher == 'reviewer':
                authority = await auth_for(rig)
                service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority,
                    tools=kernel_for(rig, engine).root_scope.tools, clock=rig.clock, approvals_decided=callback)
                actor = (await authority.current(rig.client_id, 't1', 'reviewer')).principal
                await service.decide(approval['approval_id'], actor, 'approve', 0, 'late private reviewer note')
            else:
                async with httpx.AsyncClient(transport=rig.census) as client:
                    runtime = await rig.wired(engine, client)
                    await runtime.sweep_approvals(tool_version=lambda _: 'changed')
        assert callbacks == []
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE run_id=:r'), {'r': run_id}) == before
    origin_db.run(scenario)
    assert origin_db.rows('approvals', 'run_id=:r', {'r': run_id}) == [approval]


@pytest.mark.postgres
def test_d272_terminal_operation_late_receipt_cannot_republish_retired_payload(origin_db, monkeypatch):
    from test_operation_reconciliation import admitted_write
    rig, run_id, held = admitted_write(origin_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            binding = await fixture_origin(engine, rig.principal(), run_id)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            service = held['service']
            service.units, service.budget = runtime._units, rig.budget
            first = ToolOutcome.success(receipt={'result': 'first synthetic receipt'}, model_result='done')
            await service.outcome(held['deps'], held['admitted'], first, bounded_receipt(first))
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE runs SET status='failed' WHERE run_id=:r"), {'r': run_id})
                await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"), {'w': binding.workspace_id})
            async with engine.connect() as conn:
                before = await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE run_id=:r'), {'r': run_id})
            late = ToolOutcome.success(receipt={'result': 'must never republish'}, model_result='late')
            with pytest.raises(GuardViolation, match='retiring'):
                await service.outcome(held['deps'], held['admitted'], late, bounded_receipt(late))
            async with engine.connect() as conn:
                assert await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE run_id=:r'), {'r': run_id}) == before
                assert await conn.scalar(text("SELECT status FROM operations WHERE op_id=:op"), {'op': held['admitted'].operation.op_id}) == 'succeeded'
    origin_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('attack', [False, True])
def test_d272_child_insert_and_replay_keep_exact_parent_origin(origin_db, attack):
    from test_child_admission import CHILD
    from test_child_limits import limited_parent
    async def scenario(engine):
        runtime, _, deps, action, scope = await limited_parent(engine)
        binding = await fixture_origin(engine, deps.identity.principal, deps.identity.run_id)
        child = await runtime.start_child(deps, action, CHILD, 'public child task', scope)
        if attack:
            async with engine.begin() as conn:
                await conn.execute(text('UPDATE runs SET workspace_id=:w WHERE run_id=:r'),
                    {'w': workspace().workspace_id, 'r': child})
            with pytest.raises(GuardViolation, match='origin'):
                await runtime.start_child(deps, action, CHILD, 'public child task', scope)
        else:
            async with engine.connect() as conn:
                actual = tuple((await conn.execute(text('SELECT workspace_id, workspace_owner_subject_id FROM runs WHERE run_id=:r'), {'r': child})).one())
            assert actual == (binding.workspace_id, binding.subject_id), 'child INSERT lost immutable parent origin'
            assert await runtime.start_child(deps, action, CHILD, 'public child task', scope) == child
    origin_db.run(scenario)
