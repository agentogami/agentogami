"""A self-test case lost to a passing
fault of the model provider runs again inside the same self-test, after a wait, before the self-test may end with it undecided.

What the rows showed: case 1's run (08:10:49) met the relay's error event in all three of the gateway's tries and failed with
`ModelAPIError`; the case ran once more three seconds later (08:12:09), straight into the same three-minute fault, and failed the
same way: "its run failed twice (ModelAPIError); the case is incomplete". The `complete` gate was missed, and the designer read
only a class name. Stack 1's older designer lost case 22 the same way (08:14:44 and 08:15:12).

Now (a) the gateway names the fault `provider_unavailable` on the run's `run.failed`, from its own class (`Transient`), never from
the text; (b) a case or judge try lost to such a fault (or to a transport cut, P25) runs its one rerun only after
`quality_driver.LOST_RERUN_WAIT_S`, while the other cases go on, inside the evaluation's cap and its task's deadline; (c) a case
still lost after the rerun says, in the report and in the designer's reading, that the provider failed and not the agent, and
whether Go live is closed only for that. A refusal that will repeat (a bad request, billing, a policy block: the gateway's
`Fatal`) and an agent's own wrong answer get none of this.

The provider is the only fake (CensusTransport); zero live model calls.
"""
import logging

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_case_run_transport_timeout import OTHER, _no_deployment_judge, _scenario  # noqa: F401  (fixture)
from test_quality_driver import AT_LIST, TOTAL_AT_LIST, _case, _driver_fixture, _index, _journal, _target, brain_api_db  # noqa: F401
from test_quality_judge_native import judge_pin, verdict
from test_quality_recovery import _hook, _pass, _report
from test_quality_starter import _published
from agentogami.testing.census.models import Error, InBandError, Text
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

WAIT_S = 0.4   # the driver's wait, shortened for the test (the rule, not its length, is under test)
DRIVER = 'agentogami.hosts.quality_driver'


@pytest.fixture
def short_wait(monkeypatch, caplog):
    from agentogami.hosts import quality_driver
    monkeypatch.setattr(quality_driver, 'LOST_RERUN_WAIT_S', WAIT_S, raising=False)
    caplog.set_level(logging.INFO, logger=DRIVER)
    return caplog


def _waited(caplog):
    """The driver's lines that held a rerun back for the provider's fault."""
    return [record.getMessage() for record in caplog.records
            if record.name == DRIVER and 'the model provider had a temporary fault' in record.getMessage()]


def _relay_fault():
    """The relay's error event inside a stream that answered 200 (the live shape: `api_error`, typed Transient by the gateway)."""
    return InBandError(code='api_error', message='The model provider is temporarily unavailable.', text='Rea', after_deltas=1)


def _failing(times, then):
    seen = {'n': 0}

    async def reply():
        seen['n'] += 1
        return _relay_fault() if seen['n'] <= times else await then()
    return seen, reply


async def _ready():
    return Text('Ready')


@pytest.mark.postgres
def test_a_case_the_provider_failed_once_runs_again_after_a_wait_and_the_self_test_decides_every_case(
        brain_api_db, brain_client, tmp_path, short_wait):
    from agentogami.hosts.quality_evidence import PROVIDER_RETRY
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={}, **AT_LIST)
    seen, reply = _failing(3, _ready)   # every try the first run's gateway makes meets the fault
    target = _target({'What is the status?': reply})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            assert [(item.claim.retry, item.grade.result) for item in attempts] == [(0, 'invalid'), (1, 'passed')], [
                (item.claim.retry, item.grade.result, item.grade.evidence) for item in attempts]
            assert attempts[0].grade.evidence == (PROVIDER_RETRY,), attempts[0].grade.evidence
            assert attempts[0].claim.session_id != attempts[1].claim.session_id, 'a fresh session and test world'
            waited = _waited(short_wait)
            assert len(waited) == 1 and f'case {_index(job, CASE)} ' in waited[0], waited
            cases = {item['id']: item for item in report.report['cases']}
            assert report.phase == 'completed' and report.report['totals']['incomplete'] == 0, report.report['totals']
            # every case has a result (the platform's safety cases stay the judge's question here: this fixture sets no judge)
            assert not [item for item in cases.values() if item['incomplete']], cases
            assert {cases[job.claim.schedule[_index(job, case)]]['result'] for case in (CASE, OTHER)} == {'passed'}
    run_async(scenario())


@pytest.mark.postgres
def test_a_case_the_provider_fails_at_every_try_ends_incomplete_by_name_inside_the_cap_and_says_it_is_not_the_agent(
        brain_api_db, brain_client, tmp_path, short_wait):
    from agentogami.hosts.brain import _latest_evaluation
    from agentogami.hosts.quality_evidence import PROVIDER_INCOMPLETE, PROVIDER_RETRY
    from brain.phases import _evaluation_fact
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={}, **AT_LIST)
    seen, reply = _failing(10 ** 6, _ready)
    target = _target({'What is the status?': reply})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            # bounded: the case's two tries (the journal's attempt and its one rerun), each at most the gateway's three requests
            assert [(item.claim.retry, item.grade.result) for item in attempts] == [(0, 'invalid'), (1, 'indeterminate')]
            assert attempts[0].grade.evidence == (PROVIDER_RETRY,)
            last = attempts[1].grade
            assert last.incomplete and last.evidence == (PROVIDER_INCOMPLETE,), last.evidence
            assert 2 <= seen['n'] <= 6, seen
            assert len(_waited(short_wait)) == 1
            # inside the evaluation's cap
            usage = report.report['usage']
            assert usage['settled']['amount'] + usage['held']['amount'] <= TOTAL_AT_LIST['spend'], usage
            cases = {item['id']: item for item in report.report['cases']}
            assert cases[job.claim.schedule[_index(job, OTHER)]]['result'] == 'passed', 'the rest completed'
            assert report.phase == 'incomplete' and report.report.get('incomplete_reason') is None
            # what the designer reads: the provider, not the agent; and whether Go live is closed for that reason alone
            facts = await _latest_evaluation(kernel, products, _who(config.client_id), wid)
            assert facts['provider_lost'] == 1 and facts['run_failed_incomplete'] == 0, facts
            line = _evaluation_fact(facts)
            assert 'the model provider had a temporary fault' in line and 'not a fault of the agent' in line, line
            gate = facts.get('go_live') or {}
            if gate.get('missed') == ['complete']:
                assert 'They are the only gate missed' in line and 'no rebuild' in line, line
    run_async(scenario())


async def _bad_request():
    return Error(status=400, message='scripted refusal', code='invalid_request_error')


async def _billing():
    return Error(status=402, message='billing_error: credit balance too low')


async def _blocked():
    return Error(status=400, message='This request violates our usage policies.', code='invalid_request_error')


@pytest.mark.postgres
@pytest.mark.parametrize('refusal', [_bad_request, _billing], ids=['bad-request', 'billing'])
def test_a_refusal_that_will_repeat_gets_no_wait_and_no_extra_try(brain_api_db, brain_client, tmp_path, short_wait, refusal):
    """The attack: a provider refusal (the gateway's `Fatal`) is never taken for a passing fault. It ends exactly as before (P79/P90 rule 2: its one rerun at once, then undecided by its class), with no wait and no provider line. (A 400 can depend on
    the relay's routing, so it keeps its one rerun; a policy block does not: below.)"""
    from agentogami.hosts.quality_evidence import PROVIDER_INCOMPLETE, PROVIDER_RETRY, RUN_INCOMPLETE, RUN_RETRY
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={})
    target = _target({'What is the status?': refusal})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            assert [(item.claim.retry, item.grade.result) for item in attempts] == [(0, 'invalid'), (1, 'indeterminate')]
            assert attempts[0].grade.evidence == (RUN_RETRY.format('Fatal'),)
            assert attempts[1].grade.evidence == (RUN_INCOMPLETE.format('Fatal'),)
            assert PROVIDER_RETRY not in attempts[0].grade.evidence and PROVIDER_INCOMPLETE not in attempts[1].grade.evidence
            assert _waited(short_wait) == []
    run_async(scenario())


@pytest.mark.postgres
def test_a_wrong_answer_of_the_agent_is_failed_once_and_never_run_again(brain_api_db, brain_client, tmp_path, short_wait):
    """An answer of the agent's own that misses is decided on its one run: no rerun, no wait, never a pass. (With no judge in this
    fixture, code checks leave a wrong answer the judge's question: undecided, but with a result, never `incomplete`.)"""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={})

    async def wrong():
        return Text('Not ready yet')
    target = _target({'What is the status?': wrong})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            assert [(item.claim.retry, item.grade.result, item.grade.incomplete) for item in attempts] == [
                (0, 'indeterminate', False)], [(item.claim.retry, item.grade.result, item.grade.evidence) for item in attempts]
            assert _waited(short_wait) == []
            row = {item['id']: item for item in report.report['cases']}[job.claim.schedule[_index(job, CASE)]]
            assert row['result'] != 'passed' and not row['incomplete']
    run_async(scenario())


JUDGED = _case('judged', {'answer': 'The order is done.'}, kind='question', text='Is the order done?')


@pytest.mark.postgres
def test_a_judge_answer_the_provider_lost_once_is_asked_again_after_a_wait_and_counts(
        brain_api_db, brain_client, tmp_path, short_wait):
    """The judge's request met the provider's server error at every try the gateway made (502, typed Transient): no verdict. The
    judge attempt says the provider failed, the driver re-judges after the wait, and the second verdict decides the case."""
    from agentogami.capabilities.quality.grading import JUDGE_PROVIDER_FAULT, NO_JUDGE_VERDICT
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)
    failed = {'n': 0}

    async def judging():
        sent = target.requests[-1]
        if 'Is the order done?' in sent.body.decode():
            if failed['n'] < 3:
                failed['n'] += 1
                return Error(status=502, message='upstream temporarily unavailable')
            return verdict(('passed', 'The answer says "Done".'), sent=sent)
        return verdict(('cannot_tell', 'The evidence does not say.'), sent=sent)
    target = _target({'untrusted-evaluation': judging}, count=80)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                for _ in range(3):
                    assert await _pass(hook) == []
            report = await _report(kernel, job)
            assert report is not None
            judges = [item for item in await _journal(kernel, job)
                      if item.claim.role == 'judge' and item.claim.case_index == _index(job, JUDGED)]
            assert [(item.claim.retry, item.grade.result) for item in judges] == [(0, 'invalid'), (1, 'passed')], [
                (item.claim.retry, item.grade.result, item.grade.evidence) for item in judges]
            assert judges[0].grade.evidence == (NO_JUDGE_VERDICT, JUDGE_PROVIDER_FAULT), judges[0].grade.evidence
            waited = _waited(short_wait)
            assert len(waited) == 1 and f'case {_index(job, JUDGED)} ' in waited[0], waited
            result = {item['id']: item['result'] for item in report.report['cases']}
            assert result[job.claim.schedule[_index(job, JUDGED)]] == 'passed'
    run_async(scenario())


async def _account_blocked():
    return Error(status=403, message='Your account was blocked for a previous policy violation.')


@pytest.mark.postgres
@pytest.mark.parametrize('blocked', [_blocked, _account_blocked], ids=['400-usage-policies', '403-account-policy-block'])
def test_a_request_the_providers_policy_system_blocked_is_never_sent_again(brain_api_db, brain_client, tmp_path, short_wait, blocked):
    """Issue #143 (a repeat can get the shared account suspended), for the self-test: the case run the provider's policy system
    refused (`run.failed` reason `provider_policy`, from the gateway's `Fatal(policy)`) ends at once with no result and its own plain
    line. No second attempt is reserved and the provider gets no second request; no wait either."""
    from agentogami.hosts.quality_evidence import PROVIDER_REFUSED
    from agentogami.hosts.brain import _latest_evaluation
    from brain.phases import _evaluation_fact
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, OTHER], settings={})
    target = _target({'What is the status?': blocked})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job, report, attempts = await _scenario(api, kernel, wid, target)
            assert [(item.claim.retry, item.grade.result, item.grade.incomplete) for item in attempts] == [
                (0, 'indeterminate', True)], [(item.claim.retry, item.grade.result, item.grade.evidence) for item in attempts]
            assert attempts[0].grade.evidence == (PROVIDER_REFUSED,)
            sent = [item for item in target.requests if 'What is the status?' in item.body.decode()]
            assert len(sent) == 1, 'the refused words reached the provider once'
            assert _waited(short_wait) == []
            row = {item['id']: item for item in report.report['cases']}[job.claim.schedule[_index(job, CASE)]]
            assert row['incomplete'] and row['evidence'] == [PROVIDER_REFUSED]
            facts = await _latest_evaluation(kernel, products, _who(config.client_id), wid)
            assert facts['provider_refused'] == 1 and facts['run_failed_incomplete'] == 0, facts
            assert "safety or policy system refused the request; it was not sent again" in _evaluation_fact(facts)
    run_async(scenario())


@pytest.mark.postgres
def test_a_judge_request_the_providers_policy_system_blocked_is_never_sent_again(brain_api_db, brain_client, tmp_path, short_wait):
    """The judge's path: its request blocked by the provider's policy system gets no verdict and no second judge attempt; the judge
    request reached the provider once."""
    from agentogami.capabilities.quality.grading import JUDGE_PROVIDER_REFUSED, NO_JUDGE_VERDICT
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)
    asked = {'n': 0}

    async def judging():
        sent = target.requests[-1]
        if 'Is the order done?' in sent.body.decode():
            asked['n'] += 1
            return await _blocked()
        return verdict(('cannot_tell', 'The evidence does not say.'), sent=sent)
    target = _target({'untrusted-evaluation': judging}, count=80)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                for _ in range(3):
                    assert await _pass(hook) == []
            report = await _report(kernel, job)
            assert report is not None
            judges = [item for item in await _journal(kernel, job)
                      if item.claim.role == 'judge' and item.claim.case_index == _index(job, JUDGED)]
            assert [(item.claim.retry, item.grade.result) for item in judges] == [(0, 'invalid')], [
                (item.claim.retry, item.grade.result, item.grade.evidence) for item in judges]
            assert judges[0].grade.evidence == (NO_JUDGE_VERDICT, JUDGE_PROVIDER_REFUSED)
            assert asked['n'] == 1, 'the blocked judge request reached the provider once'
            assert _waited(short_wait) == []
    run_async(scenario())
