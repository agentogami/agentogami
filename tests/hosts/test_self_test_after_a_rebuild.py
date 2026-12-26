"""A changed agent is tested with questions that fit it now. The self-test the platform starts after a rebuild used the earlier questions as
they were: one that leaves a blank ("Is the [item] in stock?") came back at every build, and what the client said since, for example that one
answer was wrong, was never made a question, because nobody asked the platform's case writer before that start.

Now the build card lists a question with a blank among those it retires, the writer reads the client's words before the start, and the
build's own set is what still stands with the questions it wrote. Nothing of this stops a build or its test.

No live model: the Brain, the writer and the agent under test are scripted. Postgres tests need the test database.
"""
import asyncio
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_d638_client_request_host import _say
from test_improve_after_build import _built
from test_promised_self_test import _changed, _pass, _publish
from test_rebuild_selftest import _jobs
from test_report_after_self_test import _default_card
from test_selftest_evicted import _script
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.quality import client_requests
from agentogami.capabilities.quality.service import draft_key
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.hosts import quality_critic_run
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

BLANK = {**CASE, 'input': 'Is the [item] in stock?'}
WRONG = ('A customer was told there is 1 unit of TB-204 in stock online, but we have hundreds of them.',
         'Please make the stock answer right.')
ASKED = 'How many of TB-204 do you have in stock online?'


def _writer(monkeypatch, briefs, reply=None):
    """The scripted judge model of the case writer: keeps each brief; answers with one case of the client's complaint."""
    async def ask(self, deps, child, model):
        briefs.append(child.brief.payload)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps({'cases': reply if reply is not None else [
            {'for': 'assistant', 'quote': WRONG[0], 'question': ASKED, 'criteria': ['Says how many units are in stock online.']}]})
    monkeypatch.setattr(quality_critic_run.QualityCriticRunner, '_ask', ask)


async def _cases(kernel, wid, set_version):
    """The questions of a stored set, in its order."""
    async with kernel.host.engine.connect() as conn:
        rows = {row.version_id: row for row in (await conn.execute(select(versions).where(versions.c.workspace_id == wid))).all()}
    return [rows[pin['version_id']].payload['input'] for pin in rows[set_version].payload['cases']]


async def _state(kernel, wid, case):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(versions.c.state).where(versions.c.workspace_id == wid, versions.c.kind == 'case',
                                                                  versions.c.payload['input'].astext == case['input']))).scalar_one()


async def _rebuild(api, kernel, wid, text, key='rebuild'):
    """The client writes `text`, the Brain asks for the build, the client approves the one card. Returns (the card, its approval id)."""
    run = await _say(api, kernel, wid, key, text)
    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
    decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                             json={'decision': 'approve', 'revision': pending['revision']})
    assert decided.status_code == 200, decided.text
    [lease] = await kernel.runtime.claim('rebuild-' + key, 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)
    return json.loads(pending['description'])['card'], pending['approval_id']


async def _first_version(api, kernel, wid, monkeypatch, *cases):
    """The first build with its published questions, as a release before the check of blanks left them."""
    with monkeypatch.context() as earlier:
        earlier.setattr(client_requests, 'blank_in', lambda text: None)
        await _built(api, kernel, wid)
        await _publish(api, kernel, wid)


def _agent(brain_api_db, tmp_path, brain_client, cases, *after):
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)[:-2]
    for call in script:
        if getattr(call, 'name', '') == 'stage_quality_set' or getattr(call, 'name', '') == 'approve_quality_set':
            call.args['payload'] = {'cases': list(cases), 'settings': {}}
    return settings, client, products, wid, shared, CensusTransport('anthropic', [*script, *(
        item(products, wid) if callable(item) and not isinstance(item, Text) else item for item in after)])


async def _the_judge_reads_what_the_card_listed(kernel, settings, job, monkeypatch):
    """The self-test's fact check is given the assumptions of the manifest that very approval bound, and nothing else of it: this agent's
    instructions are the designer's words. An id that approved no build of this client gives nothing."""
    from types import SimpleNamespace
    from agentogami.hosts import autopilot
    from agentogami.hosts.quality_judge import QualityJudgeStarter, approved_assumptions
    from agentogami.kernel.policy import scope_of
    starter = object.__new__(QualityJudgeStarter)
    starter.target, starter.principal, starter.job = SimpleNamespace(host=kernel.host), _who(settings.client_id), job
    starter.scope = job.claim.scope
    assert await starter._approved_assumptions() == (), 'this card listed none, and its instructions are not one'
    stored = autopilot.approved_manifest

    async def with_a_line(*args):
        found = await stored(*args)
        assert found is None or found['spec']['instructions'] == 'Answer the supplied case, politely.'
        return found and {**found, 'assumed': ['Visitors call the shop.']}
    with monkeypatch.context() as listed:
        listed.setattr(autopilot, 'approved_manifest', with_a_line)
        assert await starter._approved_assumptions() == ('Visitors call the shop.',)
        async with kernel.host.units(scope_of(starter.principal)) as uow:
            assert await approved_assumptions(uow.session, job.claim.scope, 'another-approval') == ()
            other = SimpleNamespace(client_id='someone-else', tenant_id='t1')
            assert await approved_assumptions(uow.session, other, job.claim.approval_id) == ()


@pytest.mark.postgres
def test_what_the_client_said_was_wrong_becomes_a_question_of_the_test_the_platform_starts(brain_api_db, brain_client, tmp_path, monkeypatch):
    briefs = []
    _writer(monkeypatch, briefs)
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _first_version(api, kernel, wid, monkeypatch)
            briefs.clear()
            card, approval_id = await _rebuild(api, kernel, wid, ' '.join(WRONG))
            assert 'retires' not in card, 'no question of this agent leaves a blank'
            await _pass(kernel)
            [job] = await _jobs(kernel, wid)
            assert job.claim.approval_id == approval_id
            await _the_judge_reads_what_the_card_listed(kernel, settings, job, monkeypatch)
            assert await _cases(kernel, wid, job.claim.request.set_version) == [CASE['input'], ASKED]
            assert len(briefs) == 1 and WRONG[0] in briefs[0], 'the writer read the new words once, before the start'
            assert (await api.get('/api/approvals', headers=_headers())).json() == [], 'the build card was the one approval'
            await _pass(kernel)
            assert len(await _jobs(kernel, wid)) == 1 and len(briefs) == 1
    run_async(scenario())


@pytest.mark.postgres
def test_a_question_with_a_blank_leaves_with_the_build_card_and_the_test_still_starts(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The Brain names nothing: the platform lists the question on the card by itself, with why. The writer cannot answer, and the test
    runs with what is left. On the code before, the question came back at every build."""
    briefs = []
    _writer(monkeypatch, briefs, RuntimeError('the judge model is away'))
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE, BLANK], _changed, Text('Built.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _first_version(api, kernel, wid, monkeypatch)
            card, _ = await _rebuild(api, kernel, wid, ' '.join(WRONG))
            assert card['retires'] == [{'question': BLANK['input'], 'quote': '', 'blank': True}]
            assert (await _state(kernel, wid, BLANK), await _state(kernel, wid, CASE)) == ('retired', 'approved')
            said = source.requests[-1].body.decode('utf-8')
            assert BLANK['input'] in said and 'a blank such as [item]' in said, 'the Brain reads what left the test, and why'
            await _pass(kernel)
            [job] = await _jobs(kernel, wid)
            assert await _cases(kernel, wid, job.claim.request.set_version) == [CASE['input']]
            assert briefs, 'the writer was asked'
    run_async(scenario())


@pytest.mark.postgres
def test_attack_a_build_without_a_card_or_without_the_read_is_not_stopped_and_retires_nothing(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Only the approval of a card that lists a question retires it: a build under the session's grant shows none, so the question stays,
    and the build goes on. A list that cannot be read is no reason to refuse a build either."""
    from agentogami.hosts import build_retire
    _writer(monkeypatch, [], RuntimeError('away'))
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE, BLANK],
        lambda p, w: _changed(p, w, 'Second design.'), Text('Built 2.'), lambda p, w: _changed(p, w, 'Third design.'), Text('Built 3.'))

    async def broken(*args):
        raise RuntimeError('no database')

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _first_version(api, kernel, wid, monkeypatch)
            with monkeypatch.context() as away:
                away.setattr(build_retire, 'unanswerable_tests', broken)
                run = await _say(api, kernel, wid, 'unread', 'Be more polite, please.')
                [pending] = (await api.get('/api/approvals', headers=_headers())).json()
                assert 'retires' not in json.loads(pending['description'])['card']
                await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                               json={'decision': 'approve_for_session', 'revision': pending['revision']})
                [lease] = await kernel.runtime.claim('unread', 1)
                assert lease.run_id == run
                await kernel.runtime.execute(lease)
            assert products.store().status(wid)['spec_current'] == 2 and await _state(kernel, wid, BLANK) == 'approved'
            await _say(api, kernel, wid, 'granted', 'And shorter, please.')
            assert (await api.get('/api/approvals', headers=_headers())).json() == [], 'the session grant built it'
            assert products.store().status(wid)['spec_current'] == 3, 'the build is not stopped'
            assert await _state(kernel, wid, BLANK) == 'approved', 'no card, no retirement'
            assert 'retired' not in source.requests[-1].body.decode('utf-8').rsplit('spec_ref', 1)[1][:400]
    run_async(scenario())


@pytest.mark.postgres
def test_an_agent_left_without_a_question_says_so_in_words(brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.hosts.promised_test import PLAIN
    _writer(monkeypatch, [], RuntimeError('away'))
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [BLANK], _changed, Text('Built.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _first_version(api, kernel, wid, monkeypatch)
            await _rebuild(api, kernel, wid, ' '.join(WRONG))
            assert products.store().status(wid)['spec_current'] == 2, 'the build stands'
            await _pass(kernel)
            assert await _jobs(kernel, wid) == []
            view = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()
            assert view['self_test']['reason'] == PLAIN['no_test_set'], view['self_test']
    run_async(scenario())


@pytest.mark.postgres
def test_while_the_promised_test_is_due_the_page_says_so_and_a_click_in_that_time_starts_no_second_one(brain_api_db, brain_client, tmp_path,
                                                                                                         monkeypatch):
    """The panel said "It has not been tested yet" beside "Test my agent first" for the seconds before the start. The attack: the person
    presses the Tests page's start at that very moment, and the platform's passes run on. The writer is slow, so the wait is real."""
    release, briefs = asyncio.Event(), []

    async def slow(self, deps, child, model):
        briefs.append(child.brief.payload)
        await release.wait()
        return json.dumps({'cases': []})
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _first_version(api, kernel, wid, monkeypatch)
            monkeypatch.setattr(quality_critic_run.QualityCriticRunner, '_ask', slow)
            await _rebuild(api, kernel, wid, ' '.join(WRONG))

            async def test():
                card = (await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())).json()
                strip = (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).json()
                assert strip['built']['test'] == card['test']
                return card['test']['state'], card['test']['due']
            assert await test() == ('none', True)
            await _pass(kernel)
            assert briefs and await _jobs(kernel, wid) == [], 'the pass does not wait for the writer'
            assert await test() == ('none', True), 'still on its way'
            clicks = [api.post(f'/api/workspaces/{wid}/quality/evaluations', headers=_headers(), json={'request_id': f'click-{number}-0001'})
                      for number in range(2)]
            release.set()
            answers = await asyncio.gather(*clicks, _pass(kernel), _pass(kernel))
            assert all(answer.status_code in (200, 201, 202, 409) for answer in answers[:2]), [answer.text for answer in answers[:2]]
            for _ in range(2):
                await _pass(kernel)
            assert len(await _jobs(kernel, wid)) == 1, 'one self-test, whoever was first'
            assert await test() == ('running', False)
    run_async(scenario())


@pytest.mark.postgres
def test_an_old_question_of_the_client_with_a_blank_is_replaced_by_one_with_a_real_value(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The whole way: the client's sentence was kept with a blank; the rebuild's card lists it with their words; the writer reads the
    sentence again and its question is in the set the platform tests."""
    said, asked = 'My visitors ask whether an item is in stock before they drive over.', 'Is the TB-204 in stock?'
    replies = [[{'for': 'assistant', 'quote': said, 'question': 'Is the [item] in stock?', 'criteria': []}],
               [{'for': 'assistant', 'quote': said, 'question': asked, 'criteria': []}]]
    briefs = []

    async def ask(self, deps, child, model):
        briefs.append(child.brief.payload)
        return json.dumps({'cases': replies.pop(0) if replies else []})
    monkeypatch.setattr(quality_critic_run.QualityCriticRunner, '_ask', ask)
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)[:-2]

    async def publish(_):
        async with shared['kernel'].host.engine.connect() as conn:
            row = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'self-test')))).mappings().one()
        return ToolCall('approve_quality_set', {'draft_id': 'self-test', 'expected_revision': 0, 'sha256': row['sha256']})
    script[[getattr(call, 'name', '') for call in script].index('approve_quality_set')] = publish
    source = CensusTransport('anthropic', [Text('Noted.'), *script, _changed(products, wid), Text('Built.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _say(api, kernel, wid, 'job', said)
            await _first_version(api, kernel, wid, monkeypatch)
            card, _ = await _rebuild(api, kernel, wid, 'Be a little more polite, please.')
            assert card['retires'] == [{'question': 'Is the [item] in stock?', 'quote': said, 'blank': True}]
            await _pass(kernel)
            [job] = await _jobs(kernel, wid)
            assert (await _cases(kernel, wid, job.claim.request.set_version))[1:] == [asked]
            assert said in briefs[-1] and 'more polite' in briefs[-1], 'the old sentence and the new words, in one request'
    run_async(scenario())


@pytest.mark.postgres
def test_a_sentence_whose_question_the_build_card_retired_gets_a_new_one_in_the_set_of_that_build(brain_api_db, brain_client, tmp_path,
                                                                                                monkeypatch):
    """The Brain names a question that says nothing a person could look up; the client approves the card that lists it. On the code before,
    their sentence counted as tested for good, so nothing tested it any more. The next build reads it no second time."""
    from agentogami.capabilities.quality.models import digest
    said, bad, asked = 'Some ask for an item by its short name and get nothing.', 'Can you find the item by its short name?', 'Do you have the TB two-oh-four?'
    replies, briefs = [[{'for': 'assistant', 'quote': said, 'question': bad, 'criteria': []}],
                       [{'for': 'assistant', 'quote': said, 'question': asked, 'criteria': []}]], []

    async def ask(self, deps, child, model):
        briefs.append(json.loads(child.brief.payload.split('\n')[1]))
        return json.dumps({'cases': replies.pop(0) if replies else []})
    monkeypatch.setattr(quality_critic_run.QualityCriticRunner, '_ask', ask)
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)[:-2]

    async def publish(_):
        async with shared['kernel'].host.engine.connect() as conn:
            row = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'self-test')))).mappings().one()
        [shared['bad']] = [digest(case) for case in row['payload']['cases'] if case['input'] == bad]
        return ToolCall('approve_quality_set', {'draft_id': 'self-test', 'expected_revision': 0, 'sha256': row['sha256']})
    script[[getattr(call, 'name', '') for call in script].index('approve_quality_set')] = publish

    async def retire(request):
        call = await _changed(products, wid)(request)
        return ToolCall(call.name, {**call.args, 'retire_tests': [shared['bad']]})
    source = CensusTransport('anthropic', [Text('Noted.'), *script, retire, Text('Built.'),
                                           _changed(products, wid, 'Third design.'), Text('Built again.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _say(api, kernel, wid, 'job', said)
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            card, approval_id = await _rebuild(api, kernel, wid, 'Be a little more polite, please.')
            assert card['retires'] == [{'question': bad, 'quote': said}]
            await _pass(kernel)
            [job] = await _jobs(kernel, wid)
            assert (await _cases(kernel, wid, job.claim.request.set_version))[1:] == [asked]
            assert job.claim.approval_id == approval_id, 'the approval of that card covers the renewed set'
            assert said in briefs[-1]['messages'] and briefs[-1]['already_covered'] == []
            asked_so_far = len(briefs)
            await _rebuild(api, kernel, wid, 'And a little shorter, please.', key='third')
            await _pass(kernel)
            assert all(said not in brief['messages'] for brief in briefs[asked_so_far:]), 'once, not at every build'
    run_async(scenario())
