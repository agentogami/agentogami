"""W7a (B1-02, B2-01; (1), (2)): the brain connects a client's agent to the client's own web API.

The designer drafts a connector from an OpenAPI document (`propose_connector`), which the host stages as a connector
module; it opens the http card for the key the module names, the client enters the key, `test_connection` runs the
connector's own probe with the stored key, `propose_agent_ops set_tool` switches the module on, the client approves the
one build card, and the built agent reads the API with the key the platform adds. There is no client card for the
connector itself ('s rule). The API is an `httpx.MockTransport`: nothing leaves the process."""
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import _tool_answers, _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import EffectClass, SpecRef
from brain import designer_ops as ops
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
WORDS = 'Answer order questions from our shop API'
PURPOSE = 'Answer questions about orders using the shop API.'
API_KEY = 'synthetic-shop-api-key-journey-not-live'
OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.shop.example/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/account': {'get': {'operationId': 'getAccount', 'summary': 'The account of the key'}},
              '/orders/{orderId}': {'get': {'operationId': 'getOrder', 'summary': 'One order by its number',
                  'parameters': [{'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]}},
              '/orders': {'post': {'operationId': 'createOrder'}}},
})
REF = 'shop_api_x_api_key'


def evidence(text=WORDS):
    return {'kind': 'client_words', 'text': text}


def test_the_brain_connects_the_agent_to_the_clients_api_and_the_built_agent_reads_it(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    tmp = tmp_path_factory.mktemp('cj')

    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    sent, capture = [], {}

    def wire(request):
        sent.append(request)
        if request.headers.get('X-Api-Key') != API_KEY:
            return httpx.Response(401, json={'error': 'unauthorized'})
        if request.url.path == '/v1/account':
            return httpx.Response(200, json={'name': 'Shop'})
        return httpx.Response(200, json={'id': 42, 'status': 'shipped'})

    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client',
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False))

    async def design(_):
        staged = _tool_answers(model, 'propose_connector')[-1]
        capture['staged'] = staged
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': staged['module'], 'evidence': evidence()}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})

    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': OPENAPI}),
        ToolCall('record_connection_need', {'ref': REF, 'service': 'Shop API key', 'kind': 'http',
                                            'scope': 'Read orders'}), Text('Please enter the key on the card.'),
        ToolCall('test_connection', {'ref': REF}), Text('Tested'),
        design, Text('Drafted'),
        # Each read of the connector is tried before the build that adds it
        ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_account', 'arguments': {}}),
        ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_order', 'arguments': {'order_id': 42}}),
        Text('Tried'), build, Text('Build complete'),
        ToolCall('get_order', {'order_id': 42}), Text('Order 42 has shipped.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://conn.test') as api:
                    async def turn(key, *, target=False):
                        path = (f"/api/workspaces/{capture['wid']}/agent/runs" if target else
                                f"/api/sessions/brain:{capture['wid']}/runs")
                        response = await api.post(path, headers=_headers(), json={'input': WORDS, 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('connector-journey', 1)
                        assert lease.run_id == response.json()['run_id']
                        await kernel.runtime.execute(lease)
                        return lease.run_id
                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})).status_code == 200
                    await turn('need')
                    staged = _tool_answers(model, 'propose_connector')[-1]
                    assert staged['ok'] is True and staged['module'].startswith('agentogami_conn_'), staged
                    assert staged['refs'] == [REF] and staged['probe'] == 'get_account'
                    assert staged['tools'] == ['get_account', 'get_order'], 'only the reads become tools'
                    assert 'reviews the connector' not in json.dumps(staged)
                    assert (brain_client / 'src' / staged['module'] / '__init__.py').exists()
                    assert sent == [], 'proposing a connector calls nothing'
                    # the client enters the key on the card the brain opened; the brain tests it with the connector's probe
                    stored = await api.put(f'/api/credentials/{REF}', headers=_headers(),
                        json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})
                    assert stored.status_code == 204, stored.text
                    await turn('test')
                    tested = json.loads(_tool_results(model, 'test_connection')[-1])
                    assert tested['ok'] is True and tested['error'] is None, tested
                    assert [str(item.url) for item in sent] == ['https://api.shop.example/v1/account']
                    [card] = await app.state.credentials.current_tests(actor, [REF])
                    assert card['current_success'] is True, 'a passed recipe test is the key\'s current test'
                    await turn('design')
                    designed = json.loads(_tool_results(model, 'propose_agent_ops')[-1])
                    assert designed['ok'] is True, designed
                    await turn('try')
                    tries = [json.loads(next(line for line in text.splitlines() if line.startswith('{')))
                             for text in _tool_results(model, 'try_connector_read')]
                    assert [(item['ok'], item['status']) for item in tries] == [(True, 200), (True, 200)], tries
                    build_run = await turn('build')
                    pending = (await api.get('/api/approvals', headers=_headers())).json()
                    [build_card] = [item for item in pending if item['run_id'] == build_run]
                    decided = await api.post(f"/api/approvals/{build_card['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': build_card['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime.claim('connector-journey', 1)
                    await kernel.runtime.execute(lease)
                    ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
                    target = await kernel.composer._snapshot(ref)
                    assert target.tools.modules == (staged['module'],) and target.instructions == PURPOSE
                    tools, _ = kernel.composer._assembled_tools(ref)
                    order = next(tool for tool in tools if tool.name == 'get_order')
                    assert order.effect is EffectClass.READ and set(order.input_model.model_fields) == {'order_id'}
                    # the built agent reads the client's API; the platform adds the key
                    await turn('customer', target=True)
                    returned = _tool_results(model, 'get_order')[-1]
                    result = json.loads(next(line for line in returned.splitlines() if line.startswith('{')))
                    assert result['status'] == 200 and result['body'] == {'id': 42, 'status': 'shipped'}
                    assert str(sent[-1].url) == 'https://api.shop.example/v1/orders/42'
                    assert sent[-1].headers['X-Api-Key'] == API_KEY
                    assert API_KEY not in model.requests[-1].body.decode(), 'the key reached the model'
    run_async(scenario())


def test_a_connector_whose_every_read_needs_a_value_says_which_tool_checks_its_key():
    """A connector with refs and no probe (no read that takes no argument) used to say that it cannot go live, which stopped the work
    on an ordinary business API. Its key is checked by the first try with an example value, and the result says so."""
    from brain.connector_drafts import _summary
    draft = {'spec': {'base_url': 'https://api.shop.example/v1', 'tools': [{'name': 'get_order'}]}, 'warnings': []}
    staged = {'module': 'agentogami_conn_' + 'a' * 64, 'refs': ['shop_api_token'], 'tools': ['get_order'], 'probe': None}
    note = _summary('shop_api', draft, staged)['note']
    assert 'your first try_connector_read' in note and 'example value' in note and 'Nothing waits for it' in note
    assert 'cannot go live' not in note and 'test_connection' not in note
    only_writes = _summary('shop_api', draft, {**staged, 'writes': ['get_order']})['note']
    assert 'It has no read' in only_writes and 'your first try_connector_read' not in only_writes
    tested = _summary('shop_api', draft, {**staged, 'probe': 'get_account'})['note']
    assert 'test_connection' in tested and 'refuse' not in tested
