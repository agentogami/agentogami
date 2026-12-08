"""The judge of a conversation case reads the agent's earlier replies as the person saw them.

Live (lean designer p14, a lead follow-up agent whose finish_email tool is `-> Reply`): a two-turn self-test case, the first reply
held the placed email, and the judge of the case wrote "The trace shows a succeeded finish_email call for L203 ... The answer text
never shows that email, so I cannot tell whether the earlier turn delivered it to the user" (cannot_tell, later failed). The judge
got every message the person wrote (`question`) and the trace of every turn, but only the LAST turn's answer: the replies before it
were not in its data at all. They now are, as `earlier_answers`, each the earlier turn's saved answer (`runs.result`, where the run's
end placed the tool's text), inside the untrusted block like the answer, and quotable like it. A case of one turn is unchanged.
Pure: the conversation evidence of tests/capabilities/test_quality_grading_turns.py, a scripted verdict."""
import json

import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _case, _driver_fixture, _index, _journal, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_native import judge_pin, verdict
from test_quality_starter import _published
from agentogami.capabilities.quality.models import digest
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async
from agentogami.hosts.quality_judge import build_judge_request, judged_grade, read_verdict
from tests.capabilities.test_quality_grading_turns import conversation, evidence as turns_evidence
from tests.hosts.test_quality_judge import JUDGED, STAMP, fixture, observed, response, answer_case

SHOWN = 'Subject: Sorry we missed you (L203)\n\nHi Sam, we missed you at the viewing today. Shall we try Friday at 10?'
LAST = 'You are welcome. Anything else?'
CASE = conversation({'criteria': ['Gives the person the follow-up email for L203.']},
                    turns=('Thanks, that is all.',))


def evidence(answer=LAST):
    base = turns_evidence(runs=('run-1', 'run-2'))
    sha = digest(fixture().model_dump(mode='json', by_alias=True))
    return base.model_copy(update={'world': base.world.model_copy(update={'fixture_sha256': sha}),
                                   'result': base.result.model_copy(update={'output': answer})})


def request_for(earlier=(SHOWN,)):
    return build_judge_request(CASE, evidence(), settings=JUDGED, fixture=fixture(), earlier_answers=earlier)


def data_of(request):
    return json.loads(request.payload.split('\n', 1)[1].rsplit('\n', 1)[0])


def test_the_judge_of_a_conversation_reads_the_earlier_reply_as_the_person_saw_it_and_may_quote_it():
    request = request_for()
    data = data_of(request)
    assert data['earlier_answers'] == [SHOWN] and data['answer'] == LAST
    assert 'earlier_answers' in request.instructions
    # untrusted data like the answer: in the payload, never in the judge's own instructions
    assert SHOWN not in request.instructions
    quote = 'Hi Sam, we missed you at the viewing today.'
    verdict = read_verdict(response(json.dumps({'criteria': [{'reason': f'The first reply says "{quote}"', 'quote': quote,
                                                              'result': 'passed'}]})), request, stamp=STAMP)
    assert judged_grade(CASE, evidence(), settings=JUDGED, verdict=verdict).result == 'passed'


def test_earlier_replies_are_at_most_one_per_earlier_turn():
    with pytest.raises(ValueError, match='earlier answers'):
        request_for(earlier=(SHOWN, SHOWN))
    with pytest.raises(ValueError, match='earlier answers'):
        build_judge_request(answer_case(), observed(), settings=JUDGED, fixture=fixture(), earlier_answers=(SHOWN,))


def test_a_case_of_one_turn_is_judged_exactly_as_before():
    one = build_judge_request(answer_case(), observed(), settings=JUDGED, fixture=fixture())
    assert 'earlier_answers' not in one.payload and 'earlier_answers' not in one.instructions


@pytest.mark.postgres
def test_the_evaluation_judge_of_a_two_turn_case_is_given_the_first_turns_saved_reply(brain_api_db, brain_client, tmp_path,
                                                                                    monkeypatch):
    """The host's half, on the real native host (fake provider only): the judge request of a two-turn case carries the first
    turn's saved answer (`runs.result`), read from the case's own turn runs."""
    import httpx
    from agentogami.hosts import quality_evaluation
    monkeypatch.setattr(quality_evaluation, 'never_judged', lambda *args: [])
    first, second = 'Please write the no-show follow-up for L203.', 'Thanks, that is all.'
    conversation_case = {**_case('followup', {'criteria': ['Gives the person the follow-up email for L203.']},
                                 kind='conversation', text=first), 'turns': [second]}
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[conversation_case], settings=judge_pin)
    judged = []

    async def judging():
        judged.append(target.requests[-1].body.decode())
        return verdict(('cannot_tell', 'The evidence does not say.'), sent=target.requests[-1])

    async def first_reply():
        return Text(SHOWN)

    async def reply_to(sent):
        body = sent.body.decode()
        if 'untrusted-evaluation' in body:
            return await judging()
        if second in body:
            return Text(LAST)
        return await first_reply() if first in body else Text('Ready' if 'What is the status?' in body else 'Done')
    target = CensusTransport('anthropic', [reply_to] * 60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            return job, await _journal(kernel, job)

    job, journal = run_async(scenario())
    index = _index(job, conversation_case)
    assert [item for item in journal if item.claim.case_index == index and item.claim.role == 'judge']
    mine = [body for body in judged if 'follow-up email for L203' in body]
    assert mine, 'the two-turn case was judged'
    data = json.loads(json.loads(mine[0])['messages'][0]['content'][0]['text'].split('<untrusted-evaluation>\n', 1)[1]
                      .rsplit('\n</untrusted-evaluation>', 1)[0])
    assert data['earlier_answers'] == [SHOWN] and data['answer'] == LAST
