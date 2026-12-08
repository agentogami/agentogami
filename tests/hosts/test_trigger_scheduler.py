"""T04.81: scheduled occurrences use native admission, with durable dedupe."""
import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from agentogami.hosts import triggers
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.testing import schedules, tasks
from agentogami.testing.reference.harness import ReferenceKernel


def _harness(pg_schema):
    harness = ReferenceKernel(pg_schema, client=schedules.fixture_client())
    harness.principal = harness.principal.model_copy(update={
        'scopes': frozenset({'schedules.read', 'schedules.write'})})
    return harness


async def _scheduler(kernel):
    assembled = await kernel.composer.assemble(kernel.spec_ref)
    registry = kernel.composer._assembled_surface(kernel.spec_ref, engine=assembled.engine).registry
    # The explicit scheduler binds the selected native Runtime, not its host
    # routing facade: assigning private hooks on that facade shadows delegation.
    runtime = kernel.runtime.default
    assert await kernel.runtime.runtime_for(kernel.spec_ref) is runtime
    assert kernel.runtime._start_trigger.__self__ is runtime
    scheduler = triggers.TriggerScheduler(runtime, preflight=kernel.composer._triggers, registry=registry)
    assert kernel.runtime._trigger_starts is scheduler
    return scheduler


async def _create(harness, kernel, **changes):
    args = schedules.create_args(harness)
    args['cadence'] = {'interval_s': 60.0, 'anchor_ts': harness.clock().timestamp()}
    args.update(changes)
    created = await schedules.admit(harness, kernel, (('create_schedule', args),),
        session='scheduler-creation', key='create-scheduler')
    await tasks.execute(harness, kernel, created)
    [schedule] = (await schedules.rows(kernel, harness))['schedules']
    return schedule


@pytest.mark.postgres
def test_one_run_per_occurrence_two_schedulers(pg_schema):
    harness = ReferenceKernel(pg_schema, client=schedules.fixture_client())
    harness.principal = harness.principal.model_copy(update={
        'scopes': frozenset({'schedules.read', 'schedules.write'})})

    async def scenario(kernel):
        args = schedules.create_args(harness)
        args['cadence'] = {'interval_s': 60.0, 'anchor_ts': harness.clock().timestamp() - 30}
        created = await schedules.admit(harness, kernel, (('create_schedule', args),),
            session='scheduler-creation', key='create-scheduler')
        await tasks.execute(harness, kernel, created)
        [schedule] = (await schedules.rows(kernel, harness))['schedules']
        scheduler_type = getattr(triggers, 'TriggerScheduler', None)
        assert scheduler_type is not None, '04.81 requires a trusted durable scheduler host'
        assembled = await kernel.composer.assemble(kernel.spec_ref)
        registry = kernel.composer._assembled_surface(kernel.spec_ref, engine=assembled.engine).registry
        barrier = asyncio.Event()
        ready = 0

        async def tick(scheduler):
            nonlocal ready
            ready += 1
            if ready == 2:
                barrier.set()
            await barrier.wait()
            return await scheduler.tick()

        from agentogami.hosts.wiring import open_kernel
        async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=lambda: harness.clock() - timedelta(seconds=2)) as local, \
                   open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=lambda: harness.clock() + timedelta(seconds=2)) as remote:
            first = await _scheduler(local)
            second = await _scheduler(remote)
            assert second.runtime is not first.runtime
            await asyncio.wait_for(asyncio.gather(tick(first), tick(second)), 15)
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['schedule_id'] == schedule['schedule_id']
        assert occurrence['request_key'] == 'trg:' + schedule['schedule_id'] + ':' + occurrence['scheduled_for']
        assert occurrence['status'] == 'admitted'
        assert occurrence['delivery_status'] == 'pending'
        async with kernel.host.engine.connect() as connection:
            admitted = (await connection.execute(select(tables.runs).where(
                tables.runs.c.client_id == harness.client_id,
                tables.runs.c.run_id != created))).mappings().all()
        assert len(admitted) == 1
        [run] = admitted
        assert run['run_id'] == occurrence['run_id']
        assert run['principal']['kind'] == 'trigger'
        assert run['principal']['subject_id'] == harness.principal.subject_id
        assert run['scope']['allowed_tools'] == ['list_schedules']
        assert run['session_id'] != 'scheduler-creation'
        await (await _scheduler(kernel)).tick()
        assert (await schedules.rows(kernel, harness))['occurrences'] == [occurrence]

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('previous', ['cancelled', 'completed'])
def test_scheduler_refuses_prepopulated_derived_session(pg_schema, previous):
    from agentogami.contracts import GuardViolation, NotFound
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        human = await kernel.runtime.start(harness.principal, claim.session_id, 'human history', 'human-first')
        if previous == 'cancelled':
            await kernel.runtime.cancel(human, harness.principal)
            assert (await kernel.runtime.result(human, harness.principal)).status.value == 'cancelled'
        else:
            harness._scripts[human] = (('list_schedules', {}),)
            await tasks.execute(harness, kernel, human)
        expected = GuardViolation if previous == 'cancelled' else NotFound
        with pytest.raises(expected):
            await kernel.runtime._start_trigger(claim)
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['status'] == 'pending' and occurrence['run_id'] is None
        async with kernel.host.engine.connect() as connection:
            rows = (await connection.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.session_id == claim.session_id))).scalars().all()
        assert rows == [human]

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('winner', ['human', 'trigger'])
def test_scheduler_human_session_collision_uses_native_start_serialization(pg_schema, winner):
    from agentogami.contracts import Conflict, GuardViolation
    from agentogami.hosts.wiring import open_kernel
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        inserted, release, reserved = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=harness.clock) as remote:
            await _scheduler(remote)
            first, second = scheduler.runtime, remote.runtime.default
            assert await remote.runtime.runtime_for(remote.spec_ref) is second
            original_admit, original_reserve = first._admit, second._reserve
            async def held(*args, **kwargs):
                result = await original_admit(*args, **kwargs)
                inserted.set()
                await release.wait()
                return result
            async def announced(*args, **kwargs):
                result = await original_reserve(*args, **kwargs)
                reserved.set()
                return result
            first._admit, second._reserve = held, announced
            async def start(runtime, kind):
                if kind == 'trigger':
                    return await runtime._start_trigger(claim)
                return await runtime.start(harness.principal, claim.session_id, 'human', 'human-race')
            jobs = []
            try:
                first_job = asyncio.create_task(start(first, winner))
                jobs.append(first_job)
                await asyncio.wait_for(inserted.wait(), 15)
                second_job = asyncio.create_task(start(second, 'trigger' if winner == 'human' else 'human'))
                jobs.append(second_job)
                await asyncio.wait_for(reserved.wait(), 15)
                assert not second_job.done(), 'the uncommitted session holder serializes the other native host'
                release.set()
                run_id, refused = await asyncio.wait_for(asyncio.gather(first_job, second_job,
                    return_exceptions=True), 15)
                assert isinstance(run_id, str) and isinstance(refused, Conflict)
                assert await kernel.runtime._for_run(run_id, harness._scope) is first
            finally:
                release.set()
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                first._admit, second._reserve = original_admit, original_reserve
        if winner == 'trigger':
            harness._scripts[run_id] = (('list_schedules', {}),)
            await tasks.execute(harness, kernel, run_id)
            assert await kernel.runtime._start_trigger(claim) == run_id, 'exact replay precedes freshness refusal'
        else:
            await kernel.runtime.cancel(run_id, harness.principal)
            assert (await kernel.runtime.result(run_id, harness.principal)).status.value == 'cancelled'
            with pytest.raises(GuardViolation, match='fresh session'):
                await kernel.runtime._start_trigger(claim)
        async with kernel.host.engine.connect() as connection:
            rows = (await connection.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.session_id == claim.session_id))).scalars().all()
        assert rows == [run_id]

    harness._drive(scenario)


async def _client_requests(kernel, harness):
    """Every admitted request of the client. Since 0030 keys are digests, so a test tells trigger
    admissions apart by subtracting the requests that existed before the scheduler acted."""
    async with kernel.host.engine.connect() as conn:
        return set((await conn.execute(select(tables.run_requests.c.run_id).where(
            tables.run_requests.c.client_id == harness.client_id))).scalars().all())


@pytest.mark.postgres
@pytest.mark.parametrize('policy', ['skip', 'run_once'])
def test_scheduler_cold_first_tick_applies_missed_policy_from_creation_anchor(pg_schema, policy):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        anchor = harness.clock()
        schedule = await _create(harness, kernel, missed_policy=policy)
        assert schedule['cadence']['anchor_ts'] == anchor.timestamp()
        prior = await _client_requests(kernel, harness)  # 0030 digests carry no 'trg:' prefix
        assert (await schedules.rows(kernel, harness))['occurrences'] == []
        harness.clock.advance(605)
        scheduler = await _scheduler(kernel)
        catchup = await scheduler.tick()
        assert len(catchup) == (0 if policy == 'skip' else 1), 'cold first tick must apply missed policy from the unprocessed creation anchor'
        [watermark] = (await schedules.rows(kernel, harness))['occurrences']
        assert watermark['scheduled_for'] == (anchor + timedelta(seconds=600)).isoformat()
        assert watermark['status'] == ('skipped' if policy == 'skip' else 'admitted')
        assert watermark['run_id'] is None if policy == 'skip' else watermark['run_id'] == catchup[0]
        initial_requests = await _client_requests(kernel, harness) - prior
        assert set(initial_requests) == set(catchup), 'cold start must not admit a historical flood'
        harness.clock.advance(10)
        assert await scheduler.tick() == (), 'the first durable watermark must survive repeated polling'
        assert (await schedules.rows(kernel, harness))['occurrences'] == [watermark]
        harness.clock.advance(45)
        [next_run] = await scheduler.tick()
        recorded = (await schedules.rows(kernel, harness))['occurrences']
        assert len(recorded) == 2
        [normal] = [row for row in recorded if row['scheduled_for'] != watermark['scheduled_for']]
        assert normal['scheduled_for'] == (anchor + timedelta(seconds=660)).isoformat()
        assert normal['status'] == 'admitted' and normal['run_id'] == next_run
        final_requests = await _client_requests(kernel, harness) - prior
        assert set(final_requests) == set(catchup) | {next_run}

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('policy', ['skip', 'run_once'])
def test_scheduler_missed_intervals_persist_fast_forward_without_burst(pg_schema, policy):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel, missed_policy=policy)
        scheduler = await _scheduler(kernel)
        initial = await scheduler.tick()
        assert len(initial) == 1
        harness.clock.advance(605)
        catchup = await scheduler.tick()
        assert len(catchup) == (0 if policy == 'skip' else 1), 'missed policy must control catch-up'
        recorded = (await schedules.rows(kernel, harness))['occurrences']
        assert len(recorded) == 2, 'one durable watermark collapses the missed backlog'
        latest = max(recorded, key=lambda row: row['scheduled_for'])
        assert latest['status'] == ('skipped' if policy == 'skip' else 'admitted')
        assert latest['run_id'] is None if policy == 'skip' else latest['run_id'] == catchup[0]
        harness.clock.advance(10)
        assert await scheduler.tick() == (), 'fast-forward must survive repeated polling'
        harness.clock.advance(45)
        assert len(await scheduler.tick()) == 1, 'the next normal interval remains eligible'
        assert len((await schedules.rows(kernel, harness))['occurrences']) == 3

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduled_native_narrowing_uses_current_creator_without_session_grant(pg_schema):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel, scope=['pause_schedule'])
        scheduler = await _scheduler(kernel)
        [run_id] = await scheduler.tick()
        harness._scripts[run_id] = (('pause_schedule', {
            'schedule_id': schedule['schedule_id'], 'expected_revision': 0}),)
        [lease] = await kernel.runtime.claim('scheduled-read-worker', 1)
        assert lease.run_id == run_id
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as connection:
            operations = (await connection.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().all()
            result = (await connection.execute(select(tables.runs).where(
                tables.runs.c.run_id == run_id))).mappings().one()
        assert result['status'] == 'completed'
        assert (await schedules.rows(kernel, harness))['schedules'][0]['state'] == 'paused', \
            'native trigger narrowing must retain current creator authority'
        assert len(operations) == 1
        assert operations[0]['status'] == 'succeeded'
        assert operations[0]['grant_id'] is None

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_delivery_retry_records_presentation_without_starting_again(pg_schema):
    from agentogami.contracts import GuardViolation
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        run_id = await kernel.runtime._start_trigger(claim)
        harness._scripts[run_id] = (('list_schedules', {}),)
        await tasks.execute(harness, kernel, run_id)
        record = getattr(scheduler, 'record_delivery', None)
        assert record is not None, '04.81 requires durable independent delivery state'
        await record(claim, 'failed')
        [failed] = (await schedules.rows(kernel, harness))['occurrences']
        assert failed['run_id'] == run_id and failed['delivery_status'] == 'failed'
        await record(claim, 'delivered')
        await record(claim, 'delivered')
        with pytest.raises(GuardViolation):
            await record(claim, 'failed')
        [delivered] = (await schedules.rows(kernel, harness))['occurrences']
        assert delivered == dict(failed, delivery_status='delivered')
        assert await scheduler.tick() == ()
        async with kernel.host.engine.connect() as connection:
            run = (await connection.execute(select(tables.runs).where(
                tables.runs.c.run_id == run_id))).mappings().one()
        assert run['status'] == 'completed', 'presentation retries never alter the run outcome'

    harness._drive(scenario)


def _task_harness(pg_schema):
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose import DeploySpec
    client = schedules.fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw['capabilities']['tasks'] = tasks.fixture_client().spec.model_dump(mode='json')['capabilities']['tasks']
    deploy = client.deploy.model_dump(mode='json')
    scopes = ['schedules.read', 'schedules.write', 'tasks.read', 'tasks.write']
    deploy['identity']['tokens'][0]['scopes'] = scopes
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema, client=client)
    harness.principal = harness.principal.model_copy(update={'scopes': frozenset(scopes)})
    return harness


async def _task_schedule(harness, kernel):
    task_run = await tasks.admit(harness, kernel, (('create_task', dict(tasks.CREATE)),),
        session='task-creation', key='create-task-target')
    await tasks.execute(harness, kernel, task_run)
    [task] = (await tasks.rows(kernel, harness))['tasks']
    schedule = await _create(harness, kernel, task=task['task_id'], prompt=None, scope=['read_task'])
    return task, schedule


@pytest.mark.postgres
def test_scheduler_task_target_uses_task_starter_and_shared_once_allowance(pg_schema):
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_start_schema import starts
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, schedule = await _task_schedule(harness, kernel)
        scheduler = await _scheduler(kernel)
        [run_id] = await scheduler.tick()
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        async with kernel.host.engine.connect() as connection:
            claimed = (await connection.execute(select(starts).where(
                starts.c.client_id == harness.client_id))).mappings().all()
            run = (await connection.execute(select(tables.runs).where(
                tables.runs.c.run_id == run_id))).mappings().one()
        assert len(claimed) == 1
        assert claimed[0]['task_id'] == task['task_id']
        assert claimed[0]['request_key'] == occurrence['request_key']
        assert claimed[0]['run_id'] == run_id and claimed[0]['status'] == 'admitted'
        assert run['principal']['kind'] == 'trigger'
        assert run['scope']['limits']['spend'] <= task['spend_limit']
        harness._scripts[run_id] = (('read_task', {'task': task['task_id']}),)
        await tasks.execute(harness, kernel, run_id)
        harness.clock.advance(60)
        with pytest.raises(GuardViolation, match='allowance|limit'):
            await scheduler.claim(schedule)
        async with kernel.host.engine.connect() as connection:
            after = (await connection.execute(select(starts).where(
                starts.c.client_id == harness.client_id))).mappings().all()
        assert after == claimed, 'a new occurrence cannot reset the task lifetime allowance'
        assert schedule['task'] == task['task_id']

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('path', ['scanner', 'direct'])
def test_scheduler_pending_task_cannot_bypass_occurrence_admission(pg_schema, path):
    from agentogami.contracts import GuardViolation
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        _, schedule = await _task_schedule(harness, kernel)
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        if path == 'scanner':
            await kernel.runtime._task_starts.scan()
        else:
            with pytest.raises(GuardViolation, match='occurrence'):
                await kernel.runtime._start_task(claim.task_claim)
        async with kernel.host.engine.connect() as connection:
            escaped = (await connection.execute(select(tables.run_requests).where(
                tables.run_requests.c.client_id == harness.client_id,
                tables.run_requests.c.request_key == request_key_digest(claim.request_key)))).mappings().all()
        assert escaped == [], 'ordinary task admission must not steal a scheduled occurrence'
        run_id = await kernel.runtime._start_trigger(claim)
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['run_id'] == run_id

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_exact_write_approval_preserves_trigger_and_refuses_session_grant(pg_schema):
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionConflict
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
        harness._scripts[run_id] = (('pause_schedule', {
            'schedule_id': schedule['schedule_id'], 'expected_revision': 0}),)
        [lease] = await kernel.runtime.claim('trigger-approval-worker', 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as connection:
            [approval] = (await connection.execute(select(tables.approvals).where(
                tables.approvals.c.run_id == run_id))).mappings().all()
        assert approval['status'] == 'pending'
        assert (await schedules.rows(kernel, harness))['schedules'][0]['state'] == 'active'
        authority = kernel.composer._authority
        reviewer = await authority.current(harness.client_id, 't1', 'reviewer-1')
        declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        service = ApprovalDecisions(kernel.host.units, authority, tools=declarations,
            clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
        pending, _ = await service.list_pending(reviewer.principal)
        assert [row['approval_id'] for row in pending] == [approval['approval_id']], \
            'current human reviewer must see the exact trigger request'
        with pytest.raises(DecisionConflict, match='session grant'):
            await service.decide(approval['approval_id'], reviewer.principal, 'approve_for_session', approval['revision'])
        await service.decide(approval['approval_id'], reviewer.principal, 'approve', approval['revision'])
        [lease] = await kernel.runtime.claim('trigger-approval-worker', 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as connection:
            [operation] = (await connection.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().all()
            grants = (await connection.execute(select(tables.session_grants).where(
                tables.session_grants.c.client_id == harness.client_id))).mappings().all()
        assert operation['status'] == 'succeeded'
        assert operation['approval_id'] == approval['approval_id'] and operation['grant_id'] is None
        assert grants == []
        assert (await schedules.rows(kernel, harness))['schedules'][0]['state'] == 'paused'

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_failed_task_does_not_starve_other_due_schedule(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, schedule = await _task_schedule(harness, kernel)
        scheduler = await _scheduler(kernel)
        await kernel.runtime._task_starts.control(harness.principal, task['task_id'], task['revision'], 'paused', 'manual')
        args = schedules.create_args(harness)
        args['cadence'] = {'interval_s': 60.0, 'anchor_ts': harness.clock().timestamp()}
        run = await schedules.admit(harness, kernel, (('create_schedule', args),),
            session='other-schedule', key='other-schedule')
        await tasks.execute(harness, kernel, run)
        [run_id] = await scheduler.tick()
        recorded = (await schedules.rows(kernel, harness))['occurrences']
        assert len(recorded) == 1
        assert recorded[0]['run_id'] == run_id and recorded[0]['schedule_id'] == args['schedule_id']
        assert recorded[0]['schedule_id'] != schedule['schedule_id']

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_two_native_task_hosts_bind_one_occurrence_and_one_task_claim(pg_schema):
    from agentogami.hosts.task_start_schema import starts
    from agentogami.hosts.wiring import open_kernel
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, _ = await _task_schedule(harness, kernel)
        first = await _scheduler(kernel)
        async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=harness.clock) as remote:
            second = await _scheduler(remote)
            outcomes = await asyncio.wait_for(asyncio.gather(first.tick(), second.tick()), 15)
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        async with kernel.host.engine.connect() as conn:
            [claim] = (await conn.execute(select(starts).where(starts.c.task_id == task['task_id']))).mappings().all()
            requests = (await conn.execute(select(tables.run_requests).where(
                tables.run_requests.c.request_key == request_key_digest(occurrence['request_key'])))).mappings().all()
        assert {run_id for outcome in outcomes for run_id in outcome} == {occurrence['run_id']}
        assert len(requests) == 1
        assert occurrence['status'] == claim['status'] == 'admitted'
        assert occurrence['run_id'] == claim['run_id'] == requests[0]['run_id']

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('field,value', [('input', 'changed input'), ('revision', 100),
    ('request_key', 'forged-occurrence'), ('session_id', 'another-session')])
def test_scheduler_claim_body_cannot_change_at_admission(pg_schema, field, value):
    from agentogami.contracts import GuardViolation
    harness = _harness(pg_schema)

    async def scenario(kernel):
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(await _create(harness, kernel))
        with pytest.raises(GuardViolation):
            await kernel.runtime._start_trigger(replace(claim, **{field: value}))
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['status'] == 'pending' and occurrence['run_id'] is None
        async with kernel.host.engine.connect() as conn:
            escaped = (await conn.execute(select(tables.run_requests).where(
                tables.run_requests.c.request_key.in_([request_key_digest(claim.request_key), request_key_digest('forged-occurrence')])))).all()
        assert escaped == []
        run_id = await kernel.runtime._start_trigger(claim)
        assert (await schedules.rows(kernel, harness))['occurrences'][0]['run_id'] == run_id

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('policy', ['skip', 'run_once'])
def test_scheduler_one_shot_missed_policy_is_durable(pg_schema, policy):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        await _create(harness, kernel, cadence={'at_ts': harness.clock().timestamp() - 121}, missed_policy=policy)
        scheduler = await _scheduler(kernel)
        runs = await scheduler.tick()
        assert len(runs) == (0 if policy == 'skip' else 1)
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['status'] == ('skipped' if policy == 'skip' else 'admitted')
        harness.clock.advance(3600)
        assert await scheduler.tick() == ()
        assert (await schedules.rows(kernel, harness))['occurrences'] == [occurrence]

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_scheduled_occurrence_is_refused_by_the_start_gate_backs_off_and_runs_when_it_opens(pg_schema):
    """The start gate speaks to an occurrence's claim too. At zero credits it starts no run,
    keeps the pending occurrence, and the scheduler does not ask the gate on every tick; once credits are back it starts the same one."""
    from agentogami.hosts.task_starter import START_REFUSED_BACKOFF_S
    from agentogami.kernel.budget.hooks import StartRefused
    harness = _harness(pg_schema)
    asked = []

    async def scenario(kernel):
        schedule = await _create(harness, kernel, missed_policy='run_once')
        prior = await _client_requests(kernel, harness)
        harness.clock.advance(605)
        scheduler = await _scheduler(kernel)

        async def gate(principal, request_key):
            asked.append(request_key)
            raise StartRefused('insufficient_credits', 'You are out of credits.')
        kernel.budget._start_gate = gate
        for _ in range(3):
            assert await scheduler.tick() == ()
        assert len(asked) == 1, 'three ticks inside the back-off asked the gate once'
        assert await _client_requests(kernel, harness) == prior, 'a refused occurrence started no run'
        scheduler._refused_until['schedule_gone'] = 1e12
        assert await scheduler.tick() == ()
        assert set(scheduler._refused_until) == {schedule['schedule_id']}, 'a schedule that is gone keeps no back-off (round 2, finding 4)'
        kernel.budget._start_gate = None
        assert await scheduler.tick() == (), 'still inside the back-off'
        harness.clock.advance(START_REFUSED_BACKOFF_S + 1)
        [run] = await scheduler.tick()
        assert await _client_requests(kernel, harness) - prior == {run}
    harness._drive(scenario)
