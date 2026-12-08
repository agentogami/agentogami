"""Live Stack 1 (2026-11-03, ws_729ff0ee2ce8, build 3): the client's re-run of a finished self-test ended `cancelled` with no case run.

The build's self-test task is one per build approval (hosts/self_test_task.py) and its scope snapshot kept the deadline of the FIRST
run that admitted a self-test (run_54865f04: 12:18:40 plus its hour, 13:18:40). Self-test a91b8730 completed 14 of 15 (one safety
case `invalid`) and ended the task `done`. The client's re-run through the Quality route (evaluation ea86595f, admitted by
run_4853dcad at 16:55:09) reopened the task, but its deadline had passed, so the scanner closed the job at once
(`quality_starter.evaluation_closed`) as `cancelled`: 0 of 15 run, report at 16:55:13, and the task `stopped`, never reopened.

Now the reopen gives the task the admitting run's window (`self_test_task._with_later_deadline`), keeping its spend limit and run
count. The real kernel, app, approvals, route and scanner; the only fakes are the scripted designer and target agent.
"""
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_evaluation_route import _no_deployment_judge, _post, _published  # noqa: F401
from test_quality_starter import _fixture
from test_rebuild_selftest import _jobs, _report
from test_selftest_evicted import _script
from agentogami.capabilities.quality import evaluation_rows
from agentogami.contracts import RunScope
from agentogami.kernel.policy import scope_of
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


async def _drive(kernel, target):
    hook = kernel.runtime._evaluation_scan
    async with httpx.AsyncClient(transport=target) as http:
        hook.http_client = http
        for _ in range(3):
            await hook.scan()
            assert [item for item in await hook.idle() if item is not None] == []
            assert not hook._failures, hook._reasons


async def _job(kernel, wid, evaluation_id):
    return next(job for job in await _jobs(kernel, wid) if job.evaluation_id == evaluation_id)


async def _task(kernel, task_id):
    from agentogami.hosts.task_schema import tasks
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tasks).where(tasks.c.task_id == task_id))).mappings().one()


@pytest.mark.postgres
def test_a_route_re_run_of_a_build_whose_self_test_ended_done_runs_every_case_after_the_first_window(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The first self-test completes with one case `invalid` (the live 14 of 15) and ends its task `done`; its first run's window
    then passes (the task deadline is moved into the past, as 3.6 hours did live). The client's re-run through the route runs
    every case and completes, the task is reopened with the admitting run's deadline and ends `done` again, and its spend limit
    and run count are unchanged. Plant: the reopen without the new deadline (the re-run ends `incomplete`, `cancelled`, with no
    attempt, and the task `stopped`)."""
    from agentogami.hosts import quality_evidence
    from agentogami.hosts.task_schema import tasks
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], Text('Looked')])
    target = CensusTransport('anthropic', [Text('Ready')] * 80)
    first_case = {}
    real_grade = quality_evidence.grade_attempt

    def one_invalid(case, evidence):
        """The first evaluation's first case attempt is a test problem (`invalid`, twice: its rerun too), as live."""
        if first_case.get('evaluation') == case.job.evaluation_id and case.case_index == first_case.setdefault(
                'index', case.case_index) and case.ROLE == 'case':
            return case._invalid('the automatic checker could not judge this answer (no valid verdict); run the self-test again')
        return real_grade(case, evidence)
    monkeypatch.setattr(quality_evidence, 'grade_attempt', one_invalid)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'rerun')
            first = await _post(api, wid, 'first')
            assert first.status_code == 202, first.text
            first_case['evaluation'] = first.json()['evaluation_id']
            await _drive(kernel, target)
            job = await _job(kernel, wid, first_case['evaluation'])
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed', report
            assert report.report['totals']['invalid'] == 1, report.report['totals']
            task = await _task(kernel, job.claim.request.task)
            assert task['state'] == 'done', task['state']
            # the first run's window passes before the client presses the button again
            expired = RunScope.model_validate(task['scope_snapshot']).deadline - timedelta(days=1)
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(tasks).where(tasks.c.task_id == task['task_id']).values(
                    scope_snapshot={**task['scope_snapshot'], 'deadline': expired.isoformat().replace('+00:00', 'Z')}))
            again = await _post(api, wid, 'again')
            assert again.status_code == 202, again.text
            rerun = await _job(kernel, wid, again.json()['evaluation_id'])
            assert rerun.claim.request.task == task['task_id'], 'the same build approval task, reopened'
            reopened = await _task(kernel, task['task_id'])
            async with kernel.host.engine.connect() as conn:
                from agentogami.kernel.state import tables
                admitting = (await conn.execute(select(tables.runs.c.deadline).where(
                    tables.runs.c.run_id == rerun.claim.run_id))).scalar_one()
            assert RunScope.model_validate(reopened['scope_snapshot']).deadline == admitting
            assert (reopened['spend_limit'], reopened['max_runs']) == (task['spend_limit'], task['max_runs'])
            assert {key: value for key, value in reopened['scope_snapshot'].items() if key != 'deadline'} == {
                key: value for key, value in task['scope_snapshot'].items() if key != 'deadline'}
            await _drive(kernel, target)
            report = await _report(kernel, rerun)
            assert report is not None, 'the re-run never reached its report'
            assert (report.phase, report.report.get('incomplete_reason')) == ('completed', None), (
                report.phase, report.report.get('incomplete_reason'))
            async with kernel.host.units(scope_of(await _owner(kernel, settings))) as uow:
                journal = await evaluation_rows.read_attempts(uow.session, rerun.claim.scope, rerun.evaluation_id)
            ran = {item.claim.case_index for item in journal if item.claim.role == 'case' and item.phase == 'finished'}
            assert ran == set(range(len(rerun.claim.schedule))), (sorted(ran), len(rerun.claim.schedule))
            assert report.report['totals']['incomplete'] == 0 and report.report['totals']['of'] == len(rerun.claim.schedule)
            assert (await _task(kernel, task['task_id']))['state'] == 'done'
    run_async(scenario())


async def _owner(kernel, settings):
    return (await kernel._quality_evaluation.authority.current(settings.client_id, 't1', 'u1')).principal
