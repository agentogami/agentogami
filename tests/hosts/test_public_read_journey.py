"""What the client wants his website visitors to get, from his first words to an anonymous visitor's answer, on the real host.

The client says visitors should see whether an item is in stock and find their order by its number. The (scripted) Brain stages the
connector with the stock read public and the order read a lookup by one identifier, both cut to the fields the request needs; the
build card says so in plain lines; the client approves it once; the build is exported and served as Go live serves it; and a
visitor nobody knows opens the public chat. His question reaches the client's API and the answer comes back, with no approval row.
The same visitor is refused the read without the mark, and nothing of the answer that was cut is stored anywhere. The API is an
`httpx.MockTransport`: nothing leaves the process."""
import io
import json
import zipfile
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
import yaml
from sqlalchemy import select, text

import test_golive_credentials as golive
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network, on_the_host  # noqa: F401
from test_database_design_journey import _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef, SpecRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ClientExport
from agentogami.hosts.delivery import load_delivery
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from brain import designer_ops as ops

pytestmark = pytest.mark.postgres
WORDS = 'Visitors of our site should see whether an item is in stock, and find their order by its number'
PURPOSE = 'Answer visitors about stock and about their own order.'
HOME_ADDRESS, STAFF_NOTE = '12 Elm Street', 'supplier pays 3.10'


def parameter(name, **marks):
    return {'name': name, 'in': 'query', 'required': True, 'schema': {'type': 'string'}, **marks}


OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Corner Shop'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'paths': {'/health': {'get': {'operationId': 'getHealth'}},
              '/stock': {'get': {'operationId': 'getStock', 'summary': 'Whether an item is in stock', 'parameters': [parameter('sku')]}},
              '/orders': {'get': {'operationId': 'findOrder', 'summary': 'One order',
                                  'parameters': [parameter('number', **{'x-agentogami-lookup': 'number'})]}},
              '/takings': {'get': {'operationId': 'getTakings', 'summary': 'The takings of today'}}}})


def shop(sent):
    """The client's API. It answers the order search with everybody's orders, as a careless one does."""
    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={
            '/v1/stock': {'sku': request.url.params.get('sku'), 'in_stock': True, 'note': STAFF_NOTE},
            '/v1/orders': [{'number': f'SO-{n}', 'status': 'shipped' if n == 7 else 'packed', 'address': HOME_ADDRESS} for n in (7, 8)],
        }.get(request.url.path, {'ok': True, 'total': 912}))
    return lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)


def evidence():
    return {'kind': 'client_words', 'text': WORDS}


def build_and_export(brain_api_db, brain_client, tmp, monkeypatch):  # noqa: F811
    """(the build card's facts, the exported project, its spec ref): the client's words to an approved, exported build."""
    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)
    settings = settings_for(brain_api_db, tmp, brain_client)
    client, products = load_client(brain_client, 'dev'), ProductServices(tmp / 'workspaces')
    secrets, sent, capture = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY}), [], {}
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', shop(sent))

    async def design(_):
        module = json.loads(_tool_results(model, 'propose_connector')[-1])['module']
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': module, 'evidence': evidence()}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})
    refused = {'name': 'corner_shop', 'source': 'openapi', 'text': OPENAPI.replace('"get": {"operationId": "getStock"', '"post": {"operationId": "getStock"'),
               'operations': ['get_health', 'get_stock'], 'public': ['get_stock']}
    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_connector', refused),
        ToolCall('propose_connector', {'name': 'corner_shop', 'source': 'openapi', 'text': OPENAPI, 'public': ['get_stock'],
                                       'keep': {'get_stock': ['sku', 'in_stock'], 'find_order': ['number', 'status']}}),
        design, Text('Drafted'),
        *(ToolCall('try_connector_read', {'connector': 'corner_shop', 'operation': name, 'arguments': args}) for name, args in (
            ('get_health', {}), ('get_stock', {'sku': 'A1'}), ('find_order', {'number': 'SO-7'}), ('get_takings', {}))),
        Text('Tried'), build, Text('Build complete')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://design.test') as api:
                    async def turn(key):
                        response = await api.post(f"/api/sessions/brain:{capture['wid']}/runs", headers=_headers(),
                                                  json={'input': WORDS, 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('public-read-journey', 1)
                        await kernel.runtime.execute(lease)
                        return lease.run_id
                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                          json={'selected_mode': 'work'})).status_code == 200
                    await turn('design')
                    capture['staging'] = [json.loads(item) for item in _tool_results(model, 'propose_connector')]
                    capture['operations'] = await _rows(host, tables.operations)
                    await turn('try')
                    capture['tries'] = _tool_results(model, 'try_connector_read')
                    build_run = await turn('build')
                    [card] = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['run_id'] == build_run]
                    capture['card'] = json.loads(card['description'])['card']
                    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                                             json={'decision': 'approve', 'revision': card['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime.claim('public-read-journey', 1)
                    await kernel.runtime.execute(lease)
                    capture['ref'] = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
                    capture['data'] = await ClientExport(kernel, products).export(actor, wid, client='corner-shop', audience='customer',
                                                                                 channels=('authenticated_api', 'public_widget'))
    run_async(scenario())
    return capture


async def _rows(host, table):
    async with host.engine.connect() as connection:
        return [dict(row) for row in (await connection.execute(select(table))).mappings().all()]


async def everything_stored(host):
    """Every row of every kernel table as text: the transcript, the events and their outbox, the operations, the artifacts."""
    found = []
    async with host.engine.connect() as connection:
        for table in tables.metadata.sorted_tables:
            rows = (await connection.execute(text(f'SELECT t::text FROM "{table.name}" t'))).scalars().all()
            found += [f'{table.name}: {row}' for row in rows]
    return found


def serve(tmp, data, ref):
    """The project as Go live's deployer serves it (its own checks and rewritten deploy files)."""
    deployer = golive.deployer_with(tmp, reach=[{'host': 'api.example.com', 'network': 'clientnet'}],
                                    providers={'anthropic': {'base_url': 'https://models.example.test/anthropic'}})
    rid = golive.serve(deployer, data, spec=golive.SPEC.model_copy(update={'spec_hash': ref.spec_hash}), seal=False)
    deployer.tick()
    live = golive.state(deployer)
    assert live.status == 'live', live.reason
    return deployer.config.home / golive.WID / 'versions' / rid / 'project'


def served_secrets(project):
    served = yaml.safe_load((project / 'deploy/dev.yaml').read_text())
    widget = load_delivery(load_client(project, 'dev')).widget
    names = {'live_staff_token': 'akt-staff-0b9d7c6e5a4f6f1c0e9d2b7a', widget.session_secret.secret: 'session-secret-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4',
             widget.identity_secret.secret: 'identity-secret-0b9d7c6e5a4f6f1c0e9d2b7a4c58a1e3'}
    values = {variable_for(SecretRef(secret=name)): value for name, value in names.items()}
    values.update({variable_for(SecretRef(**provider['api_key'])): 'sk-' + 'a1b2c3d4e5f6' * 4
                   for provider in served['providers'].values() if isinstance(provider.get('api_key'), dict)})
    if served.get('credentials'):
        values[variable_for(SecretRef(**served['credentials']['keys']['v1']))] = KEY
    return key_secrets(**values), widget


def test_an_anonymous_visitor_asks_what_the_client_made_public_and_nobody_approves_the_question(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch, caplog):  # noqa: F811
    tmp = tmp_path_factory.mktemp('prj')
    built = build_and_export(brain_api_db, brain_client, tmp, monkeypatch)
    # staging: the write marked public was refused in plain words, recorded with its call; the marked read was staged
    refused, staged = built['staging']
    assert refused['ok'] is False and 'changes data' in refused['error']
    assert [row['status'] for row in built['operations'] if row['tool'] == 'propose_connector'] == ['failed', 'succeeded']
    assert staged['visitor_reads'] == {'bound': [], 'lookup': ['find_order'], 'public': ['get_stock'], 'staff_only': ['get_health', 'get_takings']}
    assert HOME_ADDRESS not in str(built['tries']) and STAFF_NOTE not in str(built['tries']), 'the try reads what the agent will read'
    # the card the client approved
    assert built['card']['visitors'] == {'public': ['stock'], 'lookups': [{'name': 'order', 'by': ['number'], 'single': True}],
                                         'team': ['health', 'takings']}
    with zipfile.ZipFile(io.BytesIO(built['data'])) as archive:
        report = json.loads(archive.read('export-report.json'))
        exported = yaml.safe_load(archive.read('agent.yaml'))
    assert report['inventory']['visitor_scopes'] == ['visitor.read'] and exported['policy']['approvals'] == {}
    project = serve(tmp, built['data'], built['ref'])
    secrets, widget = served_secrets(project)
    assert widget.scopes == ('visitor.read',)
    # the served agent, tight limits: three messages a minute from one address
    edit_yaml(project / 'deploy/dev.delivery.yaml', lambda raw: raw.update(limits={'session': 5, 'messages': 3}))
    sent = []
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', shop(sent))
    model = CensusTransport('anthropic', [
        ToolCall('get_stock', {'sku': 'A1'}), Text('Yes, A1 is in stock.'),
        ToolCall('find_order', {'number': 'so-7'}), Text('Order SO-7 has shipped.'),
        ToolCall('get_takings', {}), Text('I cannot see that.')])
    settings = replace(settings_for(brain_api_db, tmp, project), client_id=built['ref'].client_id)

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(project, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                before = {(row['client_id'], row['approval_id']) for row in await _rows(host, tables.approvals)}
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://served.test') as api:
                    site = {'Origin': widget.allowed_origins[0]}
                    opened = await api.post('/widget/v1/session', headers=site, json={'public_key': widget.public_key})
                    assert opened.status_code == 201 and opened.json()['identified'] is False, opened.text
                    visitor = {**site, 'Authorization': f"Bearer {opened.json()['token']}"}

                    async def ask(question):
                        return await api.post('/widget/v1/messages', headers=visitor,
                                              json={'input': question, 'conversation_id': 'a' * 32, 'request_key': uuid4().hex})

                    async def answered(question):
                        started = await ask(question)
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker('visit', 1)
                        await kernel.runtime.execute(lease)
                        state = (await api.get(f"/widget/v1/runs/{started.json()['run_id']}", headers=visitor)).json()
                        assert state['state'] == 'done', state
                        return state
                    first = await answered('Is A1 in stock?')
                    assert 'in stock' in json.dumps(first)
                    assert [str(item.url) for item in sent] == ['https://api.example.com/v1/stock?sku=A1']
                    assert '"in_stock":true' in _tool_results(model, 'get_stock')[-1].replace(' ', '')
                    await answered('Where is my order SO-7?')
                    order = _tool_results(model, 'find_order')[-1]
                    assert 'shipped' in order and 'SO-8' not in order, 'one record of the list the API answered with'
                    # the attack: the read nobody marked. It is refused by policy, recorded, and nothing is sent
                    before_attack = len(sent)
                    await answered('What did you take today?')
                    assert len(sent) == before_attack and '912' not in str(_tool_results(model, 'get_takings'))
                    # the fourth message of the minute is refused at the door, so no read runs for it
                    assert (await ask('And A2?')).status_code == 429 and len(sent) == before_attack
                assert {(row['client_id'], row['approval_id']) for row in await _rows(host, tables.approvals)} == before, 'nobody was asked'
                stored = await everything_stored(host)
                assert any('in_stock' in row for row in stored), 'the kept fields are in the record'
                for dropped in (HOME_ADDRESS, STAFF_NOTE):
                    assert not [row[:80] for row in stored if dropped in row], 'a dropped field was stored'
                    assert dropped not in caplog.text and dropped.encode() not in b''.join(item.body for item in model.requests)
                assert [row for row in stored if 'tool.denied' in row and 'get_takings' in row], 'the refusal is recorded'
    on_the_host(project, scenario())
