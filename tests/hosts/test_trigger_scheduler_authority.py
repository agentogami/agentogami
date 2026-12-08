"""04.81: current creator caps, final-clock barriers and actual task controls."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from agentogami.contracts import GuardViolation, PrincipalKind
from agentogami.kernel.policy.authority import CurrentIdentity, narrow_requester
from agentogami.kernel.state import tables
from agentogami.testing import schedules, tasks
from tests.hosts.test_trigger_scheduler import _client_requests, _harness, _scheduler, _create, _task_harness, _task_schedule


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['revoked', 'tenant', 'client', 'subject', 'kind', 'scopes', 'widen'])
@pytest.mark.parametrize('phase', ['claim', 'admission'])
def test_scheduler_current_identity_never_crosses_or_widens_creator_cap(pg_schema, monkeypatch, change, phase):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel, scope=['list_schedules', 'pause_schedule'])
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule) if phase == 'admission' else None
        prior = await _client_requests(kernel, harness)  # 0030 digests carry no 'trg:' prefix
        authority = kernel.composer._authority
        original = authority.current

        async def current(*args):
            identity = await original(*args)
            if args[-1] != harness.principal.subject_id:
                return identity
            if change == 'revoked':
                return None
            changed = {'tenant': {'tenant_id': 'other'}, 'client': {'client_id': 'other'},
                'subject': {'subject_id': 'other'}, 'kind': {'kind': PrincipalKind.TRIGGER},
                'scopes': {'scopes': frozenset({'schedules.read'})},
                'widen': {'scopes': identity.principal.scopes | {'tasks.write'}}}[change]
            return CurrentIdentity(identity.principal.model_copy(update=changed), frozenset({'supervisor'}))

        monkeypatch.setattr(authority, 'current', current)
        if change in {'revoked', 'tenant', 'client', 'subject', 'kind'}:
            with pytest.raises(GuardViolation):
                if phase == 'claim':
                    await scheduler.claim(schedule)
                else:
                    await kernel.runtime._start_trigger(claim)
            escaped = await _client_requests(kernel, harness) - prior
            assert escaped == set()
            occurrences = (await schedules.rows(kernel, harness))['occurrences']
            assert occurrences == [] if phase == 'claim' else occurrences[0]['status'] == 'pending'
        else:
            claim = claim or await scheduler.claim(schedule)
            run_id = await kernel.runtime._start_trigger(claim)
            async with kernel.host.engine.connect() as conn:
                run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
            assert run['principal']['kind'] == 'trigger'
            assert set(run['principal']['scopes']) == ({'schedules.read'} if change == 'scopes' else set(harness.principal.scopes))
            assert set(run['scope']['allowed_tools']) == ({'list_schedules'} if change == 'scopes' else {'list_schedules', 'pause_schedule'})
            narrowed = narrow_requester(claim.principal, await current(harness.client_id, 't1', harness.principal.subject_id))
            assert narrowed.roles == frozenset() and narrowed.principal.kind is PrincipalKind.TRIGGER
            assert narrowed.principal.scopes == frozenset(run['principal']['scopes'])

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_deadline_checked_after_final_freshness_query(pg_schema, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        execute = AsyncSession.execute
        checked = []

        async def delayed(session, statement, *args, **kwargs):
            result = await execute(session, statement, *args, **kwargs)
            if 'runs.run_id !=' in str(statement) and 'LIMIT' in str(statement):
                checked.append(True)
                harness.clock.advance(1_000_000)
            return result

        monkeypatch.setattr(AsyncSession, 'execute', delayed)
        with pytest.raises(GuardViolation, match='deadline'):
            await kernel.runtime._start_trigger(claim)
        assert checked == [True]
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['status'] == 'pending' and occurrence['run_id'] is None
        async with kernel.host.engine.connect() as conn:
            escaped = (await conn.execute(select(tables.runs).where(
                tables.runs.c.session_id == claim.session_id))).all()
        assert escaped == []

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['revoked', 'tenant', 'scopes', 'trigger_reviewer'])
def test_scheduler_exact_approval_rejects_revoked_requester_and_trigger_reviewer(pg_schema, monkeypatch, change):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec, NotFound
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.testing.reference.harness import ReferenceKernel
    client = schedules.fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw['policy']['approvals']['pause_schedule'] = {'reviewers': {'role': 'supervisor'}}
    harness = ReferenceKernel(pg_schema, client=replace(client, spec=AgentSpec.model_validate(raw)))
    harness.principal = harness.principal.model_copy(update={
        'scopes': frozenset({'schedules.read', 'schedules.write'})})

    async def scenario(kernel):
        schedule = await _create(harness, kernel, scope=['pause_schedule'])
        scheduler = await _scheduler(kernel)
        [run_id] = await scheduler.tick()
        harness._scripts[run_id] = (('pause_schedule', {'schedule_id': schedule['schedule_id'], 'expected_revision': 0}),)
        [lease] = await kernel.runtime.claim('trigger-approval-negative', 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as conn:
            [approval] = (await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id == run_id))).mappings().all()
        authority = kernel.composer._authority
        original = authority.current
        reviewer = (await original(harness.client_id, 't1', 'reviewer-1')).principal

        async def current(*args):
            identity = await original(*args)
            if args[-1] != harness.principal.subject_id or change == 'trigger_reviewer':
                return identity
            if change == 'revoked':
                return None
            patch = {'tenant_id': 'other'} if change == 'tenant' else {'scopes': frozenset({'schedules.read'})}
            return replace(identity, principal=identity.principal.model_copy(update=patch))

        monkeypatch.setattr(authority, 'current', current)
        if change == 'trigger_reviewer':
            reviewer = reviewer.model_copy(update={'kind': PrincipalKind.TRIGGER})
        declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        service = ApprovalDecisions(kernel.host.units, authority, tools=declarations,
            clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
        assert (await service.list_pending(reviewer))[0] == []
        with pytest.raises(NotFound):
            await service.decide(approval['approval_id'], reviewer, 'approve', approval['revision'])
        async with kernel.host.engine.connect() as conn:
            unchanged = (await conn.execute(select(tables.approvals).where(
                tables.approvals.c.approval_id == approval['approval_id']))).mappings().one()
        assert unchanged == approval
        assert (await schedules.rows(kernel, harness))['schedules'][0]['state'] == 'active'

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('phase', ['claim', 'admission'])
def test_scheduler_expiry_after_final_await_rolls_back_atomic_start(pg_schema, monkeypatch, phase):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel, expires_at=(harness.clock() + timedelta(seconds=60)).isoformat())
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule) if phase == 'admission' else None
        before = await schedules.rows(kernel, harness)
        creator = scheduler.preflight._creator
        reads = []

        async def delayed_creator(original):
            result = await creator(original)
            reads.append(result)
            if len(reads) == 2:  # authority read in the final before-COMMIT hook
                harness.clock.advance(60)
            return result

        monkeypatch.setattr(scheduler.preflight, '_creator', delayed_creator)
        with pytest.raises(GuardViolation, match='expired|authority'):
            if phase == 'claim':
                await scheduler.claim(schedule)
            else:
                await kernel.runtime._start_trigger(claim)
        assert len(reads) == 2
        assert await schedules.rows(kernel, harness) == before
        async with kernel.host.engine.connect() as conn:
            escaped = (await conn.execute(select(tables.runs).where(
                tables.runs.c.client_id == harness.client_id,
                tables.runs.c.principal['kind'].astext == 'trigger'))).all()
        assert escaped == []

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('action', ['pause_schedule', 'cancel_schedule'])
def test_scheduler_stored_pending_occurrence_cannot_ignore_native_schedule_control(pg_schema, action):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        run = await schedules.admit(harness, kernel, ((action, {'schedule_id': schedule['schedule_id'],
            'expected_revision': 0}),), session='schedule-control', key='schedule-control')
        await tasks.execute(harness, kernel, run)
        with pytest.raises(GuardViolation):
            await kernel.runtime._start_trigger(claim)
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['status'] == 'pending' and occurrence['run_id'] is None

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('state,reason', [('paused', 'manual'), ('stopped', 'cancelled')])
@pytest.mark.parametrize('phase', ['claim', 'admission'])
def test_scheduler_task_control_blocks_claim_and_atomic_admission(pg_schema, state, reason, phase):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, schedule = await _task_schedule(harness, kernel)
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule) if phase == 'admission' else None
        [current] = (await tasks.rows(kernel, harness))['tasks']
        await kernel.runtime._task_starts.control(harness.principal, task['task_id'], current['revision'], state, reason)
        before = await schedules.rows(kernel, harness)
        with pytest.raises(GuardViolation):
            if claim is None:
                await scheduler.claim(schedule)
            else:
                await kernel.runtime._start_trigger(claim)
        assert await schedules.rows(kernel, harness) == before
        async with kernel.host.engine.connect() as conn:
            escaped = (await conn.execute(select(tables.runs).where(
                tables.runs.c.client_id == harness.client_id,
                tables.runs.c.principal['kind'].astext == 'trigger'))).all()
        assert escaped == []

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_revocation_after_admission_prevents_native_write(pg_schema, monkeypatch):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel, scope=['pause_schedule'])
        scheduler = await _scheduler(kernel)
        [run_id] = await scheduler.tick()
        authority = kernel.composer._authority
        original = authority.current

        async def current(*args):
            return None if args[-1] == harness.principal.subject_id else await original(*args)

        monkeypatch.setattr(authority, 'current', current)
        harness._scripts[run_id] = (('pause_schedule', {'schedule_id': schedule['schedule_id'], 'expected_revision': 0}),)
        await tasks.execute(harness, kernel, run_id)
        assert (await schedules.rows(kernel, harness))['schedules'][0]['state'] == 'active'
        async with kernel.host.engine.connect() as conn:
            escaped = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id,
                tables.operations.c.status.in_(['admitted', 'succeeded'])))).all()
        assert escaped == []

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_task_deadline_is_final_after_schedule_authority_await(pg_schema, monkeypatch):
    from agentogami.contracts import RunScope
    from agentogami.hosts.task_start_schema import starts
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, schedule = await _task_schedule(harness, kernel)
        scheduler = await _scheduler(kernel)
        deadline = RunScope.model_validate(task['scope_snapshot']).deadline
        assert deadline < datetime.fromisoformat(schedule['expires_at'])
        creator = scheduler.preflight._creator
        reads = []

        async def delayed_creator(original):
            result = await creator(original)
            reads.append(result)
            if len(reads) == 2:
                harness.clock.advance((deadline - harness.clock()).total_seconds())
            return result

        monkeypatch.setattr(scheduler.preflight, '_creator', delayed_creator)
        with pytest.raises(GuardViolation, match='deadline'):
            await scheduler.claim(schedule)
        assert len(reads) == 2
        assert (await schedules.rows(kernel, harness))['occurrences'] == []
        async with kernel.host.engine.connect() as conn:
            claimed = (await conn.execute(select(starts).where(starts.c.task_id == task['task_id']))).all()
        assert claimed == []
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'open'

    harness._drive(scenario)
