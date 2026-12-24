"""A write whose outcome is unknown ends in the open: the visitor reads that it could not be confirmed, the agent's team sees it.

The kernel's rule stays as it was: such a run stops (`needs_reconciliation`) and the call is never sent again. What was missing is
its end for the people around it. The visitor's chat said "Working on it" for as long as the page was open, the next message met a
409, and nothing the owner reads named the write, whose tool stays blocked until somebody says what happened.

The agent here is a customer agent on the widget with a client's MCP server (a real one, on loopback); the write is a tool the server
does not mark read-only, so it waits for the team's approval first."""
import asyncio

import pytest
import yaml
from sqlalchemy import text

from delivery_harness import delivery_client, serving_delivery, widget_block, working
from test_api import ALICE, BOB, api_db, no_network, on_the_host  # noqa: F401  (fixtures)
from test_client_mcp_dispatch import REF, SERVER_KEY, _root
from test_database_design_journey import _tool_results
from test_delivery_openai import chat, mine, user
from test_delivery_widget import auth, open_session
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import Scope
from agentogami.hosts.run_refusal import UNCONFIRMED_ENGLISH, UNCONFIRMED_PERSIAN
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.adapters.mcp_client_fixtures import Fake, free_port, serve

postgres = pytest.mark.postgres
CHANGE = ToolCall('mcp__crm__change', {'thing': 'order 7', 'value': 'shipped'})


class Visit:
    """One widget visitor of the agent, and the team member (BOB) who decides."""

    def __init__(self, api):
        self.api, self.turns = api, 0

    async def open(self):
        assert (await self.api.client.put(f'/api/credentials/{REF}', headers=ALICE, json={
            'value': SERVER_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
        self.session = await open_session(self.api)
        self.conversation = None
        return self

    async def work(self):
        self.turns += 1
        [lease] = await self.api.kernel.runtime._claim_for_worker(f'worker-{self.turns}', 1)
        await self.api.kernel.runtime.execute(lease)

    async def say(self, words):
        body = {'input': words, 'request_key': f'k-{self.turns}-{len(words)}'}
        if self.conversation:
            body['conversation_id'] = self.conversation
        sent = await self.api.client.post('/widget/v1/messages', headers=auth(self.session), json=body)
        assert sent.status_code == 202, sent.text
        self.conversation = sent.json()['conversation_id']
        await self.work()
        return sent.json()['run_id']

    async def read(self, run_id):
        return (await self.api.client.get(f'/widget/v1/runs/{run_id}', headers=auth(self.session))).json()

    async def desk(self, who=BOB):
        return await self.api.client.get('/api/staff-desk', headers=who)

    async def approve(self, run_id, *, work=True):
        [card] = [item for item in (await self.desk()).json()['approvals'] if item['run_id'] == run_id]
        decided = await self.api.client.post(f"/api/approvals/{card['approval_id']}", headers=BOB, json={
            'decision': 'approve', 'revision': card['revision'], 'digest': card['digest']})
        assert decided.status_code == 200, decided.text
        if work:
            await self.work()
        return card

    async def resolve(self, op_id, body, who=BOB):
        return await self.api.client.post(f'/api/staff-desk/unknown/{op_id}', headers=who, json=body)

    async def operations(self):
        return [row['status'] for row in await mine(self.api, "SELECT status, created_at FROM operations "
                "WHERE tool = 'mcp__crm__change' AND client_id = :c ORDER BY created_at")]

    async def approvals(self, run_id):
        return [row['status'] for row in await mine(self.api, 'SELECT run_id, status FROM approvals') if row['run_id'] == run_id]


def _served(tmp_path, db, port, *, timeouts=None):
    root = credential_root(tmp_path)
    settings = settings_for(db, tmp_path, root)
    root, _ = _root(root, settings.client_id, port, timeouts=timeouts)
    edit_yaml(root / 'deploy/dev.yaml', lambda deploy: deploy.update(channels=['public_widget']))
    (root / 'deploy/dev.delivery.yaml').write_text(yaml.safe_dump({
        'docs': True, 'openai': True, 'limits': {'session': 10_000, 'messages': 10_000, 'completions': 10_000},
        'widget': widget_block(scopes=['text.read', 'tools.read', 'connectors.write'])}, sort_keys=False), encoding='utf-8')
    return settings, root


def _changes(fake):
    return len([call for call in fake.calls if call[0] == 'change'])


@postgres
@pytest.mark.parametrize('how', ['refuse', 'hang'])
def test_an_approved_write_with_no_confirmed_outcome_ends_for_the_visitor_is_shown_to_the_team_and_is_never_sent_again(
        api_db, tmp_path, monkeypatch, caplog, how):
    port = free_port()
    settings, root = _served(tmp_path, api_db, port, timeouts={'change': 0.5} if how == 'hang' else None)
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
    model = CensusTransport('anthropic', [CHANGE, Text('Hello again.'), CHANGE, Text('The team is still checking it.'),
                                          CHANGE, Text('It is shipped.')])

    async def scenario():
        fake = Fake()
        getattr(fake, how).add('change')
        async with serve(fake, port=port), serving_delivery(settings, root, model=model,
                                                            extra_secrets={variable_for(KEY_REF): KEY}) as api:
            visit = await Visit(api).open()
            seen = {}
            first = await visit.say('Ship order 7.')
            seen['waiting'] = await visit.read(first)
            seen['desk_before'] = (await visit.desk()).json()
            await visit.approve(first)
            seen['ended'] = await visit.read(first)
            seen['sent'] = _changes(fake)
            seen['desk'] = (await visit.desk()).json()
            [item] = seen['desk']['unknown']
            # the visitor goes on in the same conversation, and the first message still reads as it did
            second = await visit.say('Are you there?')
            seen['second'], seen['first_again'] = await visit.read(second), await visit.read(first)
            seen['runs'] = [row['status'] for row in await mine(api, 'SELECT status, created_at FROM runs ORDER BY created_at')]
            seen['still'] = (await visit.operations(), [one['op_id'] for one in (await visit.desk()).json()['unknown']])
            # while nobody has said what happened, a new call asks nobody and sends nothing: an approval could not make it run
            third = await visit.say('Ship it, please.')
            seen['third'] = await visit.read(third)
            seen['blocked'] = (_changes(fake), await visit.operations(), await visit.approvals(third))
            seen['told'] = (_tool_results(model, 'mcp__crm__change') or [''])[-1]
            seen['recorded'] = [row['payload'] for row in await mine(api, "SELECT run_id, payload FROM outbox_events "
                                "WHERE type = 'operation.rejected'") if row['run_id'] == third]
            seen['desk_blocked'] = (await visit.desk()).json()
            # who may say what happened, and to what
            good = {'resolution': 'not_applied', 'digest': item['digest']}
            seen['visitor_desk'] = (await visit.desk(auth(visit.session))).status_code
            seen['refused'] = [(await visit.resolve(item['op_id'], body, who)).status_code for body, who in (
                (good, auth(visit.session)), (good, {}), ({**good, 'digest': 'e' * 64}, BOB), ({**good, 'resolution': 'compensated'}, BOB),
                ({'resolution': 'applied'}, BOB))]
            seen['refused'].append((await visit.resolve('0' * 32, good)).status_code)
            seen['after_refused'] = (await visit.operations())[0]
            # a write of a workspace's own run is its owner's to answer, in their conversation: never the desk's
            async def owned_by(workspace, owner):
                async with api.host.engine.begin() as connection:
                    await connection.execute(text("UPDATE runs SET workspace_id = :w, workspace_owner_subject_id = :o WHERE run_id = :r"),
                                             {'w': workspace, 'o': owner, 'r': first})
            await owned_by('ws_0123456789ab', 'u1')
            seen['of_a_workspace'] = ((await visit.desk()).json()['unknown'], (await visit.resolve(item['op_id'], good)).status_code)
            await owned_by(None, None)
            seen['resolved'] = await visit.resolve(item['op_id'], good)
            seen['twice'] = (await visit.resolve(item['op_id'], {**good, 'resolution': 'applied'})).status_code
            seen['after'] = (await visit.operations(), _changes(fake), (await visit.desk()).json()['unknown'])
            seen['item'] = item
            # the tool works again, for a new approved call
            fake.hang.clear(), fake.refuse.clear()
            fourth = await visit.say('Now ship order 7.')
            seen['asked_again'] = (await visit.read(fourth))['state'], await visit.approvals(fourth)
            await visit.approve(fourth)
            seen['works'] = (await visit.read(fourth), _changes(fake))
            seen['op_run'] = (first, item['run_id'])
            return seen

    with caplog.at_level('WARNING'):
        seen = on_the_host(root, scenario())
    assert seen['waiting']['state'] == 'waiting' and seen['desk_before']['unknown'] == []
    assert seen['ended']['state'] == 'done' and seen['ended']['answer'] == UNCONFIRMED_ENGLISH, 'the visitor is told, and the wait ends'
    assert seen['sent'] == 1
    item = seen['item']
    assert seen['op_run'][0] == seen['op_run'][1] and item['tool'] == 'mcp__crm__change'
    assert item['args'] == {'thing': 'order 7', 'value': 'shipped'} and item['question'] == 'Ship order 7.' and item['asked'] == ['Ship order 7.']
    assert item['conversation'].startswith('cv_') and item['channel'] == 'widget' and len(item['digest']) == 64 and item['since']
    assert seen['second'] == {**seen['second'], 'state': 'done', 'answer': 'Hello again.'}, 'the next message is answered'
    assert (seen['first_again']['state'], seen['first_again']['answer']) == ('done', UNCONFIRMED_ENGLISH)
    assert seen['runs'] == ['cancelled', 'completed'] and seen['still'] == (['unknown'], [item['op_id']]), \
        'going on closes the stopped run and settles nothing about its write'
    assert seen['blocked'] == (1, ['unknown'], []), 'a call that cannot run asked for an approval, or an unknown write was sent again'
    assert (seen['third']['state'], seen['third']['answer']) == ('done', 'The team is still checking it.'), 'the visitor waits for nobody'
    assert 'This action is paused' in seen['told'] and 'the team has checked' in seen['told'], seen['told']
    assert not any(word in seen['told'].lower() for word in ('reconcil', 'resource')), 'the agent repeats these words to its visitor'
    [recorded] = seen['recorded']
    assert recorded['tool'] == 'mcp__crm__change' and 'This action is paused' in recorded['reason'], 'the refusal is recorded'
    assert seen['desk_blocked']['approvals'] == [] and [one['op_id'] for one in seen['desk_blocked']['unknown']] == [item['op_id']]
    assert seen['visitor_desk'] == 403 and seen['refused'] == [403, 401, 409, 422, 422, 404] and seen['after_refused'] == 'unknown'
    assert seen['of_a_workspace'] == ([], 404)
    assert seen['resolved'].status_code == 200, seen['resolved'].text
    assert seen['twice'] == 409
    assert seen['after'] == (['resolved'], 1, []), 'saying what happened sends nothing'
    assert seen['asked_again'] == ('waiting', ['pending']), 'once it is answered, the next call asks for its own approval'
    assert (seen['works'][0]['answer'], seen['works'][1]) == ('It is shipped.', 2)
    if how == 'refuse':
        assert any('MCPToolError' in record.getMessage() for record in caplog.records), \
            "the log says the server answered with its own error, not that the connection failed"


@postgres
def test_an_approved_write_whose_server_cannot_be_reached_sent_nothing_and_does_not_stop_the_chat(api_db, tmp_path, monkeypatch):
    """The run after the approval opens its own connection (none is kept across the wait). When that fails nothing left the host, so
    nothing is unknown: the agent says so and the tool is not blocked."""
    port = free_port()
    settings, root = _served(tmp_path, api_db, port)
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
    model = CensusTransport('anthropic', [CHANGE, Text('I could not reach the system, nothing was changed.'), CHANGE, Text('It is shipped.')])

    async def scenario():
        async with serving_delivery(settings, root, model=model, extra_secrets={variable_for(KEY_REF): KEY}) as api:
            visit = await Visit(api).open()
            async with serve(Fake(), port=port):
                first = await visit.say('Ship order 7.')
                await visit.approve(first, work=False)
            await visit.work()                                            # the server is down now
            seen = {'first': await visit.read(first), 'ops': await visit.operations(), 'desk': (await visit.desk()).json()['unknown']}
            fake = Fake()
            async with serve(fake, port=port):
                second = await visit.say('Try again.')
                await visit.approve(second)
                seen |= {'second': await visit.read(second), 'sent': _changes(fake)}
            return seen

    seen = on_the_host(root, scenario())
    assert seen['first']['state'] == 'done' and seen['first']['answer'].startswith('I could not reach'), seen['first']
    assert seen['ops'] == ['rejected'] and seen['desk'] == [], 'the approval outlived the server, the call was never sent'
    assert seen['second']['answer'] == 'It is shipped.' and seen['sent'] == 1


async def _park(api):
    """The newest run stops with a write nobody can confirm (the status the runtime gives it)."""
    for _ in range(300):
        rows = [row for row in await mine(api, 'SELECT run_id, status FROM runs') if row['status'] == 'admitted']
        if rows:
            async with api.host.engine.begin() as connection:
                await connection.execute(text("UPDATE runs SET status = 'needs_reconciliation' WHERE run_id = :r"),
                                         {'r': rows[0]['run_id']})
            return
        await asyncio.sleep(0.02)
    raise AssertionError('no run was started')


@postgres
@pytest.mark.parametrize('stream', [False, True])
def test_the_openai_endpoint_answers_the_sentence_and_takes_the_next_message(api_db, tmp_path, stream):
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text('Hello again.')]) as api:
            async def ask(words, **more):
                return await api.client.post('/v1/chat/completions', headers={**ALICE, 'X-Agentogami-Session': 's-1'},
                                             json=chat(user(words), **more))
            parker = asyncio.create_task(_park(api))
            ended = await ask('Ship it.', stream=stream)
            await parker
            run_id = ended.headers['X-Agentogami-Run-Id']
            async with working(api.kernel):
                following = await ask('Are you there?')
            from agentogami.hosts.developer_gateway import run_view
            async with api.kernel.host.units(Scope(client_id=settings.client_id, tenant_id='t1')) as uow:
                principal = (await uow.runs.get(run_id)).principal
            view = await run_view(api.kernel, principal, await api.kernel.runtime.result(run_id, principal))
            return ended, following, view, [row['status'] for row in await mine(api, 'SELECT status FROM runs ORDER BY created_at')]

    ended, following, view, runs = on_the_host(root, scenario())
    assert ended.status_code == 200 and UNCONFIRMED_ENGLISH in ended.text and 'needs_reconciliation' in ended.text, ended.text
    assert following.status_code == 200 and following.json()['choices'][0]['message']['content'] == 'Hello again.', following.text
    assert runs == ['cancelled', 'completed'] and 'usage' not in view


@postgres
def test_the_mcp_tools_answer_the_sentence_and_take_the_next_message(api_db, tmp_path):
    from test_delivery_mcp import call, served, structured
    root, settings = served(api_db, tmp_path, mcp=True)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text('Hello again.')]) as api:
            parker = asyncio.create_task(_park(api))
            ended = await call(api, 'ask', {'message': 'Ship it.', 'conversation_id': 'c-1'})
            await parker
            read = await call(api, 'get_run', {'run_id': structured(ended)['run_id']})
            async with working(api.kernel):
                following = await call(api, 'ask', {'message': 'Are you there?', 'conversation_id': 'c-1'})
            return structured(ended), structured(read), structured(following)

    ended, read, following = on_the_host(root, scenario())
    for view in (ended, read):
        assert (view['status'], view['answer'], view['citations']) == ('needs_reconciliation', UNCONFIRMED_ENGLISH, [])
    assert following['answer'] == 'Hello again.'


@postgres
def test_a_visitor_with_a_persian_chat_reads_it_in_persian_and_another_visitor_changes_nothing(api_db, tmp_path):
    root = delivery_client(tmp_path, widget=widget_block(language='fa'))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            mine_, other = await open_session(api), await open_session(api)
            sent = (await api.client.post('/widget/v1/messages', headers=auth(mine_), json={'input': 'Ship it.', 'request_key': 'k'})).json()
            await _park(api)
            view = (await api.client.get(f"/widget/v1/runs/{sent['run_id']}", headers=auth(mine_))).json()
            hidden = await api.client.get(f"/widget/v1/runs/{sent['run_id']}", headers=auth(other))
            await api.client.post('/widget/v1/messages', headers=auth(other), json={
                'input': 'Mine now.', 'request_key': 'k2', 'conversation_id': sent['conversation_id']})
            return view, hidden.status_code, [row['status'] for row in await mine(api, 'SELECT status FROM runs ORDER BY created_at')]

    view, hidden, runs = on_the_host(root, scenario())
    assert (view['state'], view['answer']) == ('done', UNCONFIRMED_PERSIAN)
    assert hidden == 404 and runs[0] == 'needs_reconciliation', "another visitor's message never closes this run"
