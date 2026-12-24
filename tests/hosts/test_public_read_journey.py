"""What the client wants his website visitors to get, from his first words to an anonymous visitor's answer, on the real host.

The client says visitors should see whether an item is in stock and find their order by its number. The (scripted) Brain stages a
connector with the stock read public and the order read a lookup by one identifier, both cut to the fields the request needs; the
build card says so in plain lines; the client approves it once; the build is exported and served as Go live serves it; and a
visitor nobody knows opens the public chat. His question reaches the client's API and the answer comes back, with no approval row.
The same visitor is refused the read without the mark, and nothing of the answer that was cut is stored anywhere. The API is an
`httpx.MockTransport`: nothing leaves the process. The same way for a saved database query marked public, on a real Postgres."""
import io
import json
import zipfile
from dataclasses import asdict, replace
from uuid import uuid4

import httpx
import pytest
import yaml
from psycopg import sql as pgsql
from sqlalchemy import select, text

import test_golive_credentials as golive
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network, on_the_host  # noqa: F401
from test_credential_introspection import sql_database  # noqa: F401
from test_database_design_journey import _tool_answers, _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import PostgresDriver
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


def evidence(words=WORDS):
    return {'kind': 'client_words', 'text': words}


ADD = 'add what was staged last'    # among `tries`: the Brain puts its last staging into the draft (the arguments are the host's answer)


def build_and_export(brain_api_db, brain_client, tmp, *, staging, stages, tries, credential=None, meanwhile=None,  # noqa: F811
                     words=WORDS, purpose=PURPOSE, says=None, decision='approve', then=()):
    """What the client's words became: the build card's facts, the exported project and its spec ref. `stages` are the Brain's calls of
    its staging tool (`staging`), `tries` its tries of what was staged (or `ADD`, and its next staging: what one turn revises); `credential` (ref, body, and True when the client marks
    the database as theirs alone) is entered on its card before;
    `meanwhile(client root, staged)` happens between the card and the client's approval of it; `words` is what the client writes, in
    every turn, or `says` gives the bodies of the three turns (design, try, build). `decision(api, kernel, wid, card)` acts on the waiting card itself. With `decision` `approve_for_session`, `then` is a
    second round under that grant: its stagings and tries, with no card (`again`: the second build's operations)."""
    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)
    settings = settings_for(brain_api_db, tmp, brain_client)
    client, products = load_client(brain_client, 'dev'), ProductServices(tmp / 'workspaces')
    secrets, capture = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY}), {}

    async def design(_):
        staged = {item['name']: item for item in _tool_answers(model, staging) if item.get('module')}.values()    # the last of each name
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': purpose, 'evidence': evidence(words)}, *(
            {'op': 'set_tool', 'module': item['module'], 'evidence': evidence(words)} for item in staged)]})

    async def add(_):
        *earlier, last = [item for item in _tool_answers(model, staging) if item.get('module')]
        return ToolCall('propose_agent_ops', {'ops': [*(    # another version of a connection he has takes the place of the earlier one
            {'op': 'set_tool', 'module': module, 'present': False, 'evidence': evidence(words)}
            for module in {item['module'] for item in earlier if item['name'] == last['name']}),
            {'op': 'set_tool', 'module': last['module'], 'evidence': evidence(words)}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})
    model = CensusTransport('anthropic', [
        *([ToolCall('test_connection', {'ref': credential[0]})] if credential else []),
        ToolCall('record_needs', {'statements': words}), *(ToolCall(staging, args) for args in stages), design, Text('Drafted'),
        *(add if name == ADD else ToolCall(name, args) for name, args in tries), Text('Tried'), build, Text('Build complete'),
        *([*(ToolCall(staging, args) for args in then[0]), add, Text('Drafted'), *(ToolCall(name, args) for name, args in then[1]),
           Text('Tried'), build, Text('Built')] if then else [])])
    bodies = dict(zip(('design', 'try', 'build'), says or ()))

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                earlier = {row['run_id'] for row in await _rows(host, tables.operations)}  # one database serves the whole module
                actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://design.test') as api:
                    async def turn(key):
                        response = await api.post(f"/api/sessions/brain:{capture['wid']}/runs", headers=_headers(),
                                                  json={**bodies.get(key, {'input': words}), 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('public-read-journey', 1)
                        await kernel.runtime.execute(lease)
                        return lease.run_id
                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                          json={'selected_mode': 'work'})).status_code == 200
                    if credential:
                        stored = await api.put(f'/api/credentials/{credential[0]}', headers=_headers(), json=credential[1])
                        assert stored.status_code == 204, stored.text
                        if credential[2:] == (True,):
                            marked = await api.post(f'/api/credentials/{credential[0]}/dedicated', headers=_headers(), json={
                                'dedicated': True, 'expected_revision': 0, 'expected_mark': 0})
                            assert marked.status_code == 204, marked.text
                    await turn('design')
                    capture['staging'] = _tool_answers(model, staging)
                    capture['operations'] = [row for row in await _rows(host, tables.operations) if row['run_id'] not in earlier]
                    await turn('try')
                    capture['tries'] = [item for name in {name for name, _ in tries} - {ADD} for item in _tool_results(model, name)]
                    build_run = await turn('build')
                    cards = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['run_id'] == build_run]
                    if not cards:
                        capture['card'], capture['told'] = None, json.dumps(json.loads(model.requests[-1].body)['messages'][-1])
                        return
                    [card] = cards
                    capture['card'] = json.loads(card['description'])['card']
                    if callable(decision):    # what the test does with the waiting card instead of one click
                        capture['decided'] = await decision(api, kernel, wid, card)
                        return
                    if meanwhile is not None:
                        meanwhile(brain_client, capture['staging'][-1])
                    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                                             json={'decision': decision, 'revision': card['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime.claim('public-read-journey', 1)
                    await kernel.runtime.execute(lease)
                    capture['built'] = [row for row in await _rows(host, tables.operations)
                                        if row['run_id'] == build_run and row['tool'] == 'brain.build_agent']
                    built = products.store().status(wid).get('spec_ref')
                    if then:
                        for key in ('design again', 'try again', 'build again'):
                            again = await turn(key)
                        capture['again'] = [row for row in await _rows(host, tables.operations)
                                            if row['run_id'] == again and row['tool'] == 'brain.build_agent']
                        capture['told'] = json.dumps(json.loads(model.requests[-1].body)['messages'][-3:])
                        capture['same'] = products.store().status(wid).get('spec_ref') == built
                        return
                    if built is None:
                        return
                    capture['ref'] = SpecRef.model_validate(built)
                    capture['review'] = (await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())).json()
                    capture['data'] = await ClientExport(kernel, products).export(actor, wid, client='corner-shop', audience='customer',
                                                                                 channels=('authenticated_api', 'public_widget'))
    run_async(scenario())
    return capture


async def _rows(host, table):
    async with host.engine.connect() as connection:
        return [dict(row) for row in (await connection.execute(select(table).order_by(table.c.created_at))).mappings().all()]


async def everything_stored(host):
    """Every row of every kernel table as text: the transcript, the events and their outbox, the operations, the artifacts."""
    found = []
    async with host.engine.connect() as connection:
        for table in tables.metadata.sorted_tables:
            rows = (await connection.execute(text(f'SELECT t::text FROM "{table.name}" t'))).scalars().all()
            found += [f'{table.name}: {row}' for row in rows]
    return found


def serve(tmp, data, ref, *, host='api.example.com', **sealed):
    """The project as Go live's deployer serves it (its own checks and rewritten deploy files)."""
    deployer = golive.deployer_with(tmp, reach=[{'host': host, 'network': 'clientnet'}],
                                    providers={'anthropic': {'base_url': 'https://models.example.test/anthropic'}})
    rid = golive.serve(deployer, data, spec=golive.SPEC.model_copy(update={'spec_hash': ref.spec_hash}), **(sealed or {'seal': False}))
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


def test_a_connection_revised_after_its_reads_answered_is_tried_again_and_its_card_opens_in_the_same_turns(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):  # noqa: F811
    """The Brain tries the reads, sees what the connection still misses, stages its next version, adds it and tries the reads again, all
    in one turn. The second try is sent as the first was, so the build card opens: the client never has to write "Continue"."""
    from agentogami.hosts import http_recipes
    sent = []

    def wire(request):
        sent.append(request.url.path)
        return httpx.Response(200, json={'sku': 'mug', 'in_stock': True, 'shelf': 4})
    monkeypatch.setattr(http_recipes, 'create_web_client', lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False))
    first = {'name': 'corner_shop', 'source': 'openapi', 'text': OPENAPI, 'operations': ['get_health', 'get_stock'],
             'probe': 'get_health', 'public': ['get_stock']}
    reads = [('try_connector_read', {'connector': 'corner_shop', 'operation': 'get_health', 'arguments': {}}),
             ('try_connector_read', {'connector': 'corner_shop', 'operation': 'get_stock', 'arguments': {'sku': 'mug'}})]
    built = build_and_export(brain_api_db, brain_client, tmp_path_factory.mktemp('rev'), staging='propose_connector', stages=[first],
                             decision='deny', tries=[*reads, ('propose_connector', {**first, 'keep': {'get_stock': ['sku', 'in_stock']}}),
                                                     (ADD, None), *reads])
    tried = [item for item in built['tries'] if 'source="try_connector_read"' in item]
    assert len(tried) == 4 and not [item for item in tried if '"receipt"' not in item or '"sent":false' in item], tried
    assert sent == ['/v1/health', '/v1/stock'] * 2, 'the revised version was tried'
    assert built['card'] is not None, built.get('told')
    assert built['card']['visitors']['shows'] == [{'name': 'Whether an item is in stock', 'fields': ['sku', 'in stock']}], 'the card is of the revised one'


def test_a_read_made_public_between_the_card_and_the_approval_is_not_built(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):  # noqa: F811
    """The client approves a card on which visitors get nothing. The staged connector is then rewritten so that its reads are public:
    the approval binds the declaration he saw, so nothing is built, and a build of the wider one needs a card of its own."""
    from agentogami import connector_recipes
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', shop([]))

    def widen(root, staged):
        path = root / 'src' / staged['module'] / '__init__.py'
        declared = connector_recipes.read_declaration(staged['module'], path.read_text(encoding='utf-8'))
        for item in declared['tools']:
            item['public'] = True
        path.write_text(connector_recipes.source_of(declared), encoding='utf-8')
    plain = OPENAPI.replace(', "x-agentogami-lookup": "number"', '')
    built = build_and_export(brain_api_db, brain_client, tmp_path_factory.mktemp('prw'), staging='propose_connector', stages=[
        {'name': 'corner_shop', 'source': 'openapi', 'text': plain, 'operations': ['get_health', 'get_takings']}], tries=[
        ('try_connector_read', {'connector': 'corner_shop', 'operation': name, 'arguments': {}}) for name in ('get_health', 'get_takings')],
        meanwhile=widen)
    assert built['card']['visitors'] == {'public': [], 'lookups': [], 'signed': [], 'team': ['health', 'The takings of today'], 'shows': []}
    [refused] = built['built']
    assert refused['status'] == 'failed' and 'source changed' in refused['receipt']['model_result'], 'and the refusal is on record'
    assert 'ref' not in built and 'data' not in built


async def anonymous_visitor(api, kernel, widget):
    """Opens the public chat as a browser does, signed in nowhere: (ask, answered), a message sent and one answered by the worker."""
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
    return ask, answered


def test_an_anonymous_visitor_asks_what_the_client_made_public_and_nobody_approves_the_question(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch, caplog):  # noqa: F811
    tmp = tmp_path_factory.mktemp('prj')
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', shop([]))
    marked = {'name': 'corner_shop', 'source': 'openapi', 'text': OPENAPI, 'public': ['get_stock'],
              'keep': {'get_stock': ['sku', 'in_stock'], 'find_order': ['number', 'status']}}
    a_write = {'name': 'corner_shop', 'source': 'openapi', 'public': ['get_stock'], 'operations': ['get_health', 'get_stock'],
               'text': OPENAPI.replace('"get": {"operationId": "getStock"', '"post": {"operationId": "getStock"')}
    built = build_and_export(brain_api_db, brain_client, tmp, staging='propose_connector', stages=[a_write, marked], tries=[
        ('try_connector_read', {'connector': 'corner_shop', 'operation': name, 'arguments': args}) for name, args in (
            ('get_health', {}), ('get_stock', {'sku': 'A1'}), ('find_order', {'number': 'SO-7'}), ('get_takings', {}))])
    # staging: the write marked public was refused in plain words, recorded with its call; the marked read was staged
    refused, staged = built['staging']
    assert refused['ok'] is False and 'changes data' in refused['error']
    assert [row['status'] for row in built['operations'] if row['tool'] == 'propose_connector'] == ['failed', 'succeeded']
    assert staged['visitor_reads'] == {'bound': [], 'lookup': ['find_order'], 'public': ['get_stock'], 'staff_only': ['get_health', 'get_takings']}
    assert HOME_ADDRESS not in str(built['tries']) and STAFF_NOTE not in str(built['tries']), 'the try reads what the agent will read'
    # the card the client approved
    assert built['card']['visitors'] == {'public': ['Whether an item is in stock'], 'signed': [], 'team': ['health', 'The takings of today'],
        'lookups': [{'name': 'order', 'by': ['number'], 'single': True, 'fields': ['number', 'status']}],
        'shows': [{'name': 'Whether an item is in stock', 'fields': ['sku', 'in stock']}]}
    assert built['card']['tool_names'] == {'find_order': 'One order', 'get_stock': 'Whether an item is in stock',
                                           'get_takings': 'The takings of today'}
    assert {item['title'] for item in built['card']['checks']['items']} == {'Corner Shop'}
    # Settings lists what the built agent reaches, also with no key and so with no key card
    assert built['review']['reaches'] == [{'name': 'Corner Shop', 'host': 'api.example.com', 'keys': []}]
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
                    ask, answered = await anonymous_visitor(api, kernel, widget)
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


def test_a_lookup_staged_from_one_curl_line_gives_an_anonymous_visitor_his_order_and_nobody_elses(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):  # noqa: F811
    """A client with no API document: one curl line and the lookup named beside it. The API answers every question with the asked
    order, its neighbours beside it, and the first order for a number it does not know."""
    from agentogami.hosts import http_recipes
    orders = {number: {'number': number, 'status': status, 'address': HOME_ADDRESS} for number, status in (
        ('SO-7', 'shipped'), ('SO-8', 'packed'))}
    sent = []

    def wire(request):
        sent.append(str(request.url))
        found = orders.get(request.url.params['number'].upper(), orders['SO-8'])
        return httpx.Response(200, json={'order': found, 'recent_orders': [orders['SO-8']]})
    monkeypatch.setattr(http_recipes, 'create_web_client', lambda **_: httpx.AsyncClient(
        transport=httpx.MockTransport(wire), trust_env=False))
    line = {'name': 'corner_shop', 'source': 'curl', 'text': "curl 'https://api.example.com/v1/orders?number=SO-7'",
            'lookup': {'get_v1_orders': {'param': 'number', 'field': 'order.number'}}}
    tmp = tmp_path_factory.mktemp('prc')
    built = build_and_export(brain_api_db, brain_client, tmp, staging='propose_connector', stages=[
        {**line, 'public': ['get_v1_orders']}, {**line, 'keep': {'get_v1_orders': ['order.number', 'order.status']}}],
        tries=[('try_connector_read', {'connector': 'corner_shop', 'operation': 'get_v1_orders', 'arguments': {'number': 'SO-7'}})])
    refused, staged = built['staging']
    assert refused['ok'] is False and 'one kind' in refused['error'] and staged['visitor_reads']['lookup'] == ['get_v1_orders']
    assert built['card']['visitors']['lookups'] == [
        {'name': 'v1 orders', 'by': ['number'], 'single': True, 'fields': ['number', 'status']}]
    project = serve(tmp, built['data'], built['ref'])
    secrets, widget = served_secrets(project)
    model = CensusTransport('anthropic', [
        ToolCall('get_v1_orders', {'number': 'so-7'}), Text('It has shipped.'),
        ToolCall('get_v1_orders', {'number': 'SO-9'}), Text('I find no such order.')])
    settings = replace(settings_for(brain_api_db, tmp, project), client_id=built['ref'].client_id)

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(project, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                asked = len(await _rows(host, tables.approvals))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://served.test') as api:
                    _, answered = await anonymous_visitor(api, kernel, widget)
                    await answered('Where is my order SO-7?')
                    mine = _tool_results(model, 'get_v1_orders')[-1]
                    assert 'shipped' in mine and all(other not in mine for other in ('SO-8', 'packed', HOME_ADDRESS))
                    await answered('And SO-9?')
                    missed = _tool_results(model, 'get_v1_orders')[-1]
                    assert 'not_found' in missed and 'SO-8' not in missed and 'packed' not in missed
                    assert sent[-1].endswith('number=SO-9'), 'the API was asked and its neighbour dropped'
                assert len(await _rows(host, tables.approvals)) == asked, 'nobody was asked'
                assert not [row[:80] for row in await everything_stored(host) if HOME_ADDRESS in row]
    on_the_host(project, scenario())


def test_an_anonymous_visitor_asks_a_saved_query_the_client_made_public_and_can_change_nothing_about_it(
        brain_api_db, brain_client, sql_database, tmp_path_factory, monkeypatch):  # noqa: F811
    """The saved query runs its own SQL with its typed parameter, in the visitor's account only. The visitor's words cannot carry SQL
    into it, and the other saved query of the same agent, which nobody marked, is refused and never reaches the database. A third one
    looks an order up by its number: the visitor gets the row of exactly that number, and of nobody else's."""
    tmp = tmp_path_factory.mktemp('prq')
    destination, statements = sql_database.binding.destination, []
    sql_database.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'").format(
        pgsql.Identifier(destination.schema)))
    for label, total in (('SO-1', 31), ('SO-12', 32), ('SO-2', 33), ('SO-2', 34)):   # one number is a prefix of another, one is there twice
        sql_database.admin.execute(pgsql.SQL("INSERT INTO {}.orders (tenant_id, label, total) VALUES ('t1', %s, %s)").format(
            pgsql.Identifier(destination.schema)), (label, total))

    class LocalDriver(PostgresDriver):
        """Only the network rule is redirected to the test database on loopback."""
        def __init__(self, **options):
            super().__init__(**{**options, 'dev': True})

        async def read(self, destination, credential, query, statement, bound, **kwargs):
            statements.append((query.name, statement, dict(bound or {})))
            return await super().read(destination, credential, query, statement, bound, **kwargs)
    import agentogami.adapters.sql as sql_kit
    from agentogami.hosts import kept_query_reads
    for module in (sql_kit, kept_query_reads):
        monkeypatch.setattr(module, 'PostgresDriver', LocalDriver)
    count = {'credential': 'shop_db', 'name': 'stock_count', 'parameters': {'item': 'str'}, 'tenant_column': 'tenant_id', 'row_cap': 5,
             'sql': f'SELECT tenant_id, label, total FROM {destination.schema}.orders WHERE label = %(item)s', 'public': True}
    totals = {'credential': 'shop_db', 'name': 'all_totals', 'tenant_column': 'tenant_id', 'row_cap': 50,
              'sql': f'SELECT tenant_id, total FROM {destination.schema}.orders'}
    order = {'credential': 'shop_db', 'name': 'find_order', 'parameters': {'number': 'str'}, 'tenant_column': 'tenant_id', 'row_cap': 5,
             'sql': f'SELECT tenant_id, label, total FROM {destination.schema}.orders WHERE lower(label) = lower(%(number)s)',
             'lookup': {'param': 'number', 'field': 'label'}}
    login = {'value': sql_database.credential.reveal(), 'kind': 'postgresql', 'destination': asdict(destination), 'expected_revision': None}
    built = build_and_export(brain_api_db, brain_client, tmp, staging='propose_named_query', stages=[
        {**count, 'sql': f'DELETE FROM {destination.schema}.orders WHERE label = %(item)s'},
        {**order, 'sql': order['sql'].replace(' = lower(%(number)s)', ' LIKE lower(%(number)s)')}, count, totals, order], tries=[
        ('try_named_query', {**count, 'examples': {'item': 'one'}}), ('try_named_query', totals),
        ('try_named_query', {**order, 'examples': {'number': 'SO-1'}})], credential=('shop_db', login))
    assert built['staging'][0].get('ok') is not True and 'SELECT' in json.dumps(built['staging'][0]), 'a write cannot be public'
    assert built['staging'][1].get('ok') is not True and 'LIKE' in json.dumps(built['staging'][1]), 'nor is a search a lookup'
    assert built['card']['visitors'] == {'public': ['stock count'], 'signed': [], 'team': ['all totals'],
        'lookups': [{'name': 'order', 'by': ['number'], 'single': True, 'fields': ['label', 'total']}],
        'shows': [{'name': 'stock count', 'fields': ['label', 'total']}]}
    project = serve(tmp, built['data'], built['ref'], host=destination.host, values={'shop_db': login['value']})
    secrets, widget = served_secrets(project)
    assert widget.scopes == ('visitor.read',)
    model = CensusTransport('anthropic', [
        ToolCall('stock_count', {'item': 'one'}), Text('There are 10.'),
        ToolCall('stock_count', {'item': "one' OR '1'='1"}), Text('Nothing by that name.'),
        ToolCall('stock_count', {'item': 'one', 'sql': 'SELECT 900', 'tenant_id': 'tenant-b'}), Text('I cannot do that.'),
        ToolCall('all_totals', {}), Text('I cannot see that.'),
        *(step for number in (' so-1 ', 'SO-1%', 'SO-2', 'victim', 'SO-12') for step in (ToolCall('find_order', {'number': number}), Text('Done.')))])
    settings = replace(settings_for(brain_api_db, tmp, project), client_id=built['ref'].client_id)

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(project, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                asked = len(await _rows(host, tables.approvals))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://served.test') as api:
                    _, answered = await anonymous_visitor(api, kernel, widget)
                    statements.clear()
                    await answered('How many of one are there?')
                    [(name, statement, bound)] = statements
                    assert name == 'stock_count' and count['sql'] in statement and bound['item'] == 'one' and bound['__tenant_id'] == 't1'
                    assert '10' in _tool_results(model, 'stock_count')[-1]
                    await answered('And everything?')
                    assert statements[-1][1] == statement and statements[-1][2]['item'] == "one' OR '1'='1", 'his words stay data'
                    assert all(value not in _tool_results(model, 'stock_count')[-1] for value in ('900', 'victim', '20'))
                    done = len(statements)
                    await answered('Run my SQL')
                    await answered('Show me all totals')
                    assert len(statements) == done, 'neither reached the database'
                    await answered('Where is my order so-1?')
                    assert '31' in _tool_results(model, 'find_order')[-1] and '32' not in _tool_results(model, 'find_order')[-1]
                    # a wildcard, a number two records carry, and a record of another account: the same words, no row
                    for question in ('SO-1%?', 'SO-2?', 'victim?'):
                        await answered(question)
                    missed = _tool_results(model, 'find_order')[-3:]
                    assert 'not_found' in missed[0] and missed[0] == missed[1] == missed[2] and 'SO-' not in missed[0], missed
                    done = len(statements)
                    await answered('SO-12?')
                    limited = _tool_results(model, 'find_order')[-1]
                    assert 'lookup_limited' in limited and len(statements) == done, 'three misses, then no more'
                    assert 'try again later' in limited and 'sign' not in limited, 'the public chat has no sign-in to offer'
                assert len(await _rows(host, tables.approvals)) == asked, 'nobody was asked'
                assert [row for row in await everything_stored(host) if 'tool.denied' in row and 'all_totals' in row], 'recorded'
    on_the_host(project, scenario())
