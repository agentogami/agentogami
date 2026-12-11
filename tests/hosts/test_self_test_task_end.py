"""H2 (the full-stack run, lane B, 2026-10-18): a finished self-test left its host-made task (hosts/self_test_task.py)
`active`, so after two agents the person's task cap (2 active tasks per principal, hosts/task_controls.py) was full and
the third agent's self-test never ran ("task principal capacity is full").

The task now ends with its evaluation, in the same unit as the report, through the tasks capability's own writer
(capabilities/tasks/host_tasks.py): done for a completed evaluation, partial for an incomplete one, stopped for a
cancelled or superseded one. A later evaluation of the same build reopens a done or partial task (one cap per build).
No live model: the designer and the target agent are scripted.
"""
import hashlib
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_driver import _target
from test_quality_starter import _fixture as _starter_fixture, window_on


def _fixture(*args, window=True, **kwargs):
    """The starter's workspace with fixing by itself turned on (these tests are about the window); `window=False`: the default."""
    found = _starter_fixture(*args, **kwargs)
    if window:
        window_on(found[2], found[3])
    return found
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.policy import scope_of
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


def _admit_two_evaluations(brain_api_db, brain_client, tmp_path, first_spend=500_000):
    """The build's own self-test: the build, the published set and test world, then two eval_run calls (no task named)
    that differ only in their total spend, so the second is a new job under the same build approval."""
    from agentogami.hosts.test_world import demo_fixture
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.testing.quality import CASE
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)

    def evaluate(spend):
        async def call(_):
            async with shared['kernel'].host.engine.connect() as conn:
                published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                    versions.c.workspace_id == wid))).mappings()}
            total = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=spend)
            case = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40_000)
            return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
                set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
                fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
                total_limits=total, case_limits=case))
        return call
    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built')]
    for kind, payload in [('set', {'cases': [CASE], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='self-test', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate(first_spend), Text('Admitted'), evaluate(400_000), Text('Admitted again')]
    return settings, client, products, wid, shared, CensusTransport('anthropic', replies)


async def _approve_build(api, kernel):
    [card] = (await api.get('/api/approvals', headers=_headers())).json()
    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
        json={'decision': 'approve', 'revision': card['revision']})
    assert decided.status_code == 200, decided.text


async def _job_and_task(kernel, settings, wid, *, nth):
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid)
            .order_by(evaluation_jobs.c.op_id))).mappings().all()
        jobs = sorted((evaluation_rows._job(row) for row in rows), key=lambda job: job.claim.request.total_limits.spend,
                      reverse=True)
        job = jobs[nth]
        [task] = (await conn.execute(select(tasks).where(tasks.c.task_id == job.claim.request.task))).mappings().all()
    return job, dict(task)


async def _build_and_publish(api, kernel, wid, shared, key):
    shared['kernel'] = kernel
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200
    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
    build_run = await _turn(api, kernel, wid, key + '-build')
    await _approve_build(api, kernel)
    [lease] = await kernel.runtime.claim(key + '-build', 1)
    assert lease.run_id == build_run
    await kernel.runtime.execute(lease)
    for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval'):
        await _turn(api, kernel, wid, key + '-' + name)


@pytest.mark.postgres
@pytest.mark.parametrize('first_spend, phase, state', [
    (500_000, 'completed', 'done'),
    (40_240, 'incomplete', 'partial'),   # the total holds two cases only: cap_reached, reported incomplete
])
def test_a_finished_self_test_ends_its_task_frees_the_cap_and_a_later_evaluation_reopens_it(
        brain_api_db, brain_client, tmp_path, first_spend, phase, state):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.task_controls import ACTIVE, TaskControls
    from agentogami.hosts.self_test_task import self_test_task_id
    settings, client, products, wid, shared, source = _admit_two_evaluations(
        brain_api_db, brain_client, tmp_path, first_spend)
    target = _target()

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'end')
            job, task = await _job_and_task(kernel, settings, wid, nth=0)
            assert task['task_id'] == self_test_task_id(settings.client_id, 't1', job.claim.approval_id)
            assert task['state'] == 'open'
            # D22 (lane A): the scanner's pass must not start an "initial" run of the host-made task (the host's own worker
            # claimed it and failed it with VolatileStateFailed); only the evaluation's cases run under it
            await kernel.runtime._task_starts.scan()
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(starts).where(starts.c.task_id == task['task_id']))).all()
            _, still = await _job_and_task(kernel, settings, wid, nth=0)
            assert still['state'] == 'open' and still['revision'] == task['revision']

            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert report.phase == phase, report.report.get('incomplete_reason')
            _, ended = await _job_and_task(kernel, settings, wid, nth=0)
            # the evaluation is over, so is its task: the person's cap of active tasks is not held by it
            assert ended['state'] == state and ended['state'] not in ACTIVE
            # RF-21: the build card's autopilot window (on by default) leaves the durable wake mark, in the report's own unit
            from agentogami.hosts.autopilot import wake_mark
            assert ended['revision'] > task['revision'] and ended['waiting_reason'] == wake_mark(job.evaluation_id)

            # the person's other task is not blocked by it (the cap is one active task here)
            other = {**ended, 'task_id': 'task_other', 'state': 'open'}
            controls = TaskControls(authority=None, clock=datetime.now,
                config=SimpleNamespace(max_active_tasks_per_principal=1, max_task_runs_per_deployment=99))
            owner = _who(settings.client_id)
            async with kernel.host.units(scope_of(owner)) as uow:
                await controls.capacity(uow, other)   # raises GuardViolation('task principal capacity is full') if it held

            # a second evaluation of the same build (the cap is the build's one; its claims stay counted) reopens the task.
            # BF.4: the brain's own eval_run of a build whose report is final is refused (tests/hosts/
            # test_quality_unchanged_retest.py), so after a COMPLETED evaluation the second one is the weekly check's: a run a
            # trigger occurrence is bound to. After an incomplete one (cap reached) the brain's own rerun is still admitted.
            if phase == 'completed':
                from test_quality_unchanged_retest import _occurrence_for, _run_with_input
                async def bind(run_id):
                    await _occurrence_for(kernel, run_id)
                await _run_with_input(api, kernel, wid, 'end-eval-2', 'Weekly check.', before=bind)
            else:
                await _turn(api, kernel, wid, 'end-eval-2')
            _, reopened = await _job_and_task(kernel, settings, wid, nth=1)
            assert reopened['task_id'] == ended['task_id'] and reopened['state'] == 'open'
            assert reopened['revision'] > ended['revision']
    run_async(scenario())


@pytest.mark.postgres
def test_a_cancelled_or_superseded_evaluation_stops_its_task_and_another_task_is_left_alone(
        brain_api_db, brain_client, tmp_path):
    from agentogami.hosts.self_test_task import end_self_test_task
    settings, client, products, wid, shared, source = _admit_two_evaluations(brain_api_db, brain_client, tmp_path)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'stop')
            job, task = await _job_and_task(kernel, settings, wid, nth=0)
            owner = _who(settings.client_id)
            report = SimpleNamespace(phase='incomplete', report={'incomplete_reason': 'cancelled'})
            # a request that named a task of its own: not the host's to end
            named = job.claim.model_copy(update={'request': job.claim.request.model_copy(update={'task': 'task_mine'})})
            async with kernel.host.units(scope_of(owner)) as uow:
                assert await end_self_test_task(uow, named, report) is False
            assert (await _job_and_task(kernel, settings, wid, nth=0))[1]['state'] == 'open'
            for reason in ('superseded', 'cancelled'):
                report = SimpleNamespace(phase='incomplete', report={'incomplete_reason': reason})
                async with kernel.host.units(scope_of(owner)) as uow:
                    assert await end_self_test_task(uow, job.claim, report) is (reason == 'superseded')
                _, stopped = await _job_and_task(kernel, settings, wid, nth=0)
                assert (stopped['state'], stopped['waiting_reason']) == ('stopped', 'cancelled')
    run_async(scenario())
