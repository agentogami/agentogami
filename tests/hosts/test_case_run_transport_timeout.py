"""P25 (live gate 11, d-faq on 8de8ae4e): one case run's model stream timed out mid-body and the whole self-test ended.

The target's stream opened, sent 188 tokens and then stalled until the client's 600 s read timeout: "worker: run ...: its
task at generation 1 ended with ReadTimeout". The gateway then retried a request only before its stream opened (a retry
after the first event would repeat what was streamed: Hermes chat_completion_helpers.py:_handle_stream_error, "Streaming
failed after partial delivery, not retrying"), so the run failed. Its cut request keeps its whole bound held, and
TaskStarter admitted nothing past a held cost:
the next case start ended the job incomplete / cap_reached with every other case "scheduled case has no result", review
was blocked with "The test run did not finish", and the brain read improvement_step turn after turn.

Now the transport failure says nothing about the agent: the case runs once more in a fresh session and world (the first
attempt is `invalid` with that reason, the driver's existing rerun); an evaluation case start counts a terminal run's held
cost at its whole bound instead of refusing; and a case whose rerun fails the same way stays incomplete with its named
reason while the rest of the evaluation completes. The status line states it as a fact.

P42 / adds the gateway's own retry of a stream cut after it opened (gateway/model.py, step 5 of the stream path),
under the case run's allowance: it admits a second attempt beside the cut one's hold (`ADMITTED` = 2 requests) and
refuses a third with `LimitReached`, which the gateway turns back into the cut's own `ReadTimeout`, so a case run whose
model stalls twice still fails with the transport error this module reruns. A case run whose model stalls once is
rescued by the gateway and graded once (`test_a_case_whose_model_stream_stalls_once_is_retried_by_the_gateway_...`).

The provider is the only fake (CensusTransport); zero live model calls.
"""
import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client, _headers, _who  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import AT_LIST, _driver_fixture, _index, _journal, _target, brain_api_db  # noqa: F401  (fixture)
from test_quality_recovery import _hook, _pass, _report
from test_quality_starter import _published
from agentogami.capabilities.quality.triggers import PART_GRADED
from agentogami.hosts.quality_evidence import TRANSPORT_INCOMPLETE, TRANSPORT_RETRY
from agentogami.testing.census.models import Cut, Text
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded mechanics (as test_quality_recovery): 's deployment judge is switched off here."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


OTHER = {**CASE, 'input': 'Is the second question answered?', 'expected': {'answer': 'Done'},
         'provenance': 'offline upload 2'}


ADMITTED = 2
"""How many model requests one case run's allowance admits (P42): the first, and a retry beside the cut
attempt's hold; the brake refuses a third (`settled + held < allowance`)."""


def _stalls(times):
    """The status question's stream stalls after its first delta `times` times (ReadTimeout), then answers."""
    seen = {'n': 0}

    async def reply():
        seen['n'] += 1
        return Cut('Ready', after_deltas=1, read_timeout=True) if seen['n'] <= times else Text('Ready')
    return seen, reply


async def _scenario(api, kernel, wid, target):
    job = await _published(api, kernel, wid)
    async with httpx.AsyncClient(transport=target) as http:
        hook = _hook(kernel, http)
        for _ in range(3):
            assert await _pass(hook) == []
    report = await _report(kernel, job)
    assert report is not None, 'the evaluation completed'
    attempts = [item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, CASE)]
    return job, report, attempts


@pytest.mark.postgres
def test_a_case_whose_model_stream_stalls_once_is_retried_by_the_gateway_and_graded_once(
        brain_api_db, brain_client, tmp_path):
    """P42 / one stall after the first delta is retried inside the gateway (a second request, admitted beside the
    cut one's hold), so the case run completes and is graded once, with no case rerun; the cut request's unknown cost
    stays held and counted."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={}, **AT_LIST)
    seen, stalls = _stalls(1)
    target = _target({'What is the status?': stalls})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            assert [(item.claim.retry, item.grade.result) for item in attempts] == [(0, 'passed')]
            assert attempts[0].usage.held.amount > 0, "the cut request's unknown cost stays held and counted"
            cases = {item['id']: item for item in report.report['cases']}
            assert set(cases) == set(job.claim.schedule)
            assert report.report.get('incomplete_reason') is None
            assert seen['n'] == 2
    run_async(scenario())


@pytest.mark.postgres
def test_a_case_whose_model_stream_times_out_runs_once_more_and_the_evaluation_completes(
        brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={}, **AT_LIST)
    seen, stalls = _stalls(ADMITTED)  # every request the first run's allowance admits stalls: the gateway's retry too
    target = _target({'What is the status?': stalls})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            # the timed-out attempt reruns once, in a fresh session, and the rerun is graded on its own answer
            assert [(item.claim.retry, item.grade.result) for item in attempts] == [(0, 'invalid'), (1, 'passed')]
            assert attempts[0].grade.evidence == (TRANSPORT_RETRY.format('ReadTimeout'),)
            assert attempts[0].claim.session_id != attempts[1].claim.session_id
            assert attempts[0].usage.held.amount > 0, "the cut request's unknown cost stays held and counted"
            # every other case ran: nothing is "scheduled case has no result", and nothing ended the job early
            cases = {item['id']: item for item in report.report['cases']}
            assert set(cases) == set(job.claim.schedule)
            assert not [item for item in cases.values() if item['evidence'] == ['scheduled case has no result']]
            assert report.report.get('incomplete_reason') is None
            assert cases[job.claim.schedule[_index(job, OTHER)]]['result'] == 'passed'
            assert report.report['usage']['held']['amount'] == attempts[0].usage.held.amount
            assert seen['n'] == ADMITTED + 1
    run_async(scenario())


@pytest.mark.postgres
def test_a_case_whose_rerun_times_out_again_is_incomplete_by_name_and_the_status_line_says_so(
        brain_api_db, brain_client, tmp_path):
    from agentogami.hosts.brain import _latest_evaluation
    from brain.phases import _evaluation_fact
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={}, **AT_LIST)
    seen, stalls = _stalls(2 * ADMITTED)  # the rerun's allowance admits two requests too, and both stall
    target = _target({'What is the status?': stalls})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            assert [(item.claim.retry, item.grade.result) for item in attempts] == [(0, 'invalid'), (1, 'indeterminate')]
            last = attempts[1].grade
            assert last.incomplete and last.evidence == (TRANSPORT_INCOMPLETE.format('ReadTimeout'),)
            # just that case: the rest of the evaluation completed and was graded
            cases = {item['id']: item for item in report.report['cases']}
            assert not [item for item in cases.values() if item['evidence'] == ['scheduled case has no result']]
            assert cases[job.claim.schedule[_index(job, OTHER)]]['result'] == 'passed'
            assert report.phase == 'incomplete' and report.report.get('incomplete_reason') is None
            assert report.report['totals']['incomplete'] == 1
            # the status line: the case, its named reason, and that eval_run tests it again (facts, no order)
            facts = await _latest_evaluation(kernel, products, _who(config.client_id), wid)
            assert facts['transport_incomplete'] == 1, facts
            line = _evaluation_fact(facts)
            assert ('"What is the status?": ' + TRANSPORT_INCOMPLETE.format('ReadTimeout')) in line, line
            # P32: it finished, with one case that has no result; the buckets add up, and the cost left is read from the
            # build's one self-test cap (the task's spend limit) less what its evaluations spent
            totals = facts['totals']
            assert (totals['passed'], totals['no_result']) == (1, 1) and totals['of'] == len(cases), facts
            assert sum(value for key, value in totals.items() if key != 'of') == totals['of'], 'disjoint buckets'
            assert '; asked: ' in line and ' finished; 1 of 1 graded tests passed, 0 failed, ' in line and (' (1 had no result because the model request failed in transport twice).') in line, line
            # The Tests page after it: this version WAS tested on the current questions, so it never says otherwise nor offers the
            # first test; a report with a question left ungraded is only no full result to improve from
            state = await api.get(f'/api/workspaces/{wid}/improvement', headers=_headers())
            assert state.status_code == 200, state.text
            assert state.json()['improve'] == {'action': 'nothing', 'reason': PART_GRADED}, state.json()
            spent = sum(report.report['usage'][part]['amount'] for part in ('settled', 'held'))
            assert facts['cost']['of'] > spent and facts['cost']['left'] == facts['cost']['of'] - spent, (facts, spent)
            assert 'Self-test cost left $' in line and line.endswith(' It cannot pass until a new self-test decides every '
                'case; the client can run it again from the Test report in Talk.'), line
            assert seen['n'] == 2 * ADMITTED
    run_async(scenario())


@pytest.mark.postgres
def test_a_case_run_that_fails_for_another_reason_runs_once_more_and_a_second_failure_stays_undecided(
        brain_api_db, brain_client, tmp_path):
    """P79 / P90 (was: only a transport failure reruns the case): a provider that refuses the request (400, the gateway's Fatal:
    never retried by the gateway) fails the run; the case runs once more like a transport failure, and a second failure
    leaves it undecided, graded from its evidence (tests/hosts/test_case_run_failure_rerun.py has the rules)."""
    from agentogami.testing.census.models import Error
    from test_quality_turns import _runs
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={})

    async def refused():
        return Error(status=400, message='scripted refusal', code='invalid_request_error')
    target = _target({'What is the status?': refused})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            assert [(item.claim.retry, item.grade.result) for item in attempts] == [(0, 'invalid'), (1, 'indeterminate')]
            assert attempts[0].grade.evidence == ('its run failed (Fatal); the case runs once more',)
            assert attempts[1].grade.evidence == ('its run failed twice (Fatal); the case is incomplete',)
            for attempt in attempts:
                assert (await _runs(kernel, [attempt.run_id]))[attempt.run_id]['status'] == 'failed'
            cases = {item['id']: item for item in report.report['cases']}
            assert cases[job.claim.schedule[_index(job, OTHER)]]['result'] == 'passed'
    run_async(scenario())
