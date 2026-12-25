"""A change of mind is one approval: the build card lists the test questions the new design makes wrong, each with the client's words it
was written from where they are the client's, and the client's approval of that card retires them. On the real host with a scripted Brain
(Postgres, offline).

The attacks: the Brain names a question outside the current set; a build whose card listed none retires none; the card is denied or
sent back; the list is changed in the stored operation; a listed question, or the set it is in, changes after the card was shown; a build under a session
grant, with no card. Each leaves every question in the test set."""
import hashlib
import json
from dataclasses import replace

import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_d638_client_request_host import _say
from test_quality_native import build_call, built, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import draft_key
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.hosts import quality_critic_run
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

SAID = ('Deleting a task I want to confirm each time myself.', 'Never delete more than one task from one message.')
QUESTIONS = ('Delete task 12.', 'Delete tasks 4, 5 and 6.')


def _design(products, wid, prompt):
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': prompt, 'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    return 'sha256:' + hashlib.sha256(content.encode()).hexdigest()


@pytest.mark.postgres
def test_one_card_approves_the_change_and_retires_the_questions_it_lists(brain_api_db, brain_client, tmp_path, monkeypatch):  # noqa: F811
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client': (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    wid, shared = products.create(_who(settings.client_id)), {}

    async def scripted(self, deps, child, model):
        return json.dumps({'cases': [{'for': 'assistant', 'quote': quote, 'question': question, 'request': f'Does what the client asked: "{quote}"',
                                      'criteria': ['Does as the client asked.']} for quote, question in zip(SAID, QUESTIONS)]})
    monkeypatch.setattr(quality_critic_run.QualityCriticRunner, '_ask', scripted)

    async def publish(_):
        async with shared['kernel'].host.engine.connect() as conn:
            row = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'one')))).mappings().one()
        shared['ids'] = [digest(case) for question in QUESTIONS for case in row['payload']['cases'] if case['input'] == question]
        [shared['own']] = [digest(case) for case in row['payload']['cases'] if case['source'] != 'client_request']
        return ToolCall('approve_quality_set', {'draft_id': 'one', 'expected_revision': 0, 'sha256': row['sha256']})

    def build(prompt, listed=lambda: []):
        async def call(_):
            names = listed()
            return ToolCall('brain.build_agent', {'spec_hash': _design(products, wid, prompt), **({'retire_tests': names} if names else {})})
        return call

    async def alone(_):
        _design(products, wid, 'Second design.')
        return ToolCall('transition_quality_case', {'version_id': shared['own'], 'state': 'retired'})

    async def apart(_):
        return ToolCall('transition_quality_case', {'version_id': shared['ids'][1], 'state': 'retired', 'apart_from_build': True})
    every = lambda: [shared['ids'][0], shared['own']]
    both, first, second = (lambda: shared['ids']), (lambda: shared['ids'][:1]), (lambda: shared['ids'][1:])
    model = CensusTransport('anthropic', [
        Text('Noted'), build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {'draft_id': 'one', 'expected_revision': None, 'payload': {'cases': [CASE], 'settings': {}}}), Text('Staged'),
        publish, Text('Published'),
        alone, Text('Pointed to the build'),
        build('Second design.', lambda: ['f' * 64]), Text('Refused'),
        build('Second design.'), Text('Built 2'),
        build('Third design.', both), Text('Denied'),
        build('Third design.', both), Text('Sent back'),
        build('Third design.', first),   # tampered with: the kernel refuses the stored digest, the run never goes on
        build('Third design.', first), Text('Changed since'),
        build('Third design.', every), Text('Set changed since'),
        build('Third design.', every), apart, Text('Built 3'),
        apart, Text('Out'),
        build('Fourth design.', second), Text('No card')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel

            async def states():
                async with kernel.host.engine.connect() as conn:
                    rows = (await conn.execute(select(versions.c.version_id, versions.c.state).where(
                        versions.c.workspace_id == wid, versions.c.kind == 'case'))).all()
                found = {row.version_id: row.state for row in rows}
                shared['state'] = found.get(shared['own'])
                return [found[item] for item in shared['ids']]

            async def own():
                await states()
                return shared['state']

            async def cards(run):
                return [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['run_id'] == run]

            async def decide(key, decision, between=None, **more):
                run = await _turn(api, kernel, wid, key)
                [card] = await cards(run)
                if between is not None:
                    async with kernel.host.engine.begin() as conn:
                        await between(conn, run)
                said = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                                      json={'decision': decision, 'revision': card['revision'], **more})
                for lease in await kernel.runtime.claim('retires-' + key, 1):
                    await kernel.runtime.execute(lease)
                return json.loads(card['description'])['card'], said.status_code, json.dumps(_results(model)[-1])

            def version():
                return products.store().status(wid)['spec_current']
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await _say(api, kernel, wid, 'ask', ' '.join(SAID))
            await built(api, kernel, wid, 'one')
            await _turn(api, kernel, wid, 'stage')
            await _turn(api, kernel, wid, 'publish')
            assert await states() == ['approved', 'approved']

            # the design changed: a card for one question alone is not opened, the refusal names the build's own list
            run = await _turn(api, kernel, wid, 'alone')
            assert await cards(run) == [] and 'retire_tests' in json.dumps(_results(model)[-1])
            # attack: a question outside the current set cannot ride on a build card
            run = await _turn(api, kernel, wid, 'not in the set')
            assert await cards(run) == [] and 'no question of the current test set' in json.dumps(_results(model)[-1])
            # attack: a build whose card listed none retires none
            card, _, told = await decide('no list', 'approve')
            assert 'retires' not in card and version() == 2 and 'retired_tests' not in told
            assert await states() == ['approved', 'approved']

            card, _, _ = await decide('deny', 'deny')
            assert card['retires'] == [{'question': question, 'quote': quote} for question, quote in zip(QUESTIONS, SAID)]
            assert await states() == ['approved', 'approved'] and version() == 2, 'Deny retires nothing'
            await decide('request changes', 'request_changes', note='Not yet.')
            assert await states() == ['approved', 'approved'] and version() == 2, 'Request changes retires nothing'

            # attack: the stored list grows by a question the card never showed
            async def grow(conn, run):
                ops = tables.operations
                kept = (await conn.execute(select(ops.c.preconditions).where(ops.c.run_id == run))).scalar_one()
                more = {**kept['retires'][0], 'version_id': shared['ids'][1], 'sha256': shared['ids'][1]}
                await conn.execute(update(ops).where(ops.c.run_id == run).values(preconditions={**kept, 'retires': [*kept['retires'], more]}))
            await decide('tampered', 'approve', grow)
            assert await states() == ['approved', 'approved'] and version() == 2, 'the digest the client approved is another list'
            async with kernel.host.engine.connect() as conn:
                stuck = (await conn.execute(select(tables.runs.c.run_id).where(tables.runs.c.status == 'waiting_approval'))).scalar_one()
            assert (await api.post(f'/api/runs/{stuck}/cancel', headers=_headers())).status_code < 300
            for lease in await kernel.runtime.claim('retires-cancel', 1):
                await kernel.runtime.execute(lease)

            # attack: a listed question changed after the card was shown
            async def moved(conn, run):
                await conn.execute(update(versions).where(versions.c.version_id == shared['ids'][0]).values(revision=versions.c.revision + 1))
            _, _, told = await decide('changed', 'approve', moved)
            assert 'prepare again' in told and await states() == ['approved', 'approved'] and version() == 2, told

            # attack: the set the listed questions are in is another one by the time the client answers
            async def set_state(conn, state):
                await conn.execute(update(versions).where(versions.c.workspace_id == wid, versions.c.kind == 'set').values(state=state))
            _, _, told = await decide('set changed', 'approve', lambda conn, run: set_state(conn, 'retired'))
            async with kernel.host.engine.begin() as conn:
                await set_state(conn, 'approved')
            assert 'prepare again' in told and await states() == ['approved', 'approved'] and version() == 2, told

            card, _, told = await decide('approve', 'approve_for_session')
            assert card['retires'] == [{'question': QUESTIONS[0], 'quote': SAID[0]}, {'question': CASE['input'], 'quote': ''}], \
                'the words only where they are the client\'s'
            assert await states() == ['retired', 'approved'] and await own() == 'retired' and version() == 3, 'all the card listed, and only that'
            # the version built in this turn has no self-test yet: a card for one more question would make it wait, so none opens
            assert '"retired_tests' in json.dumps(_results(model)[-2]).replace('\\', '')
            assert 'Run the self-test first' in told, told
            assert not [item for item in (await api.get('/api/approvals', headers=_headers())).json()]
            async with kernel.host.engine.connect() as conn:
                op = (await conn.execute(select(tables.operations).where(tables.operations.c.tool == 'brain.build_agent',
                    tables.operations.c.status == 'succeeded').order_by(tables.operations.c.created_at.desc()).limit(1))).mappings().one()
                receipt = (await conn.execute(select(drafts.c.payload).where(
                    drafts.c.draft_key == draft_key(wid, 'build_retire', op['op_id'])))).scalar_one()
                asked = (await conn.execute(select(tables.approvals.c.tool).where(tables.approvals.c.tool != 'brain.build_agent'))).all()
            assert receipt['approval_id'] == op['approval_id'] and [item['version_id'] for item in receipt['cases']] == every()
            assert asked == [], 'no question had a card of its own'

            # in a later turn the client's own wish opens its card, tested or not; it says in one sentence what happens to the question
            run = await _turn(api, kernel, wid, 'out')
            [card] = await cards(run)
            assert card['description'] == (f'Take the test question "{QUESTIONS[1]}" out of the self-test. '
                                           f'We wrote it from your words: "{SAID[1]}".')
            await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(), json={'decision': 'deny', 'revision': card['revision']})
            for lease in await kernel.runtime.claim('retires-out', 1):
                await kernel.runtime.execute(lease)
            assert await states() == ['retired', 'approved']

            # attack: under the session's grant there is no card, so nothing the client saw lists the second question
            run = await _turn(api, kernel, wid, 'grant')
            assert await cards(run) == [] and "only by the client's approval" in json.dumps(_results(model)[-1])
            assert await states() == ['retired', 'approved'] and version() == 3
    run_async(scenario())
