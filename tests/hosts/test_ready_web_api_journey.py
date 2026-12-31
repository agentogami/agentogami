"""A ready connection to a plain web API, from the lookup to an answer of the built agent, over the real host: the Brain finds the
entry, opens its card with one call, the client enters the key, the platform tests it with the entry's probe, and the approved
agent reads the API with the key the platform adds. The entry is the kit's made-up one, and the API an `httpx.MockTransport`."""
import json
from pathlib import Path

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import _tool_answers, _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import connections
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SpecRef
from agentogami.hosts import http_recipes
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
from brain import designer_ops as ops, tool_text

pytestmark = pytest.mark.postgres
ENTRY = connections.load_entry(Path(__file__).resolve().parents[1] / 'connections' / 'example_orders.yaml')
WORDS = 'Answer order questions from our Example Orders account'
PURPOSE = 'Answer questions about orders using Example Orders.'
API_KEY = 'synthetic-orders-api-key-journey-not-live'
REF = 'example_orders_token'


def _line(text):
    return json.loads(next(line for line in text.splitlines() if line.startswith('{')))


@pytest.mark.skipif(tool_text.PROMPT not in ('p13', 'p13l'), reason='only these prompts are offered the catalog')
def test_an_agent_is_built_on_a_ready_web_api_and_reads_it(brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    tmp = tmp_path_factory.mktemp('rw')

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
        if request.headers.get('Authorization') != f'Bearer {API_KEY}':
            return httpx.Response(401, json={'error': 'unauthorized'})
        if request.url.path == '/v2/products':
            return httpx.Response(200, json=[{'name': 'Lamp'}])
        return httpx.Response(200, json={'number': 'A-42', 'status': 'shipped'})
    monkeypatch.setattr(http_recipes, 'create_web_client',
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False))
    monkeypatch.setattr(connections, '_shipped', lambda: ((ENTRY.slug, ENTRY),))

    def evidence():
        return {'kind': 'client_words', 'text': WORDS}

    async def design(_):
        [module] = [path.name for path in (brain_client / 'src').glob('agentogami_conn_*')]
        assert module in _line(_tool_results(model, 'record_connection_need')[-1])['next']
        capture['module'] = module
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': module, 'evidence': evidence()}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})

    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('find_connection', {'query': 'Example Orders'}),
        ToolCall('record_connection_need', {'ref': 'orders', 'service': 'Example Orders', 'kind': 'http', 'scope': 'Read orders',
                                            'catalog': 'example_orders'}), Text('Please enter the key on the card.'),
        ToolCall('test_connection', {'ref': REF}), Text('Tested'),
        design, Text('Drafted'),
        ToolCall('try_connector_read', {'connector': 'example_orders', 'operation': 'list_products', 'arguments': {}}),
        ToolCall('try_connector_read', {'connector': 'example_orders', 'operation': 'get_order', 'arguments': {'order_number': 'A-42'}}),
        Text('Tried'), build, Text('Build complete'),
        ToolCall('get_order', {'order_number': 'A-42'}), Text('Order A-42 has shipped.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://ready.test') as api:
                    async def turn(key, *, target=False):
                        path = (f"/api/workspaces/{capture['wid']}/agent/runs" if target else
                                f"/api/sessions/brain:{capture['wid']}/runs")
                        response = await api.post(path, headers=_headers(), json={'input': WORDS, 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('ready-journey', 1)
                        await kernel.runtime.execute(lease)
                        return lease.run_id
                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})).status_code == 200
                    await turn('need')
                    [found] = _tool_answers(model, 'find_connection')[-1]['found']
                    assert found['open'] == 'record_connection_need with catalog example_orders'
                    shown = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
                    [card] = [part['need'] for message in shown['messages'] for part in message['parts']
                              if part['kind'] == 'credential_request']
                    assert card['ref'] == REF and card['destination'] == {'origin': 'https://api.orders.example.com:443'}, card
                    assert sent == [], 'opening the card calls nothing'
                    stored = await api.put(f'/api/credentials/{REF}', headers=_headers(),
                        json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})
                    assert stored.status_code == 204, stored.text
                    await turn('test')
                    tested = json.loads(_tool_results(model, 'test_connection')[-1])
                    assert tested['ok'] is True and tested['error'] is None, tested
                    assert [str(item.url) for item in sent] == ['https://api.orders.example.com/v2/products?active=true']
                    await turn('design')
                    designed = json.loads(_tool_results(model, 'propose_agent_ops')[-1])
                    assert designed['ok'] is True, designed
                    await turn('try')
                    build_run = await turn('build')
                    pending = (await api.get('/api/approvals', headers=_headers())).json()
                    [build_card] = [item for item in pending if item['run_id'] == build_run]
                    decided = await api.post(f"/api/approvals/{build_card['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': build_card['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime.claim('ready-journey', 1)
                    await kernel.runtime.execute(lease)
                    ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
                    assert (await kernel.composer._snapshot(ref)).tools.modules == (capture['module'],)
                    tools, _ = kernel.composer._assembled_tools(ref)
                    assert 'add_order_note' not in {tool.name for tool in tools}, 'a change joins only when it is named'
                    await turn('customer', target=True)
                    result = _line(_tool_results(model, 'get_order')[-1])
                    assert result['status'] == 200 and result['body'] == {'number': 'A-42', 'status': 'shipped'}
                    assert str(sent[-1].url) == 'https://api.orders.example.com/v2/orders/A-42'
                    assert API_KEY not in model.requests[-1].body.decode(), 'the key reached the model'
    run_async(scenario())
