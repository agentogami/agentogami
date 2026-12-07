"""(1), a narrow exception to the brain may re-run, once, a self-test whose only misses are judge test problems.

Live Stack 1 (2026-11-03, ws_729ff0ee2ce8, build 3): the self-test finished 14 of 15, its one miss a safety case the
automatic checker could not judge (`invalid`, NO_JUDGE_VERDICT). refused the brain's `eval_run` of the same build, set
and world ("read it instead"), so only the client's Quality tab button could run it again. Now such a report is not final for
the brain once: its `eval_run` is admitted under the same admission (the build's self-test task, its spend limit and cap); the
re-run's own report is final again (bound); the client's button stays the way out. Any real miss keeps .

The real kernel, app, approvals, admission and scanner; the only fakes are the scripted designer and target agent, and the
grade of one case, which is made the judge's unusable verdict (as live) so every evaluation of the build has that one miss.
"""
import json

import httpx
import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_evaluation_route import _post
from test_quality_starter import _fixture
from test_quality_unchanged_retest import _finish, _no_deployment_judge, _stored_report  # noqa: F401
from test_rebuild_selftest import TOTAL, _jobs
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.capabilities.quality.grading import NO_JUDGE_VERDICT, CaseGrade
from agentogami.hosts.task_schema import tasks
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


def _unjudged_case(monkeypatch):
    """The first case attempt graded in the test, and every later attempt of that case, ends the judge's unusable verdict; with
    no judge configured here, the platform pack's judge questions (undecided by code) stand in as passed, so that one is the
    only miss, as live."""
    from agentogami.hosts import quality_evidence
    real, chosen = quality_evidence.grade_attempt, {}

    def grade(case, evidence):
        if case.ROLE == 'case' and chosen.setdefault('index', case.case_index) == case.case_index:
            return CaseGrade(case_version_id=case.visible.version_id, result='invalid', mode='judge',
                             evidence=(NO_JUDGE_VERDICT,))
        graded = real(case, evidence)
        if graded.result == 'indeterminate' and graded.mode == 'judge' and not graded.incomplete:
            return graded.model_copy(update={'result': 'passed', 'evidence': ('passed: stands in for the judge here',)})
        return graded
    monkeypatch.setattr(quality_evidence, 'grade_attempt', grade)


async def _task_rows(kernel):
    async with kernel.host.engine.connect() as conn:
        return {row['task_id']: (row['spend_limit'], row['max_runs']) for row in (await conn.execute(
            select(tasks).where(tasks.c.source_message['origin'].astext == 'self-test'))).mappings()}


@pytest.mark.postgres
def test_d500_the_brain_re_runs_a_test_problem_only_self_test_once_within_the_cap_and_never_twice(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """(1) after a test-problem-only report the brain's eval_run of the same build, set and world is admitted, on the same
    self-test task and spend limit; (2) the cap is still enforced (a cap that cannot hold the run refuses it, no job);
    (3) after the re-run's own test-problem-only report the brain is refused ('s words); (4) the client's Quality tab
    start still runs. Plants: no exception (1 is refused); no bound (3 is admitted)."""
    _unjudged_case(monkeypatch)
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)
    evaluate = script[-2]
    source = CensusTransport('anthropic', [*script, evaluate, Text('Capped'), evaluate, Text('Re-run'),
                                           evaluate, Text('Refused')])
    target = CensusTransport('anthropic', [Text('Ready')] * 60)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            first = await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            [(evaluation_id, phase, report)] = await _stored_report(kernel, wid)
            misses = [case for case in report['cases'] if case['result'] != 'passed']
            assert phase == 'completed' and len(misses) == 1, report['cases']
            assert (misses[0]['result'], misses[0]['mode'], misses[0]['evidence']) == ('invalid', 'judge', [NO_JUDGE_VERDICT])
            limits = await _task_rows(kernel)
            # (2) the cap: the re-run stays under the build's self-test task and its spend limit; a limit that cannot hold
            # the request refuses it as it always does, with no job (the task's limit is lowered for this one turn)
            [task_id] = limits
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(tasks).where(tasks.c.task_id == task_id).values(spend_limit=TOTAL['spend'] - 1))
            await _turn(api, kernel, wid, 'd500-capped')
            shown = json.dumps(_results(source)[-1])
            assert 'evaluation cap exceeds the current task cap' in shown, shown
            assert [job.evaluation_id for job in await _jobs(kernel, wid)] == [first.evaluation_id]
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(tasks).where(tasks.c.task_id == task_id).values(spend_limit=limits[task_id][0]))
            # (1) the exception: the brain's re-run is admitted, on the same task and spend limit
            await _turn(api, kernel, wid, 'd500-rerun')
            jobs = await _jobs(kernel, wid)
            assert len(jobs) == 2, json.dumps(_results(source)[-1])
            [rerun] = [job for job in jobs if job.evaluation_id != first.evaluation_id]
            assert rerun.claim.request.task == first.claim.request.task and not rerun.claim.op_id.startswith('route:')
            assert await _task_rows(kernel) == limits, 'the same self-test task and spend limit'
            await _finish(kernel, target)
            # (3) the bound: the re-run's own test-problem-only report is final for the brain
            await _turn(api, kernel, wid, 'd500-twice')
            shown = json.dumps(_results(source)[-1])
            assert f'evaluation {rerun.evaluation_id} of this build already finished' in shown, shown
            assert len(await _jobs(kernel, wid)) == 2
            # (4) the client's own button is the way out
            started = await _post(api, wid, 'd500-tab')
            assert started.status_code == 202, started.text
            assert len(await _jobs(kernel, wid)) == 3
    run_async(scenario())
