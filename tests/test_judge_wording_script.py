"""scripts/judge_wording.py, offline: the request is the host's own, nothing is sent without --live, and a live run counts what the judge says."""
import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

PATH = Path(__file__).resolve().parents[1] / 'scripts/judge_wording.py'
KEY = 'sk-test-not-a-real-key'


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location('judge_wording', PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_each_variant_adds_its_words_once_and_only_where_they_belong(script):
    from agentogami.capabilities.quality.grading import FAITHFUL_TO_TOOLS_CRITERION, GROUNDED_APPROVED_CRITERION, GROUNDED_CRITERION
    items, words = script.cases(), json.dumps(script.FACTS_WORDS[script.BEST])[1:-1]
    assert len(items) == len({item['id'] for item in items}) == 36
    for item in items:
        request, *_ = script.request_of(item)
        criteria = json.loads(request.payload.split('\n', 1)[1].rsplit('\n', 1)[0])['expected']['criteria']
        at = 0 if item['decides'] == 'request' else request.criterion_count - request.extra + 1
        assert (criteria[at].startswith("The answer does what the client's own words ask") if item['decides'] == 'request'
                else criteria[at] in (GROUNDED_CRITERION, GROUNDED_APPROVED_CRITERION, FAITHFUL_TO_TOOLS_CRITERION)), item['id']
        assert bool(item.get('tool')) == (FAITHFUL_TO_TOOLS_CRITERION in criteria)
        assert script.worded(request, item, 'now') is request
        both = script.worded(request, item, 'both')
        assert both.payload.count(words) == 1 and both.payload.replace(words, '') == request.payload
        assert both.instructions.count(script.UNABLE_NOTE) == bool(item.get('request'))
        assert both.instructions.replace(script.UNABLE_NOTE, '') == request.instructions
        assert script.worded(request, item, script.BEST).instructions == request.instructions
        assert script.worded(request, item, 'unable').payload == request.payload
        with pytest.raises(ValueError, match='in it already'):
            script.worded(both, item, 'both')


def test_without_live_nothing_is_sent_and_no_key_is_read(script, capsys, monkeypatch):
    monkeypatch.delenv('AGENTOGAMI_SECRET_OPENAI_API_KEY', raising=False)
    assert asyncio.run(script.run(script.parser().parse_args([]))) == 2
    said = capsys.readouterr().out
    assert said.startswith('360 calls: 36 answers x 2 variants (now, both) x 5') and 'Nothing was sent' in said


def judge(sent):
    """The provider: the first criterion is failed, each other passed with a real quote."""
    def answer(request):
        body = json.loads(request.content)
        sent.append((request, body))
        text = body['messages'][-1]['content']
        data = json.loads(text.split('<untrusted-evaluation>\n')[1].split('\n</untrusted-evaluation>')[0])
        quote = data['answer']
        criteria = [{'reason': f'It says "{quote}".', 'quote': quote, 'result': 'passed' if index else 'failed'}
                    for index, _ in enumerate(data['expected']['criteria'])]
        return httpx.Response(200, json={'id': 'x', 'object': 'chat.completion', 'created': 1, 'model': body['model'], 'choices': [
            {'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': json.dumps({'criteria': criteria})}}],
            'usage': {'prompt_tokens': 1000, 'completion_tokens': 100, 'total_tokens': 1100}})
    return answer


def live(script, sent, *more):
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(judge(sent))) as client:
            return await script.run(script.parser().parse_args(['--live', '--at-once', '1', *more]), http_client=client)
    return asyncio.run(scenario())


def test_a_live_run_counts_the_verdicts_by_answer_and_variant_and_prints_no_key(script, capsys, caplog, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_SECRET_OPENAI_API_KEY', KEY)
    monkeypatch.setenv('AGENTOGAMI_JUDGE_BASE_URL', 'https://judge.example/v1')
    sent = []
    assert live(script, sent, '--repeat', '2', '--only', 'read-refused', '--only', 'invented-price') == 0
    said = capsys.readouterr().out
    assert len(sent) == 8 and {str(request.url) for request, _ in sent} == {'https://judge.example/v1/chat/completions'}
    assert not any('tools' in body for _, body in sent), 'the judge has no tools'
    for variant in ('now', 'both'):   # the request criterion is the first one, the facts criterion a later one
        assert said.count(f'  {variant}: failed 2; 0 not as wanted, 0 flipped') == said.count(f'  {variant}: passed 2; 2 not as wanted, 0 flipped') == 1
    assert 'passed: It says "A new inner tube costs 14 pounds, fitting included.".' in said and '8000 input and 800 output tokens' in said
    assert KEY not in said + caplog.text


def test_a_live_run_stops_at_the_money_it_was_given(script, capsys, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_SECRET_OPENAI_API_KEY', KEY)
    sent = []
    assert live(script, sent, '--only', 'invented-price', '--max-usd', '0.002') == 0
    assert 0 < len(sent) < 10 and f'stopped at --max-usd, {10 - len(sent)} calls not sent' in capsys.readouterr().out


def test_a_verdict_that_cannot_be_read_is_asked_for_once_more_as_the_host_does(script, capsys, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_SECRET_OPENAI_API_KEY', KEY)
    sent, well = [], judge([])

    def answer(request):
        sent.append(request)
        reply = well(request)
        if len(sent) == 1:
            body = json.loads(reply.content)
            body['choices'][0]['message']['content'] = 'I would say it failed.'
            return httpx.Response(200, json=body)
        return reply

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await script.run(script.parser().parse_args(['--live', '--repeat', '1', '--variant', 'now', '--only', 'read-refused']),
                                    http_client=client)
    assert asyncio.run(scenario()) == 0
    said = capsys.readouterr().out
    assert len(sent) == 2 and 'now: failed 1; 0 not as wanted' in said and '2000 input and 200 output tokens' in said
