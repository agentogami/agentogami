"""W7a (B1-02, (1), (2)): a connector recipe is a working read tool of the agent that lists its module.

The agent's host reads the generated module inertly, resolves the owner's stored key host-side at each call and sends one
GET through the HTTP kit; the key's test is the recipe's own probe, recorded on the credential like a database test. The
API is an `httpx.MockTransport`: nothing leaves the process."""
import json

import httpx
import pytest
from sqlalchemy import text

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.http import recipe, spec_import
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import EffectClass, SpecRejected
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres

API_KEY = 'synthetic-shop-api-key-w7a-not-live'
OPENAPI = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/account': {'get': {'operationId': 'getAccount', 'summary': 'The account of the key'}},
              '/orders/{orderId}': {'get': {'operationId': 'getOrder', 'summary': 'One order',
                  'parameters': [{'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]}}},
}


def _connector(root, client_id):
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api',
        owner={'client_id': client_id, 'tenant_id': 't1', 'subject_id': 'u1'}, probe='get_account')
    module = recipe.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    return declaration, module


@pytest.mark.parametrize('change', ['none', 'tampered-source'])
def test_a_connector_module_is_a_read_tool_that_sends_the_owners_key_host_side(api_db, tmp_path_factory, monkeypatch,
                                                                                 change):
    tmp_path = tmp_path_factory.mktemp('hr')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    declaration, module = _connector(root, settings.client_id)
    if change == 'tampered-source':
        path = root / 'src' / module / '__init__.py'
        path.write_text(path.read_text(encoding='utf-8').replace('api.example.com', 'attacker.example.com'),
                        encoding='utf-8')
    sent = []

    def wire(request):
        sent.append(request)
        if request.url.path == '/v1/account':
            return httpx.Response(200 if request.headers.get('X-Api-Key') == API_KEY else 401, json={'name': 'Shop'})
        return httpx.Response(200, json={'id': 42, 'status': 'open', 'echo': request.headers.get('X-Api-Key')})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)

    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', factory)
    model = CensusTransport('anthropic', [ToolCall('get_order', {'order_id': 42}), Text('Order 42 is open.')])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            if change == 'tampered-source':
                with pytest.raises(SpecRejected):
                    async with open_kernel(host, load_client(root, 'dev'), http_client=http):
                        pass
                return
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, _credential_http_client_factory=factory)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                    order = next(tool for tool in tools if tool.name == 'get_order')
                    assert order.effect is EffectClass.READ and set(order.input_model.model_fields) == {'order_id'}
                    stored = await client.put('/api/credentials/shop_api_x_api_key', headers=ALICE,
                        json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})
                    assert stored.status_code == 204, stored.text
                    tested = await client.post('/api/credentials/shop_api_x_api_key/test', headers=ALICE)
                    assert tested.json() == {'ok': True, 'error': None}, 'the recipe probe did not test the stored key'
                    listed = (await client.get('/api/credentials', headers=ALICE)).json()['credentials']
                    assert next(row for row in listed if row['ref'] == 'shop_api_x_api_key')['last_test'] == 'ok'
                    started = await client.post('/api/sessions/shop/runs', headers=ALICE,
                        json={'input': 'Is order 42 open?', 'request_key': 'shop-order'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('shop-order', 1)
                    await kernel.runtime.execute(lease)
                    request = json.loads(model.requests[-1].body)
                    returns = [block for message in request['messages'] for block in message.get('content', [])
                               if isinstance(block, dict) and block.get('type') == 'tool_result']
                    content = returns[-1]['content'][0]['text']
                    assert content.startswith('<untrusted_tool_result source="get_order">'), content[:200]
                    returned = json.loads(next(line for line in content.splitlines() if line.startswith('{')))
                    assert returned['status'] == 200 and returned['body']['id'] == 42
                    assert [str(item.url) for item in sent] == ['https://api.example.com/v1/account',
                                                                'https://api.example.com/v1/orders/42']
                    assert all(item.headers['X-Api-Key'] == API_KEY for item in sent)
                    async with host.engine.connect() as connection:
                        events = (await connection.execute(text('SELECT payload FROM outbox_events'))).scalars().all()
                    shown = model.requests[-1].body.decode() + json.dumps(events, default=str) + tested.text
                    assert API_KEY not in shown, 'the key reached the model, a result or an event'
    on_the_host(root, scenario())


DB_PASSWORD = 'synthetic-database-password-w7a-not-live'


def test_a_database_login_is_never_released_to_a_connector(api_db, tmp_path_factory, monkeypatch):
    """W7a review (1), CRITICAL: a connector whose Basic auth names the ref of a stored DATABASE login (kind postgresql)
    must never receive it. Database access stays on the trusted SQL helper: the key helper releases only
    an http credential, the way the shop's custody refuses any other kind (credential_http.locked_http_rows). Neither the
    key test nor a tool call sends anything."""
    tmp_path = tmp_path_factory.mktemp('hd')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    document = json.loads(json.dumps(OPENAPI))
    document['components']['securitySchemes'] = {'basic': {'type': 'http', 'scheme': 'basic'}}
    document['security'] = [{'basic': []}]
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='crm',
        owner={'client_id': settings.client_id, 'tenant_id': 't1', 'subject_id': 'u1'}, probe='get_account')
    assert recipe.refs_of(declaration) == ('crm_username', 'crm_password')
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    sent = []

    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={'id': 42})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)

    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', factory)
    model = CensusTransport('anthropic', [ToolCall('get_order', {'order_id': 42}), Text('Could not read it.')])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, _credential_http_client_factory=factory)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    for ref, body in (('crm_username', {'value': 'crm-user', 'kind': 'http'}),
                                      ('crm_password', {'value': DB_PASSWORD, 'kind': 'postgresql', 'destination': {
                                          'host': 'db.test', 'port': 5432, 'database': 'crm', 'schema': 'public',
                                          'driver': 'postgresql'}})):
                        stored = await client.put('/api/credentials/' + ref, headers=ALICE,
                                                  json={**body, 'expected_revision': None})
                        assert stored.status_code == 204, stored.text
                    tested = await client.post('/api/credentials/crm_username/test', headers=ALICE)
                    assert tested.json() == {'ok': False, 'error': 'credential_unavailable'}, tested.text
                    started = await client.post('/api/sessions/crm/runs', headers=ALICE,
                        json={'input': 'Read order 42', 'request_key': 'crm-order'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('crm-order', 1)
                    await kernel.runtime.execute(lease)
                    request = json.loads(model.requests[-1].body)
                    returns = [block for message in request['messages'] for block in message.get('content', [])
                               if isinstance(block, dict) and block.get('type') == 'tool_result']
                    content = returns[-1]['content'][0]['text']
                    returned = json.loads(next(line for line in content.splitlines() if line.startswith('{')))
                    assert returned['error'] == 'not_sent', returned
                    assert sent == [], 'a request left with a database login as its Basic password'
                    assert DB_PASSWORD not in model.requests[-1].body.decode() + tested.text
    on_the_host(root, scenario())


def test_a_passed_key_test_is_current_only_for_the_connector_it_tested(api_db, tmp_path_factory, monkeypatch):
    """W7a review (6): the recorded pass names the recipe it ran (its hash). A newer connector that names the same key (the
    brain proposed it again, for another address) makes that pass stale. and it is not tested with the new one either: the
    key was entered for the first address, so its test there is refused (nothing is sent) until the client enters it again on the
    card, which binds it to the new address; only then does it pass. Before the second test sent the key to the new host."""
    tmp_path = tmp_path_factory.mktemp('hs')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    _connector(root, settings.client_id)

    sent_to = []

    def wire(request):
        sent_to.append(request.url.host)
        return httpx.Response(200 if request.headers.get('X-Api-Key') == API_KEY else 401, json={'name': 'Shop'})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)

    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', factory)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, \
                bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, _credential_http_client_factory=factory)
                owner = (await authority.current(settings.client_id, 't1', 'u1')).principal
                ref = 'shop_api_x_api_key'
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    assert (await client.put('/api/credentials/' + ref, headers=ALICE,
                        json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
                    assert (await client.post(f'/api/credentials/{ref}/test', headers=ALICE)).json()['ok'] is True
                    [card] = await app.state.credentials.current_tests(owner, [ref])
                    assert card['current_success'] is True
                    newer = json.loads(json.dumps(OPENAPI))
                    newer['servers'] = [{'url': 'https://api2.example.com/v1'}]
                    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(newer)), name='shop_api',
                        owner={'client_id': settings.client_id, 'tenant_id': 't1', 'subject_id': 'u1'}, probe='get_account')
                    folder = root / 'src' / recipe.module_name(declaration)
                    folder.mkdir()
                    (folder / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
                    [card] = await app.state.credentials.current_tests(owner, [ref])
                    assert card['current_success'] is False, 'a pass of the old connector stays current for the new one'
                    moved = (await client.post(f'/api/credentials/{ref}/test', headers=ALICE)).json()
                    assert (moved['ok'], moved['error']) == (False, 'destination_changed'), moved
                    assert sent_to == ['api.example.com'], 'the key never reached the new address'
                    assert (await client.put('/api/credentials/' + ref, headers=ALICE, json={'value': API_KEY, 'kind': 'http',
                        'expected_revision': card['revision'], 'destination': {'origin': 'https://api2.example.com:443'}})).status_code == 204
                    assert (await client.post(f'/api/credentials/{ref}/test', headers=ALICE)).json()['ok'] is True
                    assert sent_to == ['api.example.com', 'api2.example.com']
                    [card] = await app.state.credentials.current_tests(owner, [ref])
                    assert card['current_success'] is True
    on_the_host(root, scenario())
