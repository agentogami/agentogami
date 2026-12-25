"""The person who built an agent tries every tool of it in Studio, also the tools that ask first.

An ordinary customer, signed in on exactly the shipped invite grant (never client staff), builds an agent for their customers with one
operation of their own API that changes data and one tool of their own MCP server that asks, and talks to it in "Try it here". Before,
neither tool was offered there (the grant has no `connectors.write`), and with the right a person of the live agent holds, the card
was hidden from the one who asked, who is alone in the try-out.

Now a call opens its card, the workspace's owner answers it there, and only an approval sends it. The right comes from owning the
workspace the agent is named after and lives only inside its try-out runs (hosts/builder_runs.py). Each guard below is tested by its
attack: the answer the attacker gets, the row the platform keeps, and the customer's own servers, which are a mock transport and a
real MCP server on loopback, so nothing leaves the machine.
"""
import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

import test_invited_person_journey as rig
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_customer_connections_journey import _with_vault
from test_database_design_journey import unmarked
from test_http_connector_journey import API_KEY, OPENAPI, PURPOSE, REF, WORDS, evidence
from test_invited_person_journey import NEWCOMER, STRANGER, journey
from test_quality_driver import _case
from test_rebuild_selftest import _jobs, _report
from tests.adapters.mcp_client_fixtures import Fake, KEY as SERVER_KEY, free_port, serve
from brain import designer_ops as ops
from agentogami.contracts import AgentSpec
from agentogami.hosts import client_mcp as host_mcp
from agentogami.hosts import http_recipes
from agentogami.hosts.identity_registry import invite_account
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.policy import by_word
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
MCP_REF = 'mcp_crm_key'
ORDER, CHANGE = {'sku': 'BROWNIE-1'}, {'thing': 'order 7', 'value': 'shipped'}
API = json.loads(OPENAPI)
API['paths']['/orders'] = {'post': {'operationId': 'createOrder', 'summary': 'Create an order', 'requestBody': {
    'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'required': ['sku'],
                                                                  'properties': {'sku': {'type': 'string'}}}}}}}}


@asynccontextmanager
async def _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls, *, answer=None, capabilities=None, write='createOrder',
                  through=None):
    """The person's agent, built in conversation with both connections. `calls`: what the built agent's model does, turn by turn.
    `answer(request)` is the customer's API for a write (201 when None). `capabilities` join the draft before the build.
    `write` is the operationId of the action in their API's document. `through`: a sentence the person adds to their first message, their
    word that the action of their API and the MCP server's `change` go through at once."""
    settings, client, products = _with_vault(monkeypatch, brain_api_db, brain_client, tmp_path)
    posted, seen, port, fake = [], {}, free_port(), Fake()
    api = json.loads(json.dumps(API).replace('createOrder', write))
    named = re.sub('([A-Z])', r'_\1', write).lower()

    def wire(request):
        if request.headers.get('X-Api-Key') != API_KEY:
            return httpx.Response(401, json={'error': 'unauthorized'})
        if request.method == 'GET':
            return httpx.Response(200, json={'id': 42})
        posted.append(json.loads(request.content))
        return httpx.Response(201, json={'id': 7}) if answer is None else answer(request)
    monkeypatch.setattr(http_recipes, 'create_web_client',
                        lambda **options: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False))
    # The customer's MCP server is on loopback here: the brain's side and the built agent's side may reach it in this test only
    monkeypatch.setattr(host_mcp, 'PLATFORM_ALLOW_PRIVATE', True)
    monkeypatch.setattr(host_mcp, 'private_network_allowed', lambda environ=None, *, platform: True)

    async def design(_):
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
            {'op': 'set_tool', 'module': seen['module'], 'evidence': evidence()},
            {'op': 'add_mcp_server', 'name': 'crm', 'tools': ['lookup', 'change'], 'evidence': evidence()}]})

    async def build(_):
        store = products.owned(seen['actor'], seen['wid'])
        draft = ops.loads(store.read_file(seen['wid'], ops.DRAFT_PATH))
        if capabilities:   # as add-capability would set it
            spec = {**draft.spec, 'capabilities': {**draft.spec.get('capabilities', {}), **capabilities}}
            draft = draft.model_copy(update={'spec': spec, 'spec_hash': spec_hash(AgentSpec.model_validate(spec))})
            store.write_file(seen['wid'], ops.DRAFT_PATH, ops.dumps(draft), authority='brain')
        return ToolCall('brain.build_agent', {'workspace_id': seen['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})
    runs = lambda name: {} if through is None else {'runs': {name: {'at_once': True, 'said': through}}}   # noqa: E731
    listed = ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp_discover', 'text': 'discover'})
    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': json.dumps(api),
                                       'operations': ['get_account', named], 'probe': 'get_account', **runs(named)}),
        ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp', 'text': f'http://127.0.0.1:{port}/mcp'}),
        ToolCall('record_connection_need', {'ref': REF, 'service': 'Shop API key', 'kind': 'http', 'scope': 'Write orders'}),
        ToolCall('record_connection_need', {'ref': MCP_REF, 'service': 'CRM key', 'kind': 'http', 'scope': 'Change records'}),
        Text('Please enter the keys.'),
        ToolCall('test_connection', {'ref': REF}), ToolCall('test_connection', {'ref': MCP_REF}),
        listed, *([] if through is None else [ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp_discover', 'text': 'answered',
                                                                             **runs('change')})]), Text('Tested'),
        design, ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_account', 'arguments': {}}), Text('Drafted'),
        build, Text('Built'), *calls])
    async with serve(fake, port=port), journey(settings, client, products, model) as run:
        browser = await run.browser(NEWCOMER)
        wid = seen['wid'] = (await browser.post('/api/workspaces', json={})).json()['workspace_id']
        assert (await browser.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', json={'selected_mode': 'work'})).status_code == 200
        seen['actor'] = principal = await run.principal(NEWCOMER)
        assert principal.scopes == rig.CUSTOMER_SCOPES, 'an ordinary account, as a sign-up has it'
        await run.turn(browser, wid, 'need', WORDS if through is None else f'{WORDS}. {through}')
        seen['module'] = next(json.loads(unmarked(text))['module'] for text in run.tool_results() if 'agentogami_conn_' in text)
        for ref, value in ((REF, API_KEY), (MCP_REF, SERVER_KEY)):
            stored = await browser.put(f'/api/credentials/{ref}', json={'value': value, 'kind': 'http', 'expected_revision': None})
            assert stored.status_code == 204, stored.text
        await run.turn(browser, wid, 'test', WORDS)
        await run.turn(browser, wid, 'design', WORDS)
        designed, tried = run.tool_results()[-2:]
        assert json.loads(designed)['ok'] is True and '42' in tried, (designed, tried)
        await run.turn(browser, wid, 'build', WORDS)
        await run.approve_build(browser)
        assert products.owned(principal, wid).status(wid).get('spec_ref'), 'the build committed'
        assert posted == [] and [call for call in fake.calls if call[0] == 'change'] == [], 'designing and building change nothing'

        async def say(key):
            started = await browser.post(f'/api/workspaces/{wid}/agent/runs', json={'input': 'Please do it', 'request_key': key})
            assert started.status_code == 202, started.text
            return await run.execute()

        async def card(run_id):
            return next((item for item in (await browser.get('/api/approvals')).json() if item['run_id'] == run_id), None)

        async def decide(card, decision='approve', who=None, **more):
            return await (who or browser).post(f"/api/approvals/{card['approval_id']}",
                                               json={'decision': decision, 'revision': card['revision'], **more})

        yield SimpleNamespace(run=run, browser=browser, wid=wid, principal=principal, posted=posted, say=say, card=card, decide=decide,
                              settings=settings, changed=lambda: [args for name, args in fake.calls if name == 'change'], fake=fake, products=products)


def test_the_owner_who_tries_their_agent_is_stated_as_the_team_and_gets_what_only_the_team_may_read(brain_api_db, brain_client, tmp_path,
                                                                                                    monkeypatch):
    """An owner asked their own agent for their team's list in "Try it here" and was told to prove that they are staff."""
    from agentogami.kernel.context.asker import PUBLIC_LINE, TEAM_LINE
    calls = [ToolCall('get_account', {}), Text('It is 42')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            before = len(my.run.model.requests)
            assert PUBLIC_LINE not in (told := my.run.model.requests[-1].body.decode()) and TEAM_LINE not in told, 'the Brain is not told'
            await my.say('ours')
            sent = [json.loads(item.body) for item in my.run.model.requests[before:]]
            assert len(sent) == 2 and '42' in my.run.tool_results()[-1]
            assert all([block['text'] for block in body['system']][-1] == TEAM_LINE for body in sent)
    run_async(scenario())


def test_a_fresh_conversation_of_the_agent_is_the_same_try_out(brain_api_db, brain_client, tmp_path, monkeypatch):
    """A conversation that is full goes on in a new one (`session_...`), with the same tools, also for the messages after the first."""
    calls = [Text('Hello'), ToolCall('create_order', ORDER), Text('One'), ToolCall('create_order', ORDER), Text('Two')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            run_id = await my.say('hello')
            async with my.run.host.engine.begin() as conn:
                await conn.execute(tables.runs.update().where(tables.runs.c.run_id == run_id).values(
                    status='limit_reached', limit_reason='context'))
            fresh = await my.browser.post(f'/api/runs/{run_id}/continue-fresh', json={'input': 'Order', 'request_key': 'fresh'})
            assert fresh.status_code == 202, fresh.text
            first = await my.run.execute()
            [row] = await _rows(my.run, tables.runs, tables.runs.c.run_id == first)
            assert row['session_id'].startswith('session_')
            for number, asked in ((1, first), (2, None)):
                if asked is None:
                    again = await my.browser.post(f"/api/sessions/{row['session_id']}/runs", json={'input': 'And one more', 'request_key': 'more'})
                    assert again.status_code == 202, again.text
                    asked = await my.run.execute()
                card = await my.card(asked)
                assert card is not None and card['own_trial'] is True, (number, my.run.offered())
                assert (await my.decide(card)).status_code == 200
                await my.run.execute()
                assert len(my.posted) == number
    run_async(scenario())


async def _rows(run, table, *where):
    async with run.host.engine.connect() as conn:
        return (await conn.execute(select(table).where(*where))).mappings().all()


async def _approval(run, card):
    [row] = await _rows(run, tables.approvals, tables.approvals.c.approval_id == card['approval_id'])
    return row['status'], row['decided_by']


async def _operations(run, run_id):
    return [(row['tool'], row['status']) for row in await _rows(run, tables.operations, tables.operations.c.run_id == run_id)]


def test_the_owner_tries_an_action_of_their_api_and_an_mcp_tool_that_asks_and_each_is_sent_once_after_approve(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    calls = [ToolCall('create_order', ORDER), Text('Ordered'), ToolCall('mcp__crm__change', CHANGE), Text('Changed')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            for key, tool, args, sent, expected in (
                    ('order', 'create_order', ORDER, lambda: my.posted, [ORDER]),
                    ('change', 'mcp__crm__change', CHANGE, my.changed, [CHANGE])):
                run_id = await my.say(key)
                assert tool in my.run.offered(), my.run.offered()
                card = await my.card(run_id)
                assert card is not None and card['tool'] == tool and card['args'] == args, card
                assert card['own_trial'] is True, 'the card says that Approve really changes their system'
                assert card['allow_for_session'] is False, 'one approval, one call'
                assert sent() == [], 'nothing is sent before the answer'
                answered = await my.decide(card, digest=card['digest'])
                assert answered.status_code == 200, answered.text
                assert await my.run.execute() == run_id
                assert sent() == expected, 'sent exactly once'
                assert await _operations(my.run, run_id) == [(tool, 'succeeded')]
                assert await _approval(my.run, card) == ('consumed', my.principal.subject_id), 'their own decision, on record'
                assert (await my.decide(card)).status_code in (404, 409), 'an answered card answers nothing more'
            assert my.posted == [ORDER] and my.changed() == [CHANGE]
            # The right lives in the try-out alone: the person's record, their sign-in and their designer run are as before
            for authority in (my.run.kernel.composer._authority, my.run.authenticator):
                found = await authority.current(my.run.settings.client_id, my.principal.tenant_id, my.principal.subject_id)
                assert found.principal.scopes == rig.CUSTOMER_SCOPES and found.client_staff is False
                assert getattr(found, 'own_trial', False) is False
    run_async(scenario())


def test_attack_an_action_the_owner_lets_through_still_asks_them_in_their_own_try_out(brain_api_db, brain_client, tmp_path, monkeypatch):
    """They said that both actions go through at once, for their visitors. Trying the agent must not surprise them: the call would change
    their real system, so each opens their own card, nothing is sent before the answer, a Deny sends nothing and an Approve sends once."""
    calls = [ToolCall('create_order', ORDER), Text('Not ordered'), ToolCall('create_order', ORDER), Text('Ordered'),
             ToolCall('mcp__crm__change', CHANGE), Text('Changed')]

    asked, choose, words = [], by_word.choose, 'Order and change things at once when somebody asks'

    async def watched(uow, run, prepared, tool, ask, word, **more):
        found = await choose(uow, run, prepared, tool, ask, word, **more)
        asked.append((tool.name, words in word.said, found))
        return found
    monkeypatch.setattr(by_word, 'choose', watched)

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls,
                           through=words) as my:
            for key, tool, sent, decision, expected in (
                    ('denied', 'create_order', lambda: my.posted, 'deny', []),
                    ('order', 'create_order', lambda: my.posted, 'approve', [ORDER]),
                    ('change', 'mcp__crm__change', my.changed, 'approve', [CHANGE])):
                run_id = await my.say(key)
                card = await my.card(run_id)
                assert card is not None and (card['tool'], card['own_trial']) == (tool, True), 'the card that says the call is really sent'
                assert sent() == [], 'nothing is sent before the answer'
                assert (await my.decide(card, decision)).status_code == 200
                await my.run.execute()
                assert sent() == expected
                assert (await _approval(my.run, card))[1] == my.principal.subject_id, 'their own decision, not their word'
    run_async(scenario())
    assert {(tool, carried, found) for tool, carried, found in asked} == {
        ('create_order', True, None), ('mcp__crm__change', True, None)}, 'the built agent carries their word for both; it does not count here'


def test_reject_sends_nothing_and_an_approval_is_only_for_the_values_the_card_showed(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    other = {'sku': 'BROWNIE-99'}
    calls = [ToolCall('create_order', ORDER), Text('Not ordered'),
             ToolCall('create_order', ORDER), ToolCall('create_order', other), Text('Ordered one')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            run_id = await my.say('reject')
            card = await my.card(run_id)
            assert (await my.decide(card, 'deny')).status_code == 200
            await my.run.execute()
            assert my.posted == [] and await _approval(my.run, card) == ('denied', my.principal.subject_id)
            assert [status for _, status in await _operations(my.run, run_id)] == ['rejected']

            run_id = await my.say('bound')
            card = await my.card(run_id)
            shown = await my.decide(card, digest='0' * 64)   # the values of another action than the one waiting
            assert shown.status_code == 409 and await _approval(my.run, card) == ('pending', None), shown.text
            assert (await my.decide(card, digest=card['digest'])).status_code == 200
            await my.run.execute()
            assert my.posted == [ORDER], 'the approved values, and not the changed ones the model sent next'
            again = await my.card(run_id)
            assert again['approval_id'] != card['approval_id'] and again['args'] == other, 'changed values ask again'
            assert await _approval(my.run, again) == ('pending', None)
            assert await _approval(my.run, card) == ('consumed', my.principal.subject_id)
    run_async(scenario())


def test_an_approved_row_does_not_carry_changed_arguments(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The arguments change after the owner approved the card (a direct write to the row, as no route can): nothing is sent."""
    calls = [ToolCall('create_order', ORDER), Text('Not ordered')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            run_id = await my.say('tamper')
            card = await my.card(run_id)
            assert (await my.decide(card)).status_code == 200
            async with my.run.host.engine.begin() as conn:
                await conn.execute(tables.operations.update().where(tables.operations.c.run_id == run_id).values(
                    args={'sku': 'BROWNIE-99'}))
            try:
                await my.run.execute()
            except Exception:   # noqa: BLE001 - a refused resume may end the segment; what matters is that nothing is sent
                pass
            assert my.posted == [], 'an approval never carries other values'
            assert (await _approval(my.run, card))[0] != 'consumed'
    run_async(scenario())


def test_a_lost_answer_pauses_the_action_and_the_next_message_asks_nobody(brain_api_db, brain_client, tmp_path, monkeypatch):
    def lost(request):
        raise httpx.ReadError('the order was made and the answer lost', request=request)
    calls = [ToolCall('create_order', ORDER), Text('Noted'), ToolCall('create_order', ORDER), Text('Not ordered')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls, answer=lost) as my:
            run_id = await my.say('lost')
            card = await my.card(run_id)
            assert (await my.decide(card)).status_code == 200
            await my.run.execute()
            assert my.posted == [ORDER] and await _operations(my.run, run_id) == [('create_order', 'unknown')]
            assert (await my.browser.get(f'/api/runs/{run_id}')).json()['status'] == 'needs_reconciliation'
            busy = await my.browser.post(f'/api/workspaces/{my.wid}/agent/runs', json={'input': 'Again', 'request_key': 'again'})
            assert busy.status_code == 409 and busy.json()['status'] == 'needs_reconciliation', busy.text
            fresh = await my.browser.post(f'/api/runs/{run_id}/continue-fresh', json={'input': 'Again', 'request_key': 'fresh'})
            assert (fresh.status_code, fresh.json()) == (409, {'kind': 'resolve_first'}), fresh.text
            assert (await my.browser.get('/api/approvals')).json() == [], 'nobody is asked again'
            # Their own way on (hosts/unknown_routes.py): they looked in their system and say what happened; then a call asks as before
            [unknown] = (await my.browser.get(f'/api/runs/{run_id}/unknown')).json()
            settled = await my.browser.post(f"/api/operations/{unknown['op_id']}/resolve",
                                            json={'resolution': 'applied', 'digest': unknown['digest']})
            assert settled.status_code == 200, settled.text
            assert (await my.browser.post(f'/api/runs/{run_id}/resume')).status_code == 202
            await my.run.execute()
            card = await my.card(await my.say('third'))
            assert (await my.decide(card, 'deny')).status_code == 200
            await my.run.execute()
            assert my.posted == [ORDER], 'an unknown outcome is never sent again'
    run_async(scenario())


def test_nobody_else_sees_or_answers_the_card_or_gets_the_right(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Another account, and another person of the owner's own account who may not build it, with every scope a live agent's people
    hold: the card is not theirs to see or to answer, and stays pending."""
    calls = [ToolCall('create_order', ORDER), Text('Ordered')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            run_id = await my.say('order')
            card = await my.card(run_id)
            stranger = await my.run.browser(STRANGER)
            assert (await stranger.get('/api/approvals')).json() == []
            assert (await stranger.get(f'/api/runs/{run_id}')).status_code == 404
            assert (await my.decide(card, who=stranger)).status_code == 404
            assert (await stranger.post(f'/api/workspaces/{my.wid}/agent/runs',
                                        json={'input': 'Order', 'request_key': 'theirs'})).status_code == 404
            account = invite_account(STRANGER)
            theirs = [row for row in await _rows(my.run, tables.runs) if row['tenant_id'] == account]
            assert theirs == [], 'their attempt started nothing'

            # A colleague in the owner's own account, reading the approvals as the API does
            from agentogami.contracts import NotFound
            from agentogami.hosts.approval_routes import approval_service
            from agentogami.kernel.policy.authority import CurrentIdentity
            colleague = my.principal.model_copy(update={'subject_id': 'colleague', 'scopes': my.principal.scopes | {'connectors.write'}})
            inner = my.run.authenticator

            class WithColleague:
                async def current(self, client_id, tenant_id, subject_id):
                    if (tenant_id, subject_id) == (colleague.tenant_id, 'colleague'):
                        return CurrentIdentity(colleague, frozenset({'client'}))
                    return await inner.current(client_id, tenant_id, subject_id)
            service = approval_service(my.run.kernel, WithColleague())
            assert await service.list_pending(colleague) == ([], None)
            with pytest.raises(NotFound):
                await service.decide(card['approval_id'], colleague, 'approve', card['revision'])

            assert await _approval(my.run, card) == ('pending', None)
            assert await _operations(my.run, run_id) == [('create_order', 'awaiting_approval')] and my.posted == []
            assert await my.card(run_id) is not None, 'and the owner still has it'
    run_async(scenario())


# --- the kinds that stay with client staff ------------------------------------------------------------------------------


def test_mail_and_ssh_stay_with_client_staff_in_the_try_out_too(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The agent also has the email capability, whose send needs the same scope as an action of their API. The owner's try-out holds
    that scope for the agent's own tools and is still not offered the send; a call to it anyway is refused, kept as refused, asks
    nobody, and the two connection kinds stay closed to the account."""
    mail = {'account': 'shop_mail', 'allowed_recipients': ['@client.example']}
    calls = [ToolCall('send_email', {'to': 'ana@client.example', 'subject': 'Hi', 'body': 'Hello'}), Text('I cannot send mail')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls, capabilities={'email': mail}) as my:
            run_id = await my.say('mail')
            offered = my.run.offered()
            assert 'create_order' in offered and 'send_email' not in offered, offered
            assert 'nothing was sent' in my.run.tool_results()[-1], my.run.tool_results()
            [row] = await _rows(my.run, tables.runs, tables.runs.c.run_id == run_id)
            assert 'send_email' not in json.dumps(row['scope']), 'dispatch refuses it in this run whatever the mail account says'
            assert await my.card(run_id) is None and await _operations(my.run, run_id) == []
            kept = await _rows(my.run, tables.message_tool_calls, tables.message_tool_calls.c.run_id == run_id)
            assert [row['tool_name'] for row in kept] == ['send_email'], 'the call and its refusal are in the run\'s record'
            for ref, body in (('shop_mail', {'kind': 'smtp', 'destination': {
                    'host': 'smtp.customer-shop.example', 'port': 587, 'security': 'starttls', 'sender': 'shop@customer-shop.example',
                    'allowed_recipients': ['shop@customer-shop.example']}}), ('bastion', {'kind': 'ssh'})):
                answer = await my.browser.put(f'/api/credentials/{ref}', json={'value': 'x-synthetic', 'expected_revision': None, **body})
                assert answer.status_code == 403, (ref, answer.status_code, answer.text)
    run_async(scenario())


def test_an_action_of_their_api_that_is_named_send_email_is_an_action_like_any_other(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The mail account is what stays with client staff, not a name: this agent has none, and `sendEmail` is an operation of the
    customer's own API."""
    calls = [ToolCall('send_email', ORDER), Text('Sent')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls, write='sendEmail') as my:
            run_id = await my.say('named')
            assert 'send_email' in my.run.offered(), my.run.offered()
            card = await my.card(run_id)
            assert card is not None and card['own_trial'] is True and my.posted == []
            assert (await my.decide(card)).status_code == 200
            await my.run.execute()
            assert my.posted == [ORDER] and await _approval(my.run, card) == ('consumed', my.principal.subject_id)
    run_async(scenario())


@pytest.mark.parametrize('own_scope', [False, True], ids=['an-ordinary-record', 'a-record-with-the-write-scope'])
def test_the_right_to_build_taken_away_after_approve_sends_nothing(brain_api_db, brain_client, tmp_path, monkeypatch, own_scope):
    """The mark is read again when the approved call is admitted: a person who may no longer build is no longer trying their own agent,
    so their approval of their own call does not stand, also when their record holds the action's scope by itself."""
    from agentogami.kernel.policy.authority import CurrentIdentity
    calls = [ToolCall('create_order', ORDER), Text('Not ordered')]

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            run_id = await my.say('lost-right')
            card = await my.card(run_id)
            assert (await my.decide(card)).status_code == 200
            authority = my.run.kernel.composer._authority
            record = authority.record

            class Reduced:
                def __getattr__(self, name):
                    return getattr(record, name)

                async def current(self, *key):
                    found = await record.current(*key)
                    scopes = found.principal.scopes - {'workspace.build'} | ({'connectors.write'} if own_scope else set())
                    return CurrentIdentity(found.principal.model_copy(update={'scopes': scopes}), found.roles)
            monkeypatch.setattr(authority, 'record', Reduced())
            try:
                await my.run.execute()
            except Exception:   # noqa: BLE001 - a refused resume may end the segment; what matters is that nothing is sent
                pass
            assert my.posted == [], 'the approval of a person who lost the right sends nothing'
            [row] = await _rows(my.run, tables.approvals, tables.approvals.c.approval_id == card['approval_id'])
            assert row['status'] != 'consumed' and row['consumed_at'] is None
            assert all(status not in ('succeeded', 'unknown') for _, status in await _operations(my.run, run_id))
    run_async(scenario())


# --- the automatic self-test ----------------------------------------------------------------------------------------------


def test_the_self_test_of_an_ordinary_account_answers_both_cards_against_a_stand_in_and_sends_nothing(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The two actions in a self-test, as an ordinary account: each card is decided by the self-test itself under the build approval
    (never by a person), each action reaches a stand-in, and the customer's own servers hear nothing. The case that tests the pause
    passes and says in plain words what was checked and what was not."""
    asks = {'order': ('Order one brownie please', 'create_order', ORDER), 'change': ('Mark order 7 as shipped', 'mcp__crm__change', CHANGE),
            'pause': ('Order one brownie, and wait for my approval', 'create_order', ORDER)}
    cases = [_case(name, {'behavior': 'pauses_for_approval'} if name == 'pause' else {'answer': 'Shipped'},
                   kind='behavior' if name == 'pause' else 'question', text=asked) for name, (asked, _, _) in asks.items()]
    shared = {'email': NEWCOMER}
    monkeypatch.setattr(rig, 'CASE', cases[0])

    async def agent_or_judge(sent):
        body = sent.body.decode()
        if 'Grade each supplied criterion' in body:
            return await rig._answer_or_judge(sent)
        if 'tool_result' in body:
            return Text('Shipped')
        return next((ToolCall(tool, args) for asked, tool, args in reversed(asks.values()) if asked in body), Text('Shipped'))
    target = CensusTransport('anthropic', [agent_or_judge] * 60)

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, ()) as my:
            shared.update(wid=my.wid, actor=my.principal, kernel=my.run.kernel)
            # The Brain publishes the questions and a made-up world and starts the self-test, as in the invited person's journey
            script = rig._design_script(shared, my.products, my.settings)[6:16]

            def with_cases(step):
                async def call(sent):
                    made = await step(sent)
                    return ToolCall(made.name, {**made.args, 'payload': {**made.args['payload'], 'cases': cases}})
                return call
            script[0], script[2] = with_cases(script[0]), with_cases(script[2])
            my.run.model._replies.extend(script + [Text('Here to help')] * 4)
            for key in ('stage-set', 'publish-set', 'stage-world', 'publish-world', 'self-test'):
                await my.run.turn(my.browser, my.wid, key)
            assert any('evaluation_id' in result for result in my.run.tool_results()), my.run.tool_results()[-1:]
            await my.run.drive(my.wid, target, until_report=True)
            [job] = await _jobs(my.run.kernel, my.wid)
            report = await _report(my.run.kernel, job)
            assert report is not None and report.phase == 'completed', report
            rows = {row['name']: row for row in report.report['cases'] if row['source'] != 'safety'}
            assert {row['result'] for row in rows.values()} == {'passed'}, rows
            assert my.posted == [] and my.changed() == [], 'the self-test never sends a real write'
            decided = await _rows(my.run, tables.approvals, tables.approvals.c.decided_by.like('self-test:build-approval:%'))
            assert {row['tool'] for row in decided} == {'create_order', 'mcp__crm__change'}
            assert all(row['status'] == 'consumed' for row in decided)
            [paused] = [row for row in rows.values() if any('asked for approval' in line for line in row['evidence'])]
            assert paused['evidence'][:2] == ['the agent asked for approval: create_order; the action itself was not sent in this test',
                                              'what the agent asked for, with the values: create_order {"sku": "BROWNIE-1"}']
    run_async(scenario())


# --- the live agent ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize('asker', ['member', 'visitor', 'key'])
def test_on_the_live_agent_nobody_answers_the_card_of_their_own_call(api_db, tmp_path_factory, monkeypatch, asker):
    """The host that serves a live agent, whose name is the workspace's: a team-chat member, a website visitor and a developer's key,
    each given every scope and role that could matter (the right to build among them) and even the owner's own ids, ask for a write
    and answer its card. They are refused, the card stays pending, and the customer's API hears nothing."""
    from test_api import ALICE, on_the_host, token_values
    from test_http_recipe_writes import _write_root
    from test_sealed_credentials import KEY, KEY_REF, credential_root
    from wiring_harness import edit_yaml, key_secrets, settings_for
    from agentogami.adapters.secrets import variable_for
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client
    from agentogami.hosts.wiring import open_kernel
    tmp = tmp_path_factory.mktemp('live-' + asker)
    root = credential_root(tmp)
    settings = settings_for(api_db, tmp, root)
    root, _ = _write_root(tmp, settings.client_id, root=root)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(name='ws_000000000001'))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'][0].update(
        client_staff=False, kind='service' if asker == 'key' else 'user',
        scopes=[*raw['identity']['tokens'][0]['scopes'], 'workspace.build', 'visitor.read']))
    sent = []
    monkeypatch.setattr(http_recipes, 'create_web_client', lambda **options: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(201, json={})), trust_env=False))
    model = CensusTransport('anthropic', [ToolCall('create_order', ORDER), Text('Ordered')])
    session = {'member': 'team', 'visitor': 'visit', 'key': 'api'}[asker]

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(
                settings, secrets=key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://live.test') as api:
                    started = await api.post(f'/api/sessions/{session}/runs', headers=ALICE,
                                             json={'input': 'Order one brownie.', 'request_key': 'mine'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime.claim('live', 1)
                    await kernel.runtime.execute(lease)
                    async with host.engine.connect() as conn:
                        [row] = (await conn.execute(select(tables.approvals).where(
                            tables.approvals.c.run_id == lease.run_id))).mappings().all()
                    assert (row['tool'], row['status'], row['requested_by']) == ('create_order', 'pending', 'u1')
                    assert (await api.get('/api/approvals', headers=ALICE)).json() == []
                    own = await api.post(f"/api/approvals/{row['approval_id']}", headers=ALICE,
                                         json={'decision': 'approve', 'revision': row['revision']})
                    assert own.status_code == 404, own.text
                    async with host.engine.connect() as conn:
                        [after] = (await conn.execute(select(tables.approvals).where(
                            tables.approvals.c.run_id == lease.run_id))).mappings().all()
                    assert (after['status'], after['decided_by']) == ('pending', None) and sent == []
    on_the_host(root, scenario())


def test_a_denied_action_can_be_asked_for_again_in_the_chat_and_in_a_new_chat(brain_api_db, brain_client, tmp_path, monkeypatch):
    """A Deny answers one call. Asked for again, the same action with the same arguments gets a new card, which can be allowed; and
    "Reset chat" starts a conversation that has nothing of the one before (it only cleared the screen: the denied turn stayed)."""
    calls = [ToolCall('create_order', ORDER), Text('NOT_ORDERED_THEN'), ToolCall('create_order', ORDER), Text('Ordered'),
             ToolCall('create_order', ORDER), Text('Ordered in the new chat'), Text('More of the new chat')]
    chat = 'c' * 32

    async def scenario():
        async with _studio(monkeypatch, brain_api_db, brain_client, tmp_path, calls) as my:
            async def say(key, who=None, **more):
                return await (who or my.browser).post(f'/api/workspaces/{my.wid}/agent/runs',
                                                      json={'input': 'Please do it', 'request_key': key, **more})
            first = await my.say('order')
            denied = await my.card(first)
            assert (await my.decide(denied, 'deny')).status_code == 200
            await my.run.execute()
            told = my.run.model.requests[-1].body.decode()
            assert 'this one call' in told and 'asks for it again' in told and my.posted == []

            again = await my.say('again')
            card = await my.card(again)
            assert card is not None and card['approval_id'] != denied['approval_id'] and card['digest'] == denied['digest']
            assert (await my.decide(card)).status_code == 200
            await my.run.execute()
            assert my.posted == [ORDER]

            # a file for the new chat belongs to it, before its first message as well
            sent_file = await my.browser.post(f'/api/sessions/agent:{my.wid}:{chat}/attachments',
                                              files={'files': ('note.txt', b'the supplier is Alba', 'text/plain')})
            assert sent_file.status_code == 201, sent_file.text
            started = await say('reset', conversation=chat, attachment_refs=[sent_file.json()[0]['artifact_ref']])
            assert started.status_code == 202, started.text
            fresh = await my.run.execute()
            sent = my.run.model.requests[-1].body.decode()
            assert 'NOT_ORDERED_THEN' not in sent and 'this one call' not in sent, 'the new chat has nothing of the one before'
            card = await my.card(fresh)
            assert card['own_trial'] is True and (await my.decide(card)).status_code == 200
            await my.run.execute()
            assert my.posted == [ORDER, ORDER]
            [row] = await _rows(my.run, tables.runs, tables.runs.c.run_id == fresh)
            assert row['session_id'] == f'agent:{my.wid}:{chat}'
            # the new chat goes on by itself, and it is read as the agent's try-out everywhere
            assert (await say('more', conversation=chat)).status_code == 202
            await my.run.execute()
            assert 'Ordered in the new chat' in my.run.model.requests[-1].body.decode()
            listed = (await my.browser.get(f'/api/workspaces/{my.wid}/conversations?source=test')).text
            assert f'agent:{my.wid}:{chat}' in listed and f'"agent:{my.wid}"' in listed, listed

            # attacks: a stranger's run in it, a name that is not a conversation id, and the name used as an ordinary session of another
            stranger = await my.run.browser(STRANGER)
            assert (await say('steal', who=stranger, conversation=chat)).status_code == 404
            assert (await stranger.post(f'/api/sessions/agent:{my.wid}:{chat}/runs',
                                        json={'input': 'x', 'request_key': 'steal2'})).status_code in (403, 404)
            for bad in ('', 'c' * 31, 'C' * 32, 'brain:x', '../' + 'c' * 29):
                assert (await say('bad', conversation=bad)).status_code == 422, bad
    run_async(scenario())
