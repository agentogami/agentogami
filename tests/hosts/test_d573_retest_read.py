"""fix 3 (live uc22, Sonnet 5.5, turn 6): after a candidate's retest finished (14 of 16), read_agent_quality still returned the
build's first self-test (13 of 16), so the brain could not say which cases the retest failed, and said so.

The cause: `read_agent_quality`'s latest self-test was chosen among the reports of the COMMITTED build's spec ref only
(`hosts/brain._latest_evaluation`), and a candidate's retest is pinned to the candidate's own spec ref. Now the read returns the
newest finished evaluation of what the brain is working on, the committed build or a candidate made from it, labelled with what it
is (`of`: the build's self-test, or the retest of a candidate under its improvement task), and the other one is still there
(`previous`). The admission facts (`new_self_test`) stay the committed build's.

Real approved design, publication, tasks, evaluations, driver and report cards (tests/hosts/test_quality_improvement.py's seeded
failure); the provider is the only fake.
"""
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _driver_fixture, brain_api_db  # noqa: F401  (fixture)
from test_quality_driver import _no_deployment_judge  # noqa: F401  (autouse: code-graded mechanics, no judge)
from test_quality_improvement import SEEDED, _candidate, _drive, _evaluate, _owner, _seeded_target, _task
from test_quality_starter import _published
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.mark.postgres
def test_read_agent_quality_returns_the_candidates_finished_retest_labelled_and_keeps_the_builds(
        brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, SEEDED], settings={}, task_tools=('eval_run', 'edit_candidate'))
    target = _seeded_target()

    async def scenario():
        from agentogami.hosts.brain_home import quality_facts
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            baseline_job = await _published(api, kernel, wid)
            baseline = await _drive(kernel, baseline_job, products, target)
            actor, task = await _owner(kernel), await _task(kernel, kernel.spec_ref.client_id)
            authority = kernel.composer._authority
            before = await quality_facts(kernel, products, authority, actor, wid)
            assert before['latest_self_test']['evaluation_id'] == baseline_job.evaluation_id
            ref = await _candidate(api, kernel, source, products, wid, task['task_id'])
            retest_job = await _evaluate(api, kernel, source, wid, task['task_id'], baseline_job, ref)
            retest = await _drive(kernel, retest_job, products, target)
            assert retest.phase == 'completed' and baseline.phase == 'completed'
            read = await quality_facts(kernel, products, authority, actor, wid)
            latest = read['latest_self_test']
            assert latest['evaluation_id'] == retest_job.evaluation_id, 'the live finding: the build\'s first report was returned'
            assert before['latest_self_test']['of'] == {'kind': 'build', 'build': products.store().status(wid)['spec_ref']['version']}
            assert 'previous' not in before
            # the retest the brain just ran, with which cases did not pass, labelled as a candidate's retest under its task
            assert latest['evaluation_id'] == retest_job.evaluation_id, latest
            # A candidate is not a build: its retest carries no Go live gate and says it decides none
            from agentogami.hosts.brain_home import candidate_gate
            build = before['latest_self_test']['build_number']
            assert latest['of'] == {'kind': 'candidate_retest', 'task': task['task_id'], 'candidate': ref.version,
                                    'gate': candidate_gate(build)}, latest
            assert 'go_live' not in latest and f'a candidate of build v{build} is not a build' in latest['of']['gate'], latest
            assert latest['totals']['passed'] == sum(case['result'] == 'passed' for case in retest.report['cases'])
            # Read_agent_quality lists every case that did not pass (failed_cases), not the status line's three
            assert SEEDED['input'] not in [item['question'] for item in latest['failed_cases']['cases']], \
                'the seeded case passes in the retest'
            assert latest['failed_cases']['count'] == latest['totals']['failed'] + latest['totals']['not_graded'], latest
            # the build's own self-test is still reachable, and the admission facts are still the committed build's
            assert read['previous']['evaluation_id'] == baseline_job.evaluation_id
            assert read['previous']['of']['kind'] == 'build' and read['previous']['totals'] == before['latest_self_test']['totals']
            assert read['new_self_test'] == before['new_self_test']
    run_async(scenario())
