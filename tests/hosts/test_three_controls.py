"""T04.82: current policy fences starts; task and schedule controls stay separate."""
import asyncio
import hashlib
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, text

from agentogami.contracts import GuardViolation, PolicyApprovalSpec, PolicyControlSpec
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator
from agentogami.kernel.policy import revisions
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import advisory_key
from agentogami.testing import schedules, tasks
from tests.hosts.test_trigger_scheduler import _harness, _scheduler, _create, _task_harness

pytestmark = pytest.mark.postgres


def _operator(harness, kernel):
    actor = harness.principal.model_copy(update={'subject_id': 'operator', 'scopes': frozenset({'operator'})})
    authority = Authenticator((), identities=[CurrentIdentity(actor, frozenset())])
    return revisions.PolicyPublication(kernel.host.units, authority, client_id=harness.client_id,
        clock=harness.clock), actor


async def _snapshot(kernel, harness):
    async with kernel.host.engine.connect() as conn:
        return {name: [dict(row) for row in (await conn.execute(select(getattr(tables, name)).where(
            getattr(tables, name).c.client_id == harness.client_id))).mappings()]
            for name in ('runs', 'run_requests', 'operations', 'approvals', 'reservations', 'budget_scopes')}


@pytest.mark.parametrize('mode', ['emergency_stop', 'read_only'])
@pytest.mark.parametrize('target', ['deployment', 'tenant', 'other_tenant', 'tool'])
def test_0482_api_start_uses_current_scoped_pause_and_preserves_replay(pg_schema, mode, target):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        token = 'three-controls-offline-token'
        auth = Authenticator([(hashlib.sha256(token.encode()).digest(), harness.principal)])
        app = create_app(kernel, auth)
        headers = {'Authorization': 'Bearer ' + token}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            body = {'input': 'Read the report', 'request_key': 'before-pause'}
            first = await client.post('/api/sessions/control-original/runs', headers=headers, json=body)
            assert first.status_code == 202, first.text
            before = await _snapshot(kernel, harness)
            publication, actor = _operator(harness, kernel)
            control = {'mode': mode}
            if target in {'tenant', 'other_tenant'}:
                control['tenant_id'] = harness.principal.tenant_id if target == 'tenant' else 'other-tenant'
            if target == 'tool':
                control['tool'] = 'cancel_schedule'
            await publication.publish_revision((PolicyControlSpec(**control),), actor)
            replay = await client.post('/api/sessions/control-original/runs', headers=headers, json=body)
            assert replay.status_code == 202 and replay.json() == first.json()
            second = await client.post('/api/sessions/control-next/runs', headers=headers,
                json={'input': 'Read another report', 'request_key': 'after-pause'})
            if target in {'deployment', 'tenant'}:
                assert second.status_code == 403, 'a current assistant pause must refuse an ordinary API start'
                assert await _snapshot(kernel, harness) == before, 'refusal and replay must leave no new admission/effect rows'
            else:
                assert second.status_code == 202, second.text
                run = next(row for row in (await _snapshot(kernel, harness))['runs']
                    if row['run_id'] == second.json()['run_id'])
                assert run['policy_revision'] == 2, 'new starts bind current revision without broadening scoped controls'

    harness._drive(scenario)


def test_0482_pause_during_occurrence_denies_new_write_and_retains_observation(pg_schema):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel, scope=['cancel_schedule', 'list_schedules'])
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        run_id = await kernel.runtime._start_trigger(claim)
        [lease] = await kernel.runtime.claim('pause-occurrence', 1)
        before = await schedules.rows(kernel, harness)
        publication, actor = _operator(harness, kernel)
        await publication.publish_revision((PolicyControlSpec(mode='emergency_stop'),), actor)
        harness._scripts[run_id] = (('cancel_schedule', {'schedule_id': schedule['schedule_id'],
            'expected_revision': schedule['revision']}), ('list_schedules', {}))
        await kernel.runtime.execute(lease)
        assert (await kernel.runtime.result(run_id, harness.principal)).status.value == 'completed'
        assert await schedules.rows(kernel, harness) == before, 'paused write must not cancel the schedule or occurrence'
        async with kernel.host.engine.connect() as conn:
            operations = (await conn.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().all()
            attempts = (await conn.execute(select(tables.outbox_events).where(
                tables.outbox_events.c.run_id == run_id,
                tables.outbox_events.c.type == 'operation.attempt'))).all()
            denials = (await conn.execute(select(tables.outbox_events.c.payload).where(
                tables.outbox_events.c.run_id == run_id,
                tables.outbox_events.c.type == 'tool.denied'))).scalars().all()
        assert operations == [], 'policy refuses this fresh write before an operation is admitted'
        assert len(denials) == 1 and denials[0]['tool'] == 'cancel_schedule'
        assert attempts == [], 'a new non-READ call has zero effect admissions after pause'
        assert await kernel.runtime._start_trigger(claim) == run_id
        await scheduler.record_delivery(claim, 'delivered')
        assert (await schedules.rows(kernel, harness))['occurrences'][0]['delivery_status'] == 'delivered'

    harness._drive(scenario)


@pytest.mark.parametrize('field', ['principal', 'session_id', 'generation'])
def test_0482_cancelled_task_context_still_rejects_mismatched_identity(field):
    from agentogami.hosts.task_context import _same_run
    identity = SimpleNamespace(principal='owner', session_id='session', generation=1)
    run = SimpleNamespace(**{**vars(identity), field: 'mismatch'}, cancel_requested=True)
    with pytest.raises(GuardViolation, match='identity changed'):
        _same_run(run, identity)


async def _policy_waiter(kernel, harness, contender):
    # Ported from test_policy_publication_ordering.py:policy_waiter: observe the
    # native PG wait, never infer serialization from timing or an asyncio sleep.
    key = advisory_key(revisions.lock_name(harness.client_id)) & ((1 << 64) - 1)
    async def observe():
        async with kernel.host.engine.connect() as conn:
            while not contender.done():
                waiting = (await conn.execute(text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                    "AND classid::bigint=:hi AND objid::bigint=:lo AND NOT granted)"
                ), {'hi': key >> 32, 'lo': key & 0xffffffff})).scalar_one()
                if waiting:
                    return
        await contender
        pytest.fail('pause/start contender escaped the native admission transaction')
    await asyncio.wait_for(observe(), 5)


@pytest.mark.parametrize('winner', ['start', 'pause'])
@pytest.mark.parametrize('origin', ['ordinary', 'schedule'])
def test_0482_pause_and_start_share_native_commit_boundary(pg_schema, monkeypatch, winner, origin):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        claim = None
        if origin == 'schedule':
            schedule = await _create(harness, kernel)
            claim = await (await _scheduler(kernel)).claim(schedule)
        before = await _snapshot(kernel, harness)
        schedule_before = await schedules.rows(kernel, harness)
        holding, release = asyncio.Event(), asyncio.Event()
        publication, actor = _operator(harness, kernel)
        runtime = kernel.runtime.default
        assert await kernel.runtime.runtime_for(kernel.spec_ref) is runtime
        original_admit, original_append = runtime._admit, revisions._append_revision

        async def held_admit(*args, **kwargs):
            result = await original_admit(*args, **kwargs)
            holding.set()
            await asyncio.wait_for(release.wait(), 5)
            return result

        async def held_append(*args, **kwargs):
            holding.set()
            await asyncio.wait_for(release.wait(), 5)
            return await original_append(*args, **kwargs)

        if winner == 'start':
            monkeypatch.setattr(runtime, '_admit', held_admit)
        else:
            monkeypatch.setattr(revisions, '_append_revision', held_append)

        async def start():
            if claim is not None:
                return await kernel.runtime._start_trigger(claim)
            return await kernel.runtime._start_authenticated(harness.principal, 'race-start', 'Read', 'race-start')

        async def pause():
            return await publication.publish_revision((PolicyControlSpec(mode='emergency_stop'),), actor)

        owner = asyncio.create_task(start() if winner == 'start' else pause())
        contender = None
        try:
            await asyncio.wait_for(holding.wait(), 5)
            contender = asyncio.create_task(pause() if winner == 'start' else start())
            await _policy_waiter(kernel, harness, contender)
            assert await _snapshot(kernel, harness) == before, 'uncommitted start has no visible effect'
            release.set()
            result = await asyncio.wait_for(asyncio.gather(owner, contender, return_exceptions=True), 5)
        finally:
            release.set()
            jobs = [job for job in (owner, contender) if job is not None]
            for job in jobs:
                if not job.done():
                    job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            monkeypatch.setattr(runtime, '_admit', original_admit)
            monkeypatch.setattr(revisions, '_append_revision', original_append)
        if winner == 'pause':
            assert isinstance(result[1], GuardViolation), result
            assert await _snapshot(kernel, harness) == before
            assert await schedules.rows(kernel, harness) == schedule_before
        else:
            assert isinstance(result[0], str) and result[1].revision == 2, result
            assert await kernel.runtime._for_run(result[0], harness._scope) is runtime
            committed = await _snapshot(kernel, harness)
            assert len(committed['runs']) == len(before['runs']) + 1
            assert committed['operations'] == before['operations']
            assert await start() == result[0], 'lost admission acknowledgement replays through a later pause'
            assert await _snapshot(kernel, harness) == committed

    harness._drive(scenario)


@pytest.mark.parametrize('control', ['pause_assistant', 'stop_task', 'cancel_schedule'])
def test_three_controls_independent(pg_schema, control):
    harness = _task_harness(pg_schema)
    client = harness._client
    harness._client = replace(client, spec=client.spec.model_copy(update={
        'policy': client.spec.policy.model_copy(update={'approvals': {
            **client.spec.policy.approvals,
            'create_task': PolicyApprovalSpec(reviewers={'role': 'supervisor'}),
        }})}))

    async def scenario(kernel):
        # This occurrence must reach a real model/tool turn. The helper's one
        # micro-dollar task deliberately exhausts before provider admission.
        args = {**tasks.CREATE, 'limits': {'spend': 1_000_000, 'max_runs': 2}}
        created = await tasks.admit(harness, kernel, (('create_task', args),),
            session='control-task-creation', key='control-task-creation')
        await tasks.execute(harness, kernel, created)
        [task] = (await tasks.rows(kernel, harness))['tasks']
        schedule = await _create(harness, kernel, task=task['task_id'], prompt=None, scope=['read_task'])
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        run_id = await kernel.runtime._start_trigger(claim)
        [lease] = await kernel.runtime.claim('occurrence-in-flight', 1)
        assert lease.run_id == run_id
        task_before = await tasks.rows(kernel, harness)
        schedule_before = await schedules.rows(kernel, harness)
        before = await _snapshot(kernel, harness)
        occurrence_run = next(row for row in before['runs'] if row['run_id'] == run_id)
        assert occurrence_run['status'] == 'running'
        publication, actor = _operator(harness, kernel)
        if control == 'pause_assistant':
            await publication.publish_revision((PolicyControlSpec(mode='emergency_stop'),), actor)
            assert await tasks.rows(kernel, harness) == task_before
            assert await schedules.rows(kernel, harness) == schedule_before
            assert await _snapshot(kernel, harness) == before, 'pause must not cancel or rewrite admitted work'
            assert await kernel.runtime._start_trigger(claim) == run_id
            with pytest.raises(GuardViolation):
                await kernel.runtime._start_authenticated(harness.principal, 'paused-new', 'New work', 'paused-new')
        elif control == 'stop_task':
            current = task_before['tasks'][0]
            await kernel.runtime._task_starts.control(harness.principal, task['task_id'],
                current['revision'], 'stopped', 'cancelled')
            assert await schedules.rows(kernel, harness) == schedule_before
            stopped = await tasks.rows(kernel, harness)
            assert stopped['tasks'][0]['state'] == 'stopped'
            assert {key: value for key, value in stopped.items() if key != 'tasks'} == {
                key: value for key, value in task_before.items() if key != 'tasks'}
            harness._scripts[run_id] = (('read_task', {'task': task['task_id']}),)
            await kernel.runtime.execute(lease)
            assert (await kernel.runtime.result(run_id, harness.principal)).status.value == 'cancelled'
            after = await _snapshot(kernel, harness)
            assert after['operations'] == before['operations'], 'stopped task admits no effect'
            assert after['run_requests'] == before['run_requests']
        else:
            cancel = await schedules.admit(harness, kernel, (('cancel_schedule', {
                'schedule_id': schedule['schedule_id'], 'expected_revision': schedule['revision']}),),
                session='cancel-only', key='cancel-only')
            await tasks.execute(harness, kernel, cancel)
            assert await tasks.rows(kernel, harness) == task_before
            after_schedules = await schedules.rows(kernel, harness)
            assert after_schedules['schedules'][0]['state'] == 'cancelled'
            assert after_schedules['occurrences'] == schedule_before['occurrences']
            after = await _snapshot(kernel, harness)
            assert next(row for row in after['runs'] if row['run_id'] == run_id) == occurrence_run
            assert await kernel.runtime._start_trigger(claim) == run_id
            harness._scripts[run_id] = (('read_task', {'task': task['task_id']}),)
            await kernel.runtime.execute(lease)
            assert (await kernel.runtime.result(run_id, harness.principal)).status.value == 'completed'
        assert (await schedules.rows(kernel, harness))['schedules'][0]['state'] == (
            'cancelled' if control == 'cancel_schedule' else 'active')

    harness._drive(scenario)
