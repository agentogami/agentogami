"""04.82: a remote durable stop after the real brief remains cancellation."""
import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec, GuardViolation, PolicyApprovalSpec
from agentogami.hosts import task_context
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose import Composer
from agentogami.kernel.context.tail import with_protected
from agentogami.kernel.state import tables
from agentogami.testing import schedules, tasks
from tests.hosts.test_three_controls import _snapshot
from tests.hosts.test_trigger_scheduler import _task_harness, _scheduler, _create


@pytest.mark.postgres
def test_0482_remote_task_stop_after_real_brief_cancels_protected_run(pg_schema, monkeypatch):
    harness = _task_harness(pg_schema)
    raw = harness._client.spec.model_dump(mode='json')
    raw['models']['summarizer'] = dict(raw['models']['main'])
    raw['policy']['approvals']['create_task'] = PolicyApprovalSpec(reviewers={'role': 'supervisor'}).model_dump(mode='json')
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))
    original_compose = Composer.__init__
    def protected(self, **kwargs):
        kwargs.update(status_block=True, _compaction_window=64_000)
        original_compose(self, **kwargs)
    monkeypatch.setattr(Composer, '__init__', protected)

    async def scenario(kernel):
        created = await tasks.admit(harness, kernel, (('create_task', {
            **tasks.CREATE, 'limits': {'spend': 1_000_000, 'max_runs': 2}}),),
            session='protected-stop-creation', key='protected-stop-creation')
        await tasks.execute(harness, kernel, created)
        [task] = (await tasks.rows(kernel, harness))['tasks']
        schedule = await _create(harness, kernel, task=task['task_id'], prompt=None, scope=['read_task'])
        scheduler = await _scheduler(kernel)
        run_id = await kernel.runtime._start_trigger(await scheduler.claim(schedule))
        [lease] = await kernel.runtime.claim('protected-stop-worker', 1)
        assert lease.run_id == run_id
        harness._scripts[run_id] = (('read_task', {'task': task['task_id']}),)
        before = await _snapshot(kernel, harness)
        schedule_before = await schedules.rows(kernel, harness)
        task_before = await tasks.rows(kernel, harness)
        brief_read, release = asyncio.Event(), asyncio.Event()
        captured = []
        actual_reader = task_context.read_task_brief
        async def after_real_brief(units, deps, **kwargs):
            brief = await actual_reader(units, deps, **kwargs)
            if deps.identity.run_id == run_id:
                assert brief.startswith('[task brief:') and task['objective'] in brief
                captured.append(deps)
                brief_read.set()
                await release.wait()
            return brief
        monkeypatch.setattr(task_context, 'read_task_brief', after_real_brief)
        executing = asyncio.create_task(kernel.runtime.execute(lease))
        try:
            await asyncio.wait_for(brief_read.wait(), 15)
            assert not executing.done() and len(captured) == 1
            async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                                   clock=harness.clock) as remote:
                assert remote.runtime is not kernel.runtime
                current = (await tasks.rows(kernel, harness))['tasks'][0]
                await remote.runtime._task_starts.control(harness.principal, task['task_id'],
                    current['revision'], 'stopped', 'cancelled')
            async with kernel.host.engine.connect() as conn:
                run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
            assert run['cancel_requested'] and run['status'] == 'running'
            assert not executing.done() and not captured[0].stop.is_set(), 'remote stop must not be masked by local task interruption'
            # Use the real stopped run: invalid identity must still win over
            # its committed cancel flag at the protected-record boundary.
            async def empty_status(deps):
                return []
            reader = with_protected(empty_status, kernel.host.units, window=64_000)
            identity = captured[0].identity
            for field, value in (
                ('principal', identity.principal.model_copy(update={'subject_id': 'other'})),
                ('session_id', identity.session_id + '-other'),
                ('generation', identity.generation + 1),
            ):
                invalid = captured[0].model_copy(update={'identity': identity.model_copy(update={field: value})})
                with pytest.raises(GuardViolation, match='protected context run identity changed'):
                    await reader(invalid)
            release.set()
            await asyncio.wait_for(executing, 15)
        finally:
            release.set()
            if not executing.done():
                executing.cancel()
            await asyncio.gather(executing, return_exceptions=True)
        assert (await kernel.runtime.result(run_id, harness.principal)).status.value == 'cancelled'
        stopped = await tasks.rows(kernel, harness)
        assert stopped['tasks'][0]['state'] == 'stopped'
        assert {key: value for key, value in stopped.items() if key != 'tasks'} == {
            key: value for key, value in task_before.items() if key != 'tasks'}
        assert await schedules.rows(kernel, harness) == schedule_before
        after = await _snapshot(kernel, harness)
        for name in ('operations', 'approvals', 'reservations', 'run_requests'):
            assert after[name] == before[name], 'remote cancellation admits no new effect or model attempt'
        assert run_id not in harness._transports, 'the protected cancellation must precede provider admission'

    harness._drive(scenario)
