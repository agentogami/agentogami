"""04.81: real UOW boundaries, independent COMMIT witnesses, native callbacks.

"""
import asyncio
from contextlib import asynccontextmanager, ExitStack

import pytest
from sqlalchemy import select

from agentogami.contracts import StateUnavailable
from agentogami.hosts.task_start_schema import starts
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.testing import schedules, tasks
from agentogami.testing.fakes.connector import ResponseLost
from agentogami.testing.schedule_fixture import ScheduleLostResponseFixture
from tests.hosts.test_trigger_scheduler import _harness, _scheduler, _create, _task_harness, _task_schedule
from agentogami.testing.fixture_harness import fixture_setup


async def _witness(kernel, harness):
    # Assertions use this separate connection, never swallowed after_commit hooks.
    async with kernel.host.engine.connect() as conn:
        # The host relay may mark exported_at while we read. Compare every
        # immutable event field and order by durable identity, not heap order.
        return {table.name: [dict(row) for row in (await conn.execute(select(
            *(column for column in table.c if column.name != 'exported_at')).where(
            table.c.client_id == harness.client_id).order_by(*table.primary_key.columns))).mappings()]
            for table in (tables.runs, tables.run_requests, tables.budget_scopes,
                          tables.outbox_events, starts)}


@pytest.mark.postgres
@pytest.mark.parametrize('target', ['prompt', 'task'])
@pytest.mark.parametrize('phase', ['claim_before', 'claim_after', 'admit_before', 'admit_after'])
def test_scheduler_commit_loss_preserves_exact_occurrence_and_task_binding(pg_schema, target, phase):
    harness = _harness(pg_schema) if target == 'prompt' else _task_harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel) if target == 'prompt' else (await _task_schedule(harness, kernel))[1]
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule) if phase.startswith('admit') else None
        baseline = await _witness(kernel, harness)
        before = await schedules.rows(kernel, harness)
        runtime = scheduler.runtime
        original = runtime._units
        landed = []

        @asynccontextmanager
        async def losing_units(scope):
            async with original(scope) as uow:
                yield uow
                if phase.endswith('before'):
                    raise ResponseLost('crash before real COMMIT')
            landed.append(await _witness(kernel, harness))
            raise StateUnavailable(commit_unknown=True)

        runtime._units = losing_units
        try:
            with pytest.raises((ResponseLost, StateUnavailable)):
                if claim is None:
                    await scheduler.claim(schedule)
                else:
                    await kernel.runtime._start_trigger(claim)
        finally:
            runtime._units = original
        observed = await _witness(kernel, harness)
        recorded = await schedules.rows(kernel, harness)
        if phase.endswith('before'):
            assert landed == [] and observed == baseline and recorded == before
        else:
            assert landed == [observed]
            [occurrence] = recorded['occurrences']
            assert occurrence['status'] == ('pending' if phase.startswith('claim') else 'admitted')
            if phase.startswith('claim'):
                assert observed['runs'] == baseline['runs']
                if target == 'task':
                    [task_claim] = observed[starts.name]
                    assert task_claim['status'] == 'pending' and task_claim['request_key'] == occurrence['request_key']
            else:
                new_runs = [row for row in observed['runs'] if row not in baseline['runs']]
                assert len(new_runs) == 1 and new_runs[0]['run_id'] == occurrence['run_id']
                assert len(observed['run_requests']) == len(baseline['run_requests']) + 1
                assert len(observed['budget_scopes']) == len(baseline['budget_scopes']) + 1
                assert len([row for row in observed['outbox_events'] if row['run_id'] == occurrence['run_id']
                            and row['type'] == 'run.admitted']) == 1
                if target == 'task':
                    assert observed[starts.name][0]['run_id'] == occurrence['run_id']
        # A fresh host recovers the persisted claim; an admitted request replays.
        async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=harness.clock) as remote:
            restarted = await _scheduler(remote)
            recovered = claim or await restarted.claim(schedule)
            run_id = await remote.runtime._start_trigger(recovered)
            assert await remote.runtime._start_trigger(recovered) == run_id
            assert await remote.runtime._for_run(run_id, harness._scope) is restarted.runtime
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        final = await _witness(kernel, harness)
        assert occurrence['run_id'] == run_id
        assert len([row for row in final['run_requests'] if row['request_key'] == request_key_digest(occurrence['request_key'])]) == 1
        if target == 'task':
            assert len(final[starts.name]) == 1 and final[starts.name][0]['run_id'] == run_id

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduler_retry_waits_for_late_first_commit_then_replays(pg_schema):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(await _create(harness, kernel))
        reached, release, retry_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        runtime = scheduler.runtime
        original = runtime._units

        @asynccontextmanager
        async def delayed_units(scope):
            async with original(scope) as uow:
                yield uow
                reached.set()
                await release.wait()
            raise StateUnavailable(commit_unknown=True)

        runtime._units = delayed_units
        try:
            async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                                   clock=harness.clock) as remote:
                retry_scheduler = await _scheduler(remote)
                retry_runtime = retry_scheduler.runtime
                reserve = retry_runtime._reserve

                async def retry_reserve(*args):
                    retry_entered.set()
                    return await reserve(*args)

                retry_runtime._reserve = retry_reserve
                jobs = []
                try:
                    first = asyncio.create_task(kernel.runtime._start_trigger(claim))
                    jobs.append(first)
                    await asyncio.wait_for(reached.wait(), 15)
                    second = asyncio.create_task(remote.runtime._start_trigger(claim))
                    jobs.append(second)
                    await asyncio.wait_for(retry_entered.wait(), 15)
                    assert not second.done()
                    release.set()
                    with pytest.raises(StateUnavailable):
                        await asyncio.wait_for(first, 15)
                    run_id = await asyncio.wait_for(second, 15)
                    assert await remote.runtime._for_run(run_id, harness._scope) is retry_runtime
                finally:
                    release.set()
                    for job in jobs:
                        job.cancel()
                    await asyncio.gather(*jobs, return_exceptions=True)
                    retry_runtime._reserve = reserve
        finally:
            runtime._units = original
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        witness = await _witness(kernel, harness)
        assert occurrence['run_id'] == run_id
        assert len([row for row in witness['run_requests'] if row['request_key'] == request_key_digest(claim.request_key)]) == 1

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('cancel', [False, True])
def test_scheduler_native_write_lost_reply_preserves_effect_and_unknown(pg_schema, monkeypatch, cancel):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel, scope=['pause_schedule'])
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        run_id = await kernel.runtime._start_trigger(claim)
        harness._scripts[run_id] = (('pause_schedule', {'schedule_id': schedule['schedule_id'], 'expected_revision': 0}),)
        witnesses, calls = [], []

        @asynccontextmanager
        async def losing_units(scope):
            action = authorized_action()
            target = action is not None and action.prepared.call_key[0] == run_id and action.prepared.tool == 'pause_schedule'
            if target:
                calls.append(action.idempotency_key)
            async with kernel.host.units(scope) as uow:
                yield uow
            if target and not witnesses:
                witnesses.append(await schedules.rows(kernel, harness))
                if cancel:
                    async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                                           clock=harness.clock) as remote:
                        await remote.runtime.cancel(run_id, harness.principal)
                raise ResponseLost('native schedule mutation reply lost after destination COMMIT')

        with ExitStack() as stack:
            original_assemble = kernel.composer.assemble

            async def observe_assembly(ref):
                assembled = await original_assemble(ref)
                surface = kernel.composer._assembled_surface(ref, engine=assembled.engine)
                matched = []
                for fixture in surface.fixtures:
                    if type(fixture) is ScheduleLostResponseFixture:
                        assert surface.callbacks[fixture.spec.name] is fixture.callback
                        matched.append(fixture.spec.name)
                        stack.enter_context(fixture_setup(fixture, units=losing_units,
                            fence=kernel.composer._triggers.mutation_fence(surface.registry)))
                assert 'pause_schedule' in matched
                return assembled

            monkeypatch.setattr(kernel.composer, 'assemble', observe_assembly)
            await tasks.execute(harness, kernel, run_id)
            monkeypatch.setattr(kernel.composer, 'assemble', original_assemble)
        assert len(witnesses) == 1
        assert (await schedules.rows(kernel, harness)) == witnesses[0]
        assert witnesses[0]['schedules'][0]['state'] == 'paused'
        assert len(calls) == (1 if cancel else 2) and len(set(calls)) == 1
        async with kernel.host.engine.connect() as conn:
            [operation] = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()
            run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
        assert operation['status'] == ('unknown' if cancel else 'succeeded')
        assert run['status'] == ('needs_reconciliation' if cancel else 'completed')
        assert await kernel.runtime._start_trigger(claim) == run_id
        assert await scheduler.tick() == ()

    harness._drive(scenario)
