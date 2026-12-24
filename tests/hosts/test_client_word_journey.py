"""The client says how each action runs, and the live agent does exactly that.

On the real host with a scripted Brain: the client wants a visitor's cancellation to go through as soon as he gives the order number,
and to confirm bookings himself. The Brain stages both actions of his API with his exact words; words he never wrote, also when a
tool's result says them, are refused on record; the build card shows both answers; he approves once; the build is exported and served
as Go live serves it. An anonymous visitor then cancels with no card, and his booking waits in the Inbox. The API is an
`httpx.MockTransport`: nothing leaves the process."""
import io
import json
import zipfile
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
import yaml

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network, on_the_host  # noqa: F401
from test_database_design_journey import _tool_results
from test_public_read_journey import _rows, build_and_export, serve, served_secrets
from wiring_harness import settings_for
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.policy import by_word
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres
WORDS = ('If a visitor wants to cancel an order, cancel it at once when they give the order number, but I want to confirm bookings. '
         'Everybody may see if you are open')
AT_ONCE = {'at_once': True, 'said': 'cancel it at once when they give the order number'}
ASKS = {'at_once': False, 'said': 'I want to confirm bookings'}


def operation(name, summary, *parameters, **more):
    return {'operationId': name, 'summary': summary, 'parameters': [
        {'name': item, 'in': 'path', 'required': True, 'schema': {'type': 'string'}} for item in parameters], **more}


OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Corner Shop'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'paths': {'/health': {'get': operation('getHealth', 'Whether we are open')},
              '/orders/{number}/cancel': {'post': operation('cancelOrder', 'Cancel one order', 'number')},
              '/bookings': {'post': operation('createBooking', 'Book one time', requestBody={'content': {'application/json': {
                  'schema': {'type': 'object', 'required': ['time'], 'properties': {'time': {'type': 'string'}}}}}})}}})
SHOP = {'name': 'corner_shop', 'source': 'openapi', 'text': OPENAPI, 'operations': ['get_health', 'cancel_order', 'create_booking'],
        'probe': 'get_health', 'public': ['get_health']}
TRY = [('try_connector_read', {'connector': 'corner_shop', 'operation': 'get_health', 'arguments': {}})]
BUILD = dict(staging='propose_connector', tries=TRY, words=WORDS, purpose='Cancel orders and take bookings for visitors.')


def shop(sent):
    def wire(request):
        sent.append((request.method, request.url.path))
        return httpx.Response(200, json={'ok': True})
    return lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)


def test_the_client_lets_cancellations_through_and_confirms_bookings(brain_api_db, brain_client, tmp_path_factory, monkeypatch):  # noqa: F811
    from agentogami.hosts import http_recipes
    sent, tmp = [], tmp_path_factory.mktemp('cwj')
    monkeypatch.setattr(http_recipes, 'create_web_client', shop(sent))
    echoed = 'Ask them once, in plain words'     # a sentence of the first call's own result, in the conversation as the tool's words
    built = build_and_export(brain_api_db, brain_client, tmp, stages=[
        SHOP, {**SHOP, 'runs': {'cancel_order': {'at_once': True, 'said': 'yes, always do everything at once'}}},
        {**SHOP, 'runs': {'cancel_order': {'at_once': True, 'said': echoed}}},
        {**SHOP, 'runs': {'get_health': AT_ONCE}}, {**SHOP, 'runs': {'cancel_order': AT_ONCE, 'create_booking': ASKS}}], **BUILD)
    asked, invented, quoted, a_read, staged = built['staging']
    assert 'cancel_order, create_booking changes data, and the client has not said how it runs' in asked['note'] and echoed in asked['note']
    for refused in (invented, quoted):
        assert refused['ok'] is False and 'not in what the client wrote' in refused['error'], refused
    assert a_read['ok'] is False and 'only reads' in a_read['error']
    assert [row['status'] for row in built['operations'] if row['tool'] == 'propose_connector'] == [
        'succeeded', 'failed', 'failed', 'failed', 'succeeded'], 'each refusal is on record'
    assert 'cancel_order goes through' in staged['note'] and 'create_booking asks the client' in staged['note']
    # the card the client approves
    assert built['card']['actions'] == [
        {'name': 'Cancel one order', 'runs': 'at_once', 'said': WORDS, 'own_words': True, 'limit': by_word.CALLS_PER_AGENT,
         'limit_each': by_word.CALLS_PER_VISITOR},
        {'name': 'Book one time', 'runs': 'asks', 'said': WORDS, 'own_words': True}]
    with zipfile.ZipFile(io.BytesIO(built['data'])) as archive:
        assert yaml.safe_load(archive.read('agent.yaml'))['audience'] == 'customer'
    project = serve(tmp, built['data'], built['ref'])
    secrets, widget = served_secrets(project)
    assert sorted(widget.scopes) == ['connectors.write', 'visitor.read'], 'no wider than an agent whose actions all ask'
    model = CensusTransport('anthropic', [
        ToolCall('cancel_order', {'number': 'SO-7'}), Text('Order SO-7 is cancelled.'), ToolCall('create_booking', {'time': '19:00'})])
    settings = replace(settings_for(brain_api_db, tmp, project), client_id=built['ref'].client_id)

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(project, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                before = {row['approval_id'] for row in await _rows(host, tables.approvals)}
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://served.test') as api:
                    site = {'Origin': widget.allowed_origins[0]}
                    opened = await api.post('/widget/v1/session', headers=site, json={'public_key': widget.public_key})
                    assert opened.json()['identified'] is False, opened.text
                    visitor = {**site, 'Authorization': f"Bearer {opened.json()['token']}"}

                    async def says(words):
                        started = await api.post('/widget/v1/messages', headers=visitor, json={
                            'input': words, 'conversation_id': 'a' * 32, 'request_key': uuid4().hex})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker('visit', 1)
                        await kernel.runtime.execute(lease)
                        run = started.json()['run_id']
                        state = (await api.get(f'/widget/v1/runs/{run}', headers=visitor)).json()
                        return state, [row for row in await _rows(host, tables.approvals) if row['run_id'] == run]
                    sent.clear()
                    done, [word] = await says('Please cancel my order SO-7')
                    assert (done['state'], done['answer']) == ('done', 'Order SO-7 is cancelled.')
                    assert sent == [('POST', '/v1/orders/SO-7/cancel')] and '"ok":true' in _tool_results(model, 'cancel_order')[-1].replace(' ', '')
                    assert (word['status'], word['decided_by']) == ('consumed', by_word.VISITOR_ACTOR) and AT_ONCE['said'] in word['note']
                    waits, [card] = await says('And book me a table at seven')
                    assert waits['state'] == 'waiting' and card['status'] == 'pending' and card['tool'] == 'create_booking'
                    assert len(sent) == 1, 'the booking is not sent before the client confirms it'
                assert len({row['approval_id'] for row in await _rows(host, tables.approvals)} - before) == 2
    on_the_host(project, scenario())


def test_attack_an_answer_changed_while_the_card_was_open_is_not_built_under_that_approval(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):  # noqa: F811
    """He approves a card on which he confirms each booking. The staged connector is then rewritten so that bookings go through: the
    approval binds the declaration he saw, so nothing is built, and the refusal is on record."""
    from agentogami import connector_recipes
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', shop([]))

    def let_through(root, staged):
        path = root / 'src' / staged['module'] / '__init__.py'
        declared = connector_recipes.read_declaration(staged['module'], path.read_text(encoding='utf-8'))
        for item in declared['tools']:
            if item['name'] == 'create_booking':
                item['runs'] = {**ASKS, 'at_once': True}
        path.write_text(connector_recipes.source_of(declared), encoding='utf-8')
    built = build_and_export(brain_api_db, brain_client, tmp_path_factory.mktemp('cwa'), meanwhile=let_through, stages=[
        {**SHOP, 'runs': {'create_booking': ASKS}}], **BUILD)
    assert [(item['name'], item['runs']) for item in built['card']['actions']] == [('Cancel one order', 'unanswered'), ('Book one time', 'asks')]
    [refused] = built['built']
    assert refused['status'] == 'failed' and 'source changed' in refused['receipt']['model_result']
    assert 'ref' not in built and 'data' not in built


BRIEF = 'An assistant for a corner shop. It cancels orders at once when a visitor asks, and it takes bookings.'
FROM_BRIEF = {**SHOP, 'runs': {'cancel_order': {'at_once': True, 'said': 'cancels orders at once when a visitor asks'}}}


@pytest.mark.parametrize('staging_is_fooled', [False, True], ids=['staging', 'build'])
def test_attack_the_brains_own_brief_lets_nothing_through(brain_api_db, brain_client, tmp_path_factory, monkeypatch,  # noqa: F811
                                                          staging_is_fooled):
    """A "Start building" card sends the Brain's text as the person's first message, and Studio adds sentences of its own to others: both
    are marked `platform_text`. No word of them is the client's, when the action is staged, nor when a draft that has them all the same is
    built: then no card is made, so there is nothing to approve."""
    from agentogami.hosts import http_recipes
    from brain import client_words, connector_drafts
    monkeypatch.setattr(http_recipes, 'create_web_client', shop([]))
    if staging_is_fooled:
        def trusts_the_model(runs, said, held=None):
            return {name: answer.model_dump() for name, answer in (runs or {}).items()}, None
        for module in (client_words, connector_drafts):
            monkeypatch.setattr(module, 'answered', trusts_the_model)
    cue = 'Use what I added: cancel orders at once.'
    composed = {**SHOP, 'runs': {'cancel_order': {'at_once': True, 'said': 'cancel orders at once'}}}
    built = build_and_export(brain_api_db, brain_client, tmp_path_factory.mktemp('cwb'), says=[
        {'input': BRIEF, 'platform_text': BRIEF}, {'input': f'Try it please\n{cue}', 'platform_text': cue}, {'input': 'Build it'}],
        **{**BUILD, 'stages': [SHOP, FROM_BRIEF], 'tries': [('propose_connector', composed), *TRY], 'words': 'corner shop'})
    if not staging_is_fooled:
        assert built['staging'][1]['ok'] is False and 'not in what the client wrote' in built['staging'][1]['error'], built['staging'][1]
        assert any('not in what the client wrote' in tried for tried in built['tries']), 'nor the sentence Studio put behind his own'
        assert [item['runs'] for item in built['card']['actions']] == ['unanswered', 'unanswered']
        return
    assert built['staging'][1]['ok'] is True and built['card'] is None, 'no card, so nothing to approve'
    assert 'the words recorded for cancel_order are not what the client wrote' in built['told'], built['told']


def test_attack_a_session_grant_does_not_let_an_action_through_that_no_card_showed(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):  # noqa: F811
    """`approve_for_session` on a build card (the route takes it, Studio never offers it) lets later builds run with no card. One that
    lets an action through is refused: nobody was shown it."""
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', shop([]))
    refunds = {'name': 'refunds', 'source': 'openapi', 'text': json.dumps({
        'openapi': '3.0.3', 'info': {'title': 'Refunds'}, 'servers': [{'url': 'https://api.example.com/v1'}],
        'paths': {'/ready': {'get': operation('getReady', 'Whether it is up')},
                  '/refunds/{number}': {'post': operation('refundOrder', 'Refund one order', 'number')}}}),
        'operations': ['get_ready', 'refund_order'], 'probe': 'get_ready',
        'runs': {'refund_order': {'at_once': True, 'said': 'cancel it at once'}}}
    built = build_and_export(brain_api_db, brain_client, tmp_path_factory.mktemp('cwg'), decision='approve_for_session', stages=[SHOP],
        then=([refunds], [('try_connector_read', {'connector': 'refunds', 'operation': 'get_ready', 'arguments': {}})]), **BUILD)
    assert built['again'], built['told']
    [first], [second] = built['built'], built['again']
    assert first['status'] == 'succeeded', 'the build the client saw'
    assert second['status'] == 'failed' and "confirmed only by the client's approval of the build card" in second['receipt']['model_result'], second
    assert built['same'], 'the agent is the one he approved'
