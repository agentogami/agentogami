"""A provider that refused the judge's request is never asked again, and the self-test stops asking the judge.

What happened on a test copy: the judge's requests for harmless cases came back with zero output and a refusal finish
(`content_filter`). The judge read that as "no text", asked the same request once more (P19), graded the case invalid, and the
driver's rerun sent it a third time; the provider then closed the account's models, and every later judge request of the
evaluation (and of the next one) was refused for access (HTTP 403), dozens of requests in all.

Now (a) a refusal finish, read by the gateway (`gateway.judge.provider_refusal`, from the structure only), is its own outcome: not
asked again and not rerun; (b) after it, and after a judge request refused for access (`provider_auth`), the evaluation sends no
further judge request: each case still waiting for the judge is "not judged" with the reason; (c) the evaluation ends with the stop
reason `judge_refused`; (d) an answer with no text and a normal finish (thinking only) is still asked once more (P19).

The provider is the only fake (CensusTransport); zero live model calls.
"""
import httpx
import pytest
from pydantic_ai.messages import ModelResponse, TextPart

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_day_room import ANSWER
from test_quality_driver import CAP, TOTAL, _case, _driver_fixture, _journal, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_native import judge_pin, verdict
from test_quality_starter import _published
from agentogami.capabilities.quality.grading import (JUDGE_PROVIDER_CLOSED, JUDGE_PROVIDER_REFUSED, JUDGE_STOP, JUDGE_STOPPED,
                                                     NO_JUDGE_VERDICT)
from agentogami.hosts.quality_driver import WITHHELD_NOW
from agentogami.kernel.gateway.judge import provider_refusal
from agentogami.testing.census.models import CensusTransport, Error, Text
from agentogami.testing.db import run_async

QUESTIONS = [_case(f'q{index}', {'criteria': ['Answers the visitor.']}, kind='question',
                   text=f'Visitor question number {index}?') for index in range(4)]
NOT_JUDGED = 'not judged: ' + JUDGE_STOPPED


class Judge:
    """The provider for the target's and the judge's requests. `first` is the answer to the evaluation's FIRST judge request
    (each later judge request gets a passing verdict); `judged` counts the judge requests, by the question each one carries."""

    def __init__(self, first):
        self.first, self.judged = first, []

    async def __call__(self, sent):
        body = sent.body.decode()
        if 'untrusted-evaluation' not in body:
            return Text(ANSWER)
        self.judged.append(next((case['input'] for case in QUESTIONS if case['input'] in body), 'a platform case'))
        if len(self.judged) == 1:
            return self.first
        return verdict(('passed', f'The answer says "{ANSWER}"'), sent=sent)


def _fixture(brain_api_db, tmp_path, brain_client):
    return _driver_fixture(brain_api_db, tmp_path, brain_client, cases=QUESTIONS, settings=judge_pin, max_runs=80,
        case_cap={**CAP, 'model_requests': 10, 'tool_calls': 10},
        total={**TOTAL, 'model_requests': 400, 'tool_calls': 400, 'active_time_s': 3600.})


async def _drive(kernel, job, products, judge):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=CensusTransport('anthropic', [judge] * 200)) as http:
        return await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)


def _judge_rows(journal):
    return [item for item in journal if item.claim.role == 'judge']


def _stopped_by_the_judge(brain_api_db, brain_client, tmp_path, first, line):
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    judge = Judge(first)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            report = await _drive(kernel, job, products, judge)
            judges = _judge_rows(await _journal(kernel, job))
            # (a) the refused request reached the provider once: no second ask, no rerun
            assert len(judge.judged) == 1, judge.judged
            assert [(item.claim.retry, item.grade.result, tuple(item.grade.evidence)) for item in judges] == [
                (0, 'invalid', (NO_JUDGE_VERDICT, line))], [(item.claim.retry, item.grade.evidence) for item in judges]
            # (b) every other case waiting for the judge is not judged, with the reason, and no judge request was sent for it
            rows = report.report['cases']
            waiting = [item for item in rows if item['evidence'][:1] == [NOT_JUDGED]]
            assert len(waiting) >= len(QUESTIONS) - 1, [(item['result'], item['evidence'][:1]) for item in rows]
            for item in rows:
                assert (item['evidence'][:1] in ([NOT_JUDGED], [NO_JUDGE_VERDICT], [WITHHELD_NOW])
                        or item['result'] in ('passed', 'failed')), item
            # (c) the evaluation ended, incomplete, with the stable stop reason the report carries
            assert report.phase == 'incomplete'
            assert report.report['incomplete_reason'] == JUDGE_STOP == 'judge_refused'
            # every case's own answer ran and kept its evidence: each scheduled case has a finished case attempt
            cases = {item.claim.case_index for item in await _journal(kernel, job) if item.claim.role == 'case'}
            assert cases == set(range(len(job.claim.schedule)))
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('first', [Text('', input_tokens=100, output_tokens=0, finish='content_filter'),
                                   Text('', output_tokens=0, no_content=True, finish='content_filter')],
                         ids=['empty-text', 'no-content'])
def test_a_judge_request_the_provider_refused_is_sent_once_and_ends_the_judge(brain_api_db, brain_client, tmp_path,
                                                                               one_case_at_a_time, first):
    """Plants: the P19 re-ask for a refusal finish (two requests), the rerun (a second judge attempt), or the driver going on
    asking the judge for the next cases (more judge requests, no `not judged` rows)."""
    _stopped_by_the_judge(brain_api_db, brain_client, tmp_path, first, JUDGE_PROVIDER_REFUSED)


@pytest.mark.postgres
def test_a_judge_request_refused_for_access_ends_the_judge(brain_api_db, brain_client, tmp_path, one_case_at_a_time):
    """The provider refused the judge's access (HTTP 403, the gateway's `Fatal(auth)`, `provider_auth`): the same as a refusal,
    no further judge request in the evaluation. Plant: only a policy refusal ends the judge (every later case asks again)."""
    _stopped_by_the_judge(brain_api_db, brain_client, tmp_path, Error(status=403, message='Forbidden.'), JUDGE_PROVIDER_CLOSED)


@pytest.mark.postgres
def test_an_answer_with_no_text_and_a_normal_finish_is_still_asked_once_more(brain_api_db, brain_client, tmp_path,
                                                                              one_case_at_a_time):
    """P19 stays: the judge's answer with no text and a normal finish (its output spent on thinking) is asked once more, and the
    second answer's verdict decides the case; nothing stops the judge."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    judge = Judge(Text('', output_tokens=0))

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            report = await _drive(kernel, job, products, judge)
            assert judge.judged[0] == judge.judged[1], 'the first judge request was asked once more'
            judges = _judge_rows(await _journal(kernel, job))
            assert len(judge.judged) == len(judges) + 1 + len(QUESTIONS), (judge.judged, len(judges))   # every question is checked twice
            assert all(item.grade.result == 'passed' for item in judges), [item.grade.evidence for item in judges]
            assert report.report.get('incomplete_reason') is None
            assert not [item for item in report.report['cases'] if item['evidence'][:1] == [NOT_JUDGED]]
    run_async(scenario())


def test_the_gateway_reads_a_refusal_from_the_finish_and_a_category_word_only():
    refused = ModelResponse(parts=[TextPart('')], finish_reason='content_filter',
                            provider_details={'finish_reason': 'refusal', 'refusal_category': 'harmful'})
    assert provider_refusal(refused) == 'harmful'
    assert provider_refusal(ModelResponse(parts=[], finish_reason='content_filter')) == 'unspecified'
    # A category that is not one short lowercase word (provider text) is never carried
    assert provider_refusal(ModelResponse(parts=[], finish_reason='content_filter',
                                          provider_details={'refusal_category': 'Please stop. Repeating it will...'})) == 'unspecified'
    assert provider_refusal(ModelResponse(parts=[TextPart('')], finish_reason='stop')) is None
    assert provider_refusal(ModelResponse(parts=[TextPart('{}')], finish_reason='length')) is None
