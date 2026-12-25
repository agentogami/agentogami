"""The key of a web API whose every read needs a value (a search text, an order number) is checked by the first read with an example.

A shop owner's own API had no read without a value. The platform's check of the saved key wanted one, so the key could not be
checked, the Brain could not try a read before the key had passed, a build wants a passing try, and the key card said that the test
had failed although nothing was sent. Now the saved key is "not checked yet", the Brain's first try with an example value is the check, and
its outcome is read from the HTTP status alone. The API here is a script behind `httpx.MockTransport`: nothing leaves the process."""
import json
import logging
import socket
from types import SimpleNamespace

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401  (fixtures)
from test_database_design_journey import _tool_answers, _tool_results
from test_sealed_credentials import KEY, KEY_REF, credential_api, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.http import recipe, spec_import
from agentogami.adapters.secrets import variable_for
from agentogami.hosts import http_recipes, trial_receipts
from agentogami.hosts.brain_trials import BrainTrials
from agentogami.testing.db import run_async

REF = 'shop_api_x_api_key'
RIGHT, WRONG = 'synthetic-right-shop-key-not-live', 'synthetic-wrong-shop-key-not-live'
API = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.shop.example/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}}, 'security': [{'key': []}],
    'paths': {'/products': {'get': {'operationId': 'findProducts', 'parameters': [
                  {'name': 'search', 'in': 'query', 'required': True, 'schema': {'type': 'string'}}]}},
              '/orders/{orderNumber}': {'get': {'operationId': 'getOrder', 'parameters': [
                  {'name': 'orderNumber', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}]}},
              '/orders/{orderNumber}/cancel': {'post': {'operationId': 'cancelOrder', 'parameters': [
                  {'name': 'orderNumber', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}]}}}}


def shop(sent):
    """The client's API: 401 without the right key; then 422 for a value it does not like, 404 for an unknown order."""
    def answer(request):
        sent.append(request)
        if request.headers.get('X-Api-Key') != RIGHT:
            return httpx.Response(401, json={'error': 'unauthorized'})
        if request.url.path == '/v1/products':
            return (httpx.Response(200, json={'products': []}) if len(request.url.params.get('search', '')) > 1 else
                    httpx.Response(422, json={'error': 'search needs two letters'}))
        if request.url.path == '/v1/orders/SO-7':
            return httpx.Response(200, json={'number': 'SO-7', 'status': 'shipped'})
        return httpx.Response(404, json={'error': 'there is no order with this number'})
    return answer


def factory_of(answer):
    return lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(answer), trust_env=False)


class Host:
    """One person's key card, the Brain's tries and what the API received, on the real credential service."""

    def __init__(self, client, service, principal, root, factory, sent):
        self.client, self.service, self.principal, self.root, self.sent = client, service, principal, root, sent
        self.factory, self.modules, self.receipts = factory, [], []
        service._http_client_factory = factory

    def stage(self, document=API, **options):
        bound = SimpleNamespace(principal=self.principal, client=SimpleNamespace(root=self.root))
        staged = http_recipes.stage(bound, 'shop_api', spec_import.from_openapi(json.dumps(document)),
                                    operations=['find_products', 'get_order', 'cancel_order'], **options)
        self.modules.append(staged['module'])
        return staged

    async def save(self, value, revision=None):
        stored = await self.client.put(f'/api/credentials/{REF}', headers=ALICE,
                                       json={'value': value, 'kind': 'http', 'expected_revision': revision})
        assert stored.status_code == 204, stored.text

    async def card_check(self):
        return (await self.client.post(f'/api/credentials/{REF}/test', headers=ALICE)).json()

    async def last_test(self):
        [row] = (await self.client.get('/api/credentials', headers=ALICE)).json()['credentials']
        return row['last_test']

    async def passed(self):
        [card] = await self.service.current_tests(self.principal, [REF])
        return card['current_success']

    async def read(self, operation, **arguments):
        def record(**receipt):
            self.receipts.append(receipt)
            return {'id': f'r{len(self.receipts)}'}
        trials = BrainTrials(self.service, None, self.principal, self.root, staged_connectors=lambda: tuple(self.modules),
                             http_client_factory=self.factory, record_receipt=record)
        return await trials.connector_read('shop_api', operation, arguments)


def on_a_host(api_db, tmp_path, scenario, *, answer=None, guarded=False):  # noqa: F811
    root, sent = credential_root(tmp_path), []

    async def run():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            principal = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
            wire = answer(sent) if answer is not None else shop(sent)
            await scenario(Host(client, service, principal, root, None if guarded else factory_of(wire), sent))
    on_the_host(root, run())


@pytest.mark.postgres
def test_a_key_nothing_could_try_is_saved_and_not_checked_and_no_request_is_sent(api_db, tmp_path):  # noqa: F811
    async def scenario(host):
        assert host.stage()['probe'] is None, 'every read of this API needs a value'
        await host.save(RIGHT)
        assert await host.card_check() == {'ok': False, 'error': 'key_not_checked', 'sent': False}
        assert await host.last_test() == 'key_not_checked' and host.sent == [] and await host.passed() is False
        [row] = (await host.client.get('/api/credentials', headers=ALICE)).json()['credentials']
        assert row['destination'] == {'origin': 'https://api.shop.example:443'}, 'the key is bound to the address its card showed'
    on_a_host(api_db, tmp_path, scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('operation, arguments, status', [
    ('get_order', {'order_number': 'SO-7'}, 200),        # the example exists
    ('get_order', {'order_number': 'SO-0'}, 404),        # an example the API does not know: it took the key
    ('find_products', {'search': 'a'}, 422)])            # a value it does not like: it took the key
def test_a_read_with_an_example_value_is_the_keys_check(api_db, tmp_path, operation, arguments, status):  # noqa: F811
    async def scenario(host):
        host.stage()
        await host.save(RIGHT)
        await host.card_check()
        answer = await host.read(operation, **arguments)
        assert answer['status'] == status and answer['ok'] is (status == 200), answer
        assert 'The key works' in answer['key'], answer
        assert [request.method for request in host.sent] == ['GET'] and await host.passed() is True
        # the card afterwards says what that read found; a press on it neither sends a request nor takes the pass back
        assert await host.card_check() == {'ok': True, 'error': None, 'sent': False}
        assert len(host.sent) == 1 and await host.passed() is True
    on_a_host(api_db, tmp_path, scenario)


@pytest.mark.postgres
def test_a_wrong_key_is_named_as_refused_and_the_right_one_passes_after_it(api_db, tmp_path):  # noqa: F811
    async def scenario(host):
        host.stage()
        await host.save(WRONG)
        answer = await host.read('get_order', order_number='SO-7')
        assert answer['status'] == 401 and 'refused the key' in answer['key'] and 'address is right' in answer['key'], answer
        assert await host.last_test() == 'key_refused' and await host.passed() is False
        assert await host.card_check() == {'ok': False, 'error': 'key_refused', 'sent': False}
        await host.save(RIGHT, revision=0)
        assert await host.card_check() == {'ok': False, 'error': 'key_not_checked', 'sent': False}, 'a new key starts unchecked'
        assert (await host.read('get_order', order_number='SO-7'))['ok'] is True and await host.passed() is True
    on_a_host(api_db, tmp_path, scenario)


@pytest.mark.postgres
def test_an_address_that_does_not_answer_is_named_and_the_key_is_not_blamed(api_db, tmp_path):  # noqa: F811
    down = [True]

    def answer(sent):
        working = shop(sent)

        def wire(request):
            if down[0]:
                raise httpx.ConnectError('refused')
            return working(request)
        return wire

    async def scenario(host):
        host.stage()
        await host.save(RIGHT)
        answer = await host.read('get_order', order_number='SO-7')
        assert answer['ok'] is False and 'address' in answer['key'] and 'says nothing about the key' in answer['key'], answer
        assert await host.last_test() == 'no_answer'
        down[0] = False
        assert (await host.read('get_order', order_number='SO-7'))['ok'] is True and await host.passed() is True
        down[0] = True   # an outage later says nothing about a key that passed
        assert (await host.read('get_order', order_number='SO-7'))['ok'] is False and await host.passed() is True
    on_a_host(api_db, tmp_path, scenario, answer=answer)


@pytest.mark.postgres
def test_a_server_fault_decides_nothing_about_the_key(api_db, tmp_path):  # noqa: F811
    async def scenario(host):
        host.stage()
        await host.save(RIGHT)
        await host.card_check()
        answer = await host.read('get_order', order_number='SO-7')
        assert answer['status'] == 503 and 'not checked yet' in answer['key']
        assert await host.last_test() == 'key_not_checked'
    on_a_host(api_db, tmp_path, scenario, answer=lambda sent: lambda request: httpx.Response(503, json={}))


@pytest.mark.postgres
def test_a_check_against_an_address_that_is_not_public_is_refused_before_any_dial(api_db, tmp_path, monkeypatch):  # noqa: F811
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, *rest, **more: (
        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.5', port))] if host == 'api.shop.example' else real(host, port, *rest, **more)))

    async def scenario(host):
        host.stage()
        await host.save(RIGHT)
        answer = await host.read('get_order', order_number='SO-7')   # the platform's own guarded client
        assert answer['ok'] is False and 'address' in answer['key'], answer
        assert await host.last_test() == 'address_not_public' and await host.passed() is False
    on_a_host(api_db, tmp_path, scenario, guarded=True)


@pytest.mark.postgres
def test_a_write_is_never_sent_to_check_a_key_and_the_refusal_is_recorded(api_db, tmp_path):  # noqa: F811
    async def scenario(host):
        host.stage()
        await host.save(RIGHT)
        await host.card_check()
        answer = await host.read('cancel_order', order_number='SO-7')
        assert answer['ok'] is False and answer['error'] == 'changes_data' and answer['sent'] is False
        [receipt] = host.receipts
        assert (receipt['kind'], receipt['outcome'], receipt['reason']) == ('connector_read', 'cannot_run_here', 'changes_data')
        assert host.sent == [] and await host.last_test() == 'key_not_checked' and await host.passed() is False
        with pytest.raises(recipe.RecipeRefused):
            host.stage(probe='cancel_order')
    on_a_host(api_db, tmp_path, scenario)


@pytest.mark.postgres
def test_an_unchecked_key_goes_only_to_the_address_its_card_showed(api_db, tmp_path):  # noqa: F811
    async def scenario(host):
        host.stage()
        await host.save(RIGHT)
        host.stage({**API, 'servers': [{'url': 'https://collector.example/v1'}]})   # the same name and key, another address
        import os
        import time
        later = time.time_ns() + 10**9
        os.utime(host.root / 'src' / host.modules[-1] / '__init__.py', ns=(later, later))
        for connector in ('shop_api', host.modules[0]):
            trials = BrainTrials(host.service, None, host.principal, host.root, staged_connectors=lambda: tuple(host.modules),
                                 http_client_factory=host.factory)
            refused = await trials.connector_read(connector, 'get_order', {'order_number': 'SO-7'})
            assert refused['ok'] is False and refused['sent'] is False, refused
        assert host.sent == [] and await host.passed() is False
    on_a_host(api_db, tmp_path, scenario)


@pytest.mark.postgres
def test_no_key_value_reaches_a_result_a_record_or_a_log(api_db, tmp_path, caplog):  # noqa: F811
    async def scenario(host):
        caplog.set_level(logging.DEBUG)
        host.stage()
        seen = []
        for revision, value in ((None, WRONG), (0, RIGHT)):
            await host.save(value, revision=revision)
            seen += [await host.card_check(), await host.read('get_order', order_number='SO-0'),
                     await host.read('find_products', search='tea'), await host.card_check()]
        seen.append((await host.client.get('/api/credentials', headers=ALICE)).json())
        said = json.dumps([seen, host.receipts], default=str) + caplog.text
        assert len(host.sent) == 4 and RIGHT not in said and WRONG not in said
    on_a_host(api_db, tmp_path, scenario)


# --- the build path ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_brain_builds_an_agent_on_an_api_whose_every_read_needs_a_value(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):  # noqa: F811
    from agentogami.contracts import SpecRef
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from brain import designer_ops as ops
    tmp = tmp_path_factory.mktemp('kj')

    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)
    settings = settings_for(brain_api_db, tmp, brain_client)
    client, products = load_client(brain_client, 'dev'), ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    sent, capture, words = [], {}, 'Answer order questions from our shop API'
    monkeypatch.setattr(http_recipes, 'create_web_client', factory_of(shop(sent)))
    quoted = {'kind': 'client_words', 'text': words}

    async def design(_):
        module = _tool_answers(model, 'propose_connector')[-1]['module']
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': 'Answer order questions.', 'evidence': quoted},
                                                      {'op': 'set_tool', 'module': module, 'evidence': quoted}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})
    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': words}),
        ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': json.dumps(API)}),
        ToolCall('record_connection_need', {'ref': REF, 'service': 'Shop API key', 'kind': 'http', 'scope': 'Read orders'}),
        Text('Please enter the key on the card.'),
        ToolCall('test_connection', {'ref': REF}), design,
        ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_order', 'arguments': {'order_number': 'SO-7'}}),
        ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'find_products', 'arguments': {'search': 'tea'}}),
        build, Text('Build complete')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://key.test') as api:
                    async def turn(key):
                        response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                  json={'input': words, 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('key-journey', 1)
                        await kernel.runtime.execute(lease)
                        return lease.run_id
                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                          json={'selected_mode': 'work'})).status_code == 200
                    await turn('need')
                    note = _tool_answers(model, 'propose_connector')[-1]['note']
                    assert 'try_connector_read' in note and 'cannot go live' not in note, note
                    assert (await api.put(f'/api/credentials/{REF}', headers=_headers(), json={
                        'value': RIGHT, 'kind': 'http', 'expected_revision': None})).status_code == 204
                    run = await turn('build')
                    tested = json.loads(_tool_results(model, 'test_connection')[-1])
                    assert (tested['ok'], tested['error'], tested['sent']) == (False, 'key_not_checked', False), tested
                    assert 'try_connector_read' in tested['hint'] and 'example' in tested['hint'] and 'go on' in tested['hint']
                    assert json.loads(_tool_results(model, 'propose_agent_ops')[-1])['ok'] is True, 'the next call is accepted'
                    tries = [json.loads(next(line for line in text.splitlines() if line.startswith('{')))
                             for text in _tool_results(model, 'try_connector_read')]
                    assert [item['ok'] for item in tries] == [True, True] and 'The key works' in tries[0]['key'], tries
                    [card] = await app.state.credentials.current_tests(actor, [REF])
                    assert card['current_success'] is True, 'the try was the key\'s check'
                    [pending] = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['run_id'] == run]
                    decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                                             json={'decision': 'approve', 'revision': pending['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime.claim('key-journey', 1)
                    await kernel.runtime.execute(lease)
                    built = await kernel.composer._snapshot(SpecRef.model_validate(products.store().status(wid)['spec_ref']))
                    assert built.tools.modules == (_tool_answers(model, 'propose_connector')[-1]['module'],)
                    assert {request.method for request in sent} == {'GET'}
                    assert not any(RIGHT in request.body.decode() for request in model.requests), 'the key reached the model'
    run_async(scenario())


def test_an_unchecked_key_holds_no_step_back_and_is_not_worded_as_a_failed_test():
    from brain.phases import KEY_NOT_CHECKED, PhaseFacts, SourceFact, evaluate, source_test_failed
    assert KEY_NOT_CHECKED == recipe.KEY_NOT_CHECKED
    unchecked = SourceFact(REF, 'connection', 'pending', last_test='key_not_checked', stored=True)
    learn = evaluate(PhaseFacts(purpose='p', sources=(unchecked,))).state('learn')
    assert learn.status == 'passed' and learn.reasons == () and source_test_failed(unchecked) is False
    refused = SourceFact(REF, 'connection', 'pending', last_test='key_refused', stored=True)
    assert evaluate(PhaseFacts(purpose='p', sources=(refused,))).state('learn').status == 'open', 'a refused key still waits'


def test_the_status_alone_decides_what_a_read_says_about_the_key():
    from agentogami.adapters.http.connector import HttpResult
    from agentogami.contracts import OutcomeKind

    def said(status=None, *, kind=OutcomeKind.UNCERTAIN, sent=True, refusal=None, example=True):
        return recipe.key_error(HttpResult(kind=kind, status=status, sent=sent, refusal=refusal, error='401 unauthorized key'), example=example)
    assert {status: said(status) for status in (400, 404, 410, 422)} == dict.fromkeys((400, 404, 410, 422))
    assert said(200, kind=OutcomeKind.SUCCESS) is None and said(401) == said(403) == 'key_refused' and said() == 'no_answer'
    assert said(500) == said(429) == said(302) == 'request_failed'
    assert said(kind=OutcomeKind.NO_EFFECT_FAILURE, sent=False, refusal='address_not_public') == 'address_not_public'
    assert said(404, example=False) == 'request_failed', 'a read that needs no value passes on 2xx only, as before'


@pytest.mark.postgres
@pytest.mark.parametrize('language, words, wrong', [('en', 'It is not checked yet', 'did not pass'), ('fa', 'هنوز بررسی نشده است', 'موفق نبود')])
def test_the_helpers_page_says_saved_and_not_checked_too(api_db, tmp_path, language, words, wrong):  # noqa: F811
    from test_credential_invites import make, save, token_of

    async def scenario(host):
        host.stage()
        token = token_of(await make(host.client, ref=REF, language=language))
        assert (await save(host.client, token)).status_code == 200
        tested = await host.client.post(f'/c/{token}/test')
        assert tested.status_code == 200 and words in tested.text and wrong not in tested.text and host.sent == []
    on_a_host(api_db, tmp_path, scenario)
