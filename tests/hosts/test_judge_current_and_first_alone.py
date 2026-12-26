"""The deployment's current judge grades a new self-test, and the first judge request of a self-test goes alone.

What happened on a test copy: "Run the self-test again" on an agent built the day before was graded by the judge its test set
was first pinned with, although the operator had since moved the deployment's judge role to another provider and model; and the
four judge requests in flight together all reached the provider that refused the judge before the stop took hold.

Now (1) a new evaluation is graded by the deployment's judge as the host serves it at admission (`EvaluationClaim.judge`), never by
the set's own pin, the designer's or the client's choice, with no new set, card or build; the report says which judge graded it.
(2) Until one judge attempt has finished without a provider refusal, at most one judge request is in flight; case runs stay
parallel. The deploy file names the judge role `anthropic:claude-sonnet-4-6`; the sets here are pinned to the other model.

The provider is the only fake (CensusTransport); zero live model calls.
"""
import asyncio
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_day_room import ANSWER
from test_quality_driver import CAP, TOTAL, _case, _driver_fixture, _journal, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_native import judge_pin, verdict
from test_quality_starter import _published
from agentogami.capabilities.quality.evaluation import EvaluationRequest
from agentogami.capabilities.quality.grading import JUDGE_STOP
from agentogami.capabilities.quality.reporting import _judged_alike
from agentogami.testing.census.models import CensusTransport, Error, Text
from agentogami.testing.db import run_async

QUESTIONS = [_case(f'q{index}', {'criteria': ['Answers the visitor.']}, kind='question',
                   text=f'Visitor question number {index}?') for index in range(4)]
PINNED, CURRENT = 'claude-opus-4-6', 'claude-sonnet-4-6'   # the set's own pin; the deployment's judge role


def old_pin(client):
    """The set pinned with a judge the deployment no longer names as its judge (still served, so the old pin would still work)."""
    pin = judge_pin(client)
    assert pin['judge']['model'] == PINNED and client.deploy.roles['judge'] == 'anthropic:' + CURRENT
    return pin


class Provider:
    """The target's and the judge's provider. Records the model of each judge request and how many were in flight at once;
    `refuse`: every judge request is refused for access (HTTP 403); `delay`: seconds each judge answer takes."""

    def __init__(self, *, refuse=False, delay=0.0):
        self.refuse, self.delay, self.models, self.now, self.peak = refuse, delay, [], 0, 0

    async def __call__(self, sent):
        body = sent.body.decode()
        if 'untrusted-evaluation' not in body:
            await asyncio.sleep(0.05)
            return Text(ANSWER)
        self.models.append(json.loads(body)['model'])
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(self.delay)
            if self.refuse:
                return Error(status=403, message='Forbidden.')
            return verdict(('passed', f'The answer says "{ANSWER}"'), sent=sent)
        finally:
            self.now -= 1


def _fixture(brain_api_db, tmp_path, brain_client):
    return _driver_fixture(brain_api_db, tmp_path, brain_client, cases=QUESTIONS, settings=old_pin, max_runs=80,
        case_cap={**CAP, 'model_requests': 10, 'tool_calls': 10},
        total={**TOTAL, 'model_requests': 400, 'tool_calls': 400, 'active_time_s': 3600.})


async def _drive(kernel, job, products, provider):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=CensusTransport('anthropic', [provider] * 200)) as http:
        return await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)


def _evaluation(brain_api_db, brain_client, tmp_path, provider, *, before=None):
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    found = {}

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            if before is not None:
                before(kernel)
            job = await _published(api, kernel, wid)
            found.update(job=job, report=await _drive(kernel, job, products, provider), journal=await _journal(kernel, job))
    run_async(scenario())
    return found


@pytest.mark.postgres
def test_a_new_self_test_is_graded_by_the_deployments_current_judge(brain_api_db, brain_client, tmp_path):
    """The set (staged by the designer, naming its judge) is pinned to the old model; the deployment's judge role is another one.
    Every judge request goes to the deployment's judge, none to the set's pin, and the report says which judge graded. Plant: the
    starter grading with the set's own pin (every request names the old model)."""
    provider = Provider()
    found = _evaluation(brain_api_db, brain_client, tmp_path, provider)
    assert provider.models and set(provider.models) == {CURRENT}, provider.models
    assert found['job'].claim.judge is not None and found['job'].claim.judge.model == CURRENT
    judge = found['report'].report['judge']
    assert (judge['provider'], judge['model'], judge['label']) == ('anthropic', CURRENT, 'uncalibrated'), judge
    assert all(item['result'] == 'passed' for item in found['report'].report['cases']
               if item['source'] != 'safety'), [(item['result'], item['evidence'][:1]) for item in found['report'].report['cases']]


@pytest.mark.postgres
def test_a_report_graded_before_keeps_saying_its_judge(brain_api_db, brain_client, tmp_path):
    """An evaluation admitted as before (the host named no judge of its own: a claim stored before this change) is graded by the
    set's pin and its report names that judge; the claim carries no judge field, so it reads and hashes as it did."""
    provider = Provider()

    def as_before(kernel):
        kernel._quality_evaluation.judge = None
    found = _evaluation(brain_api_db, brain_client, tmp_path, provider, before=as_before)
    assert set(provider.models) == {PINNED}, provider.models
    assert found['job'].claim.judge is None and 'judge' not in found['job'].claim.model_dump(mode='json')
    assert found['report'].report['judge']['model'] == PINNED


def test_no_one_chooses_the_judge_through_a_payload():
    """The judge is the deployment's: the evaluation request (the designer's eval_run, the Quality tab, the weekly check) has no
    field for it, and a payload that names one is refused, not ignored."""
    with pytest.raises(ValueError):
        EvaluationRequest.model_validate({'judge': {'provider': 'openai', 'model': 'gpt-5.4', 'configuration_sha256': 'a' * 64}})
    assert 'judge' not in EvaluationRequest.model_fields


def test_two_reports_graded_by_different_judges_are_not_judged_alike():
    a = {'judge': {'provider': 'anthropic', 'model': PINNED, 'configuration_sha256': 'a' * 64}}
    b = {'judge': {'provider': 'anthropic', 'model': CURRENT, 'configuration_sha256': 'b' * 64}}
    assert _judged_alike(a, a) and not _judged_alike(a, b)
    assert not _judged_alike(a, {'judge': {'provider': 'other', 'model': PINNED, 'configuration_sha256': 'c' * 64}})
    # A report stored before names the model only: the model decides
    assert _judged_alike(a, {'judge': {'model': PINNED}}) and not _judged_alike(b, {'judge': {'model': PINNED}})


@pytest.mark.postgres
def test_with_four_slots_a_judge_that_refuses_is_asked_once(brain_api_db, brain_client, tmp_path):
    """Four attempts at once and a judge whose access is refused: exactly one judge request reaches the provider, then the judge
    is over for the evaluation. Plant: the judge steps launched together (four requests reach the provider)."""
    provider = Provider(refuse=True, delay=0.3)
    found = _evaluation(brain_api_db, brain_client, tmp_path, provider)
    assert len(provider.models) == 1, provider.models
    assert found['report'].report['incomplete_reason'] == JUDGE_STOP


@pytest.mark.postgres
def test_with_four_slots_the_other_judges_start_after_the_first_verdict(brain_api_db, brain_client, tmp_path):
    """A judge that answers: the first judge request is alone in flight; after its verdict the judges run in parallel again,
    and every case is graded as before. Plant: no first-alone rule (peak judge requests before the first verdict above one)."""
    provider = Provider(delay=0.3)
    first = {}
    slow = provider.delay

    async def first_slowly():   # the first judge answer takes long enough for the other cases' answers to be ready for theirs
        provider.delay = 4.0 if 'done' not in first else slow
    real = provider.__call__

    async def watched(sent):
        if 'untrusted-evaluation' in sent.body.decode() and 'started' not in first:
            first['started'] = True
            await first_slowly()
            answer = await real(sent)
            provider.delay = slow
            first['peak_before'] = provider.peak
            first['done'] = True
            return answer
        return await real(sent)
    found = _evaluation(brain_api_db, brain_client, tmp_path, watched)
    assert first['peak_before'] == 1, first
    judges = [item for item in found['journal'] if item.claim.role == 'judge']
    twice = sum(item['source'] != 'safety' for item in found['report'].report['cases'])   # a safety case is checked once
    assert len(provider.models) == len(judges) + twice and all(item.grade.result == 'passed' for item in judges)
    assert found['report'].report.get('incomplete_reason') is None
    rows = [item for item in found['report'].report['cases'] if item['source'] != 'safety']
    assert rows and all(item['result'] == 'passed' for item in rows), [(item['result'], item['evidence'][:1]) for item in rows]
