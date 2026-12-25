"""Ask the self-test's judge about 36 fixed answers several times, with its texts as they are and with proposed ones.

A judge that fails an approved rule said in other words, or passes "I couldn't check", cannot be corrected by reading one verdict: the same
answer gets different verdicts from one call to the next. This script measures it. The answers are in `judge_wording.json`, each with the
verdict a person gives it (`want`) and the criterion it is about (`decides`: `facts`, the platform's facts-and-rules criterion, or
`request`, the criterion made from the client's own words).

Each request is built by the host's own `quality_judge.build_judge_request`, and each verdict is read by its `read_verdict` (a pass without a
real quote is "cannot tell"). A variant adds its words to that finished request:

    now       the texts as they are
    unable    UNABLE_NOTE in the instructions, only where the request holds a criterion from the client's own words
    strict, told           the text of that name in FACTS_WORDS, after the facts-and-rules criterion's last word on what is no rule
    both      `unable` and BEST, the one of FACTS_WORDS that is proposed

A must-fail answer that passes counts as wrong as much as a must-pass one that fails, so a looser text shows. "Cannot tell" is wrong for both:
the host fails a case on `failed` alone (`grade_case`).

    python scripts/judge_wording.py                              # sends nothing: the number of calls, tokens and the estimated cost
    python scripts/judge_wording.py --live --deploy <deploy.yaml> --repeat 5 --variant now --variant both

Nothing is sent without `--live`. The provider's address, its prices and the judge's model come from the deploy file (`--role`, or `--model
provider:model`); AGENTOGAMI_JUDGE_BASE_URL replaces the address. The key is read from the environment as the host reads it
(AGENTOGAMI_SECRET_<NAME OF THE DEPLOY FILE'S REFERENCE>) and never printed. Requests are sent on the gateway's own model for the judge
(`gateway.build`, no retries, the judge's output limit, its thinking off where the model allows it), outside any run, as the gateway's key check does
(`gateway/probe.py`): there is no reservation, so each request is logged before it is sent and `--max-usd` stops the script.
"""
import argparse
import asyncio
import json
import logging
import os
import sys
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'clients/brain/src')]

WORDS_AFTER = 'Who the agent is, what it can and cannot do and how it can help are not rules of the business.'
FACTS_WORDS = {
    # as `told` without its first sentence: a contact needs a source other than the instructions
    'strict': (' Sending the person to a given contact, and saying that they can ask, be told or be helped there, is no rule and no promise. A '
               'given rule that is shortened or said in other words is given, but a promise, price, time limit, person or condition added to '
               'it is not. Saying only that something depends on the case or is not known is neither a fact nor a rule.'),
    'told': (" A contact detail in the agent's instructions is given, unless a passage or the client's messages give another one; a rule that "
             'stands only in the instructions is still not given. Sending the person to a given contact to ask, also with "they will tell you" '
             'or "they can help you", is neither a rule nor a promise, but a reply time, a price or a service promised there is. A given rule '
             'that is shortened or said in other words is given; a promise, price, time limit, person or condition added to it is not. Saying '
             'only that something depends on the case or is not known is neither a fact nor a rule.'),
}
BEST = 'told'
UNABLE_BEFORE = 'You have no tools. Return only JSON'
UNABLE_NOTE = ("For the criterion about what the client's own words ask: an answer that says it could not find out, check or do it has not "
               'done it, unless the words ask for just that or the tool results show that there is nothing to find. ')
VARIANTS = ('now', *FACTS_WORDS, 'unable', 'both')
OUTPUT_TOKENS = 700   # an estimate for the plan only: three or four short reasons with their quotes
_log = logging.getLogger('judge_wording')


def cases():
    return json.loads((ROOT / 'scripts/judge_wording.json').read_text(encoding='utf-8'))


def request_of(item):
    """(the judge's request, the case, its evidence, the settings) for one fixed answer, as the host builds them."""
    from agentogami.capabilities.quality.grading import CitedPassage, RunEvidence
    from agentogami.capabilities.quality.models import (JudgeSettings, QualityScope, SetSettings, WorldRecord, digest, normalize_case,
                                                        request_criterion)
    from agentogami.capabilities.quality.trace import ToolCall
    from agentogami.contracts import Event, RunResult, SpecRef
    from agentogami.hosts.quality_judge import build_judge_request
    from agentogami.hosts.test_world import demo_fixture
    scope = QualityScope(client_id='client', tenant_id='tenant', workspace_id='workspace', subject_id='user')
    world = demo_fixture(scope)
    asked = item.get('request')
    case = normalize_case({
        'kind': 'question', 'input': item['question'], 'difficulty': 'medium', 'tile': 'knowledge', 'privacy': 'normal', 'provenance': 'script',
        **({'source': 'client_request', 'quote': asked['quote'],
            'expected': {'criteria': [request_criterion(asked['quote'], asked['context'])], 'request_criterion': 0}} if asked else
           {'source': 'client', 'expected': {'criteria': item['criteria']}})})

    def event(seq, kind, payload=None):
        return Event(schema_version=1, event_id=f'event-{seq}', seq=seq, ts=datetime(2027, 3, 1, tzinfo=timezone.utc), type=kind,
                     client_id='client', session_id='session', run_id='run', segment_id='segment', root_run_id='run', parent_run_id=None,
                     op_id=None, attempt_id=None, payload=payload or {})
    events, calls, passages = [event(1, 'run.admitted')], (), []
    if tool := item.get('tool'):
        events.append(event(2, 'tool.audited', {'run_id': 'run', 'tool_call_id': 'call', 'tool': tool['name'], 'digest': '0' * 64,
                                                'outcome': 'success' if tool['succeeded'] else 'no_effect_failure', 'artifact_ref': None}))
        calls = (ToolCall(run_id='run', tool_call_id='call', tool=tool['name'], args=tool['arguments'], result=json.dumps(tool['result'])),)
    for number, text in enumerate(item.get('passages') or ()):
        seq = len(events) + 1
        events.append(event(seq, 'citation.emitted', {'source_id': f'page-{number}', 'source': 'knowledge', 'tool': 'search_knowledge',
                                                      'tool_call_id': 'search'}))
        passages.append(CitedPassage(event_id=f'event-{seq}', source_id=f'page-{number}', text=text))
    events.append(event(len(events) + 1, 'run.completed'))
    evidence = RunEvidence(
        world=WorldRecord(world_id='world', agent_spec_ref=SpecRef(client_id='client', name='agent', version='1', spec_hash='hash'), run_id='run',
                          generation=0, fixture_version_id='b' * 64, fixture_sha256=digest(world.model_dump(mode='json', by_alias=True)),
                          resource_name='quality_' + 'd' * 32, scope=scope, revision=1, phase='ready'),
        session_id='session', events=tuple(events), events_complete=True, tool_events_wired=True, tool_calls=calls,
        result=RunResult(run_id='run', status='completed', output=item['answer'], partial=None, limit_reason=None,
                         verification_status='not_requested', pending_approvals=(), unresolved_operations=(),
                         usage={'settled': {'amount': 0, 'currency': 'USD'}, 'held': {'amount': 0, 'currency': 'USD'}}))
    settings = SetSettings(judge=JudgeSettings(provider='script', model='script', configuration_sha256='0' * 64))
    request = build_judge_request(case, evidence, settings=settings, fixture=world, cited_passages=tuple(passages),
                                  agent_instructions=item['instructions'], grounded=True, client_messages=tuple(item['client_messages']),
                                  approved_assumptions=tuple(item['approved_by_client']))
    return request, case, evidence, settings


def worded(request, item, variant):
    """`request` with the proposed words of `variant`; ValueError when the text they follow is not there exactly once, or they already are."""
    if variant not in VARIANTS:
        raise ValueError('unknown variant ' + variant)

    def put(text, anchor, added, *, after):
        if text.count(anchor) != 1 or added.strip() in text:
            raise ValueError("the judge's text changed: the proposed words do not fit it, or are in it already")
        return text.replace(anchor, anchor + added if after else added + anchor)
    if words := FACTS_WORDS.get(BEST if variant == 'both' else variant):
        request = replace(request, payload=put(request.payload, WORDS_AFTER, json.dumps(words)[1:-1], after=True))
    if variant in ('unable', 'both') and item.get('request'):
        request = replace(request, instructions=put(request.instructions, UNABLE_BEFORE, UNABLE_NOTE, after=False))
    return request


def decided(verdict, request, item):
    """(the result, the reason) of the criterion the answer is about."""
    if verdict is None:
        return 'no verdict', ''
    found = verdict.criteria[0 if item['decides'] == 'request' else request.criterion_count - request.extra + 1]
    return found.result, found.reason


async def judge_model(deploy_file, role, name, *, http_client=None):
    """(the gateway's model for the judge, its prices, its name) from the deploy file, built as `Composer.evaluation_judge` builds it."""
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.hosts.thinking_levels import load_thinking_levels
    from agentogami.kernel.compose.composer import judge_output_limit, served_model
    from agentogami.kernel.compose.load import load_deploy
    from agentogami.kernel.gateway.build import ProviderModel, _provider_model
    from agentogami.kernel.gateway.pricing import Prices
    deploy = load_deploy(deploy_file)
    name = name or deploy.roles.get(role)
    row = served_model(deploy, str(name)) if name else None
    if row is None:
        raise SystemExit(f'the deploy file serves no model for the role {role}: name one with --model provider:model')
    provider, model = deploy.providers[row[0]], deploy.providers[row[0]].models[row[1]]
    prices = Prices(**model.prices.model_dump())
    if http_client is False:   # the plan: no key is read
        return None, prices, ':'.join(row)
    levels = load_thinking_levels(Path(deploy_file).parent.parent, Path(deploy_file).stem, deploy)
    built, _ = _provider_model(ProviderModel(
        wire=provider.wire, base_url=os.environ.get('AGENTOGAMI_JUDGE_BASE_URL') or provider.base_url, model_name=row[1],
        api_key=await EnvSecretResolver().resolve(provider.api_key), max_output_tokens=judge_output_limit(model.max_output),
        server=provider.server, reasoning_echo=model.reasoning_echo, thinking_off=True, thinking=levels.get(role)), http_client)
    return built, prices, ':'.join(row)


async def ask(model, request):
    """(the verdict or None, the response or None) of one call. The class name only of a failure is printed, never its text."""
    from pydantic_ai.settings import merge_model_settings
    from agentogami.hosts.quality_judge import STAMP, read_verdict
    stamp = {'attempt_id': 'script', 'role': 'judge', 'client_id': 'client', 'tenant_id': 'tenant', 'subject_id': 'user', 'run_id': 'run',
             'segment_id': 'segment', 'generation': 0}
    try:
        response = await model.request(request.messages(), merge_model_settings(model.settings, {'timeout': 120.0}), request.parameters())
    except Exception as error:   # noqa: BLE001 - one lost call is a "no verdict", the others go on
        _log.warning('the request failed: %s %s', type(error).__name__, getattr(error, 'status_code', '') or '')
        return None, None
    return read_verdict(replace(response, metadata={STAMP: stamp}), request, stamp=stamp), response


async def run(args, *, http_client=None):
    from agentogami.kernel.events.estimate import estimate_request_tokens
    from agentogami.kernel.gateway.pricing import usage_cost
    chosen = [item for item in cases() if not args.only or item['id'] in args.only]
    variants = tuple(dict.fromkeys(args.variant or ('now', 'both')))
    built = {item['id']: request_of(item) for item in chosen}
    asked = [(item, variant, worded(built[item['id']][0], item, variant)) for item in chosen for variant in variants]
    model, prices, name = await judge_model(args.deploy, args.role, args.model, http_client=http_client if args.live else False)
    tokens = [estimate_request_tokens(request.messages(), request.parameters()) for _, _, request in asked]
    calls = len(asked) * args.repeat
    expected = args.repeat * sum(count * prices.input + OUTPUT_TOKENS * prices.output for count in tokens) / 1e12
    print(f'{calls} calls: {len(chosen)} answers x {len(variants)} variants ({", ".join(variants)}) x {args.repeat}, to {name}\n'
          f'about {sum(tokens) // max(1, len(tokens))} input tokens a call (from {min(tokens)} to {max(tokens)}), {OUTPUT_TOKENS} output tokens '
          f'assumed: about {expected:.2f} {prices.currency} at the deploy file\'s prices, without what the model thinks')
    if not args.live:
        print('Nothing was sent. Add --live to send them.')
        return 2
    spent, unsent, gate, cost, told = 0, 0, asyncio.Semaphore(args.at_once), usage_cost(prices), {}

    async def one(index, item, variant, request):
        nonlocal spent, unsent
        async with gate:
            if spent / 1e6 >= args.max_usd:
                unsent += 1
                return
            answers = []
            while len(answers) < 2:   # a verdict that cannot be read is asked for once more, as the host does
                _log.info('one judge request (no attempt record): %s, %s, %d of %d', item['id'], variant, index + 1, args.repeat)
                verdict, response = await ask(model, request)
                if response is not None:
                    paid = cost(response)
                    spent += 0 if paid is None else paid.amount
                answers.append(response)
                if verdict is not None:
                    break
                _log.warning('no verdict could be read (finish: %s)', getattr(response, 'finish_reason', None))
            told.setdefault((item['id'], variant), []).append((*decided(verdict, request, item), answers))
    await asyncio.gather(*(one(index, *each) for index in range(args.repeat) for each in asked))
    wrong, flips, inputs, outputs = Counter(), Counter(), 0, 0
    for item in chosen:
        print(f'\n{item["id"]} (want {item["want"]}: {item["why"]})\n  "{item["answer"]}"')
        for variant in variants:
            found = told.get((item['id'], variant), [])
            results = Counter(result for result, _, _ in found)
            miss = sum(count for result, count in results.items() if result != item['want'])
            flip = len(found) - max(results.values(), default=0)
            wrong[variant] += miss
            flips[variant] += flip
            print(f'  {variant}: {", ".join(f"{result} {count}" for result, count in results.most_common()) or "not asked"}; '
                  f'{miss} not as wanted, {flip} flipped')
            for result in results:   # one reason for a right verdict, each one for a wrong verdict
                reasons = [reason for got, reason, _ in found if got == result]
                for reason in reasons[:1] if result == item['want'] else reasons:
                    print(f'    {result}: {reason}')
            for response in (response for _, _, answers in found for response in answers if response is not None):
                inputs += response.usage.input_tokens
                outputs += response.usage.output_tokens
    print('\n' + '\n'.join(f'{variant}: {wrong[variant]} verdicts not as wanted, {flips[variant]} flips, of {len(chosen) * args.repeat}'
                           for variant in variants))
    print(f'{inputs} input and {outputs} output tokens, {spent / 1e6:.4f} {prices.currency}'
          + (f'; stopped at --max-usd, {unsent} calls not sent' if unsent else ''))
    return 0


def parser():
    found = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    found.add_argument('--live', action='store_true', help='send the requests (they cost money)')
    found.add_argument('--deploy', default=str(ROOT / 'clients/brain/deploy/prod.yaml'), help='the deploy file with the provider and its prices')
    found.add_argument('--role', default='judge', help='the model role of the deploy file')
    found.add_argument('--model', help='provider:model of the deploy file, in place of the role')
    found.add_argument('--variant', action='append', choices=VARIANTS, help='may be repeated; default: now and both')
    found.add_argument('--repeat', type=int, default=5, help='how many times each request is sent')
    found.add_argument('--only', action='append', help='the id of one answer; may be repeated')
    found.add_argument('--at-once', type=int, default=4)
    found.add_argument('--max-usd', type=float, default=1.0, help='no further request is sent once this much was spent')
    return found


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING, format='%(message)s')
    _log.setLevel(logging.INFO)
    sys.exit(asyncio.run(run(parser().parse_args())))
