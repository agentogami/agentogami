"""An ordinary customer, signed in with Google on exactly the shipped invite grant, connects their own API to their agent; another
customer tries to use it. The real packaged brain, kernel, app and Postgres with a scripted model; the customer's API is an
`httpx.MockTransport`, so nothing leaves the process.

Every refusal is asserted twice: the answer the attacker gets, and the row the platform keeps of it (the operation of the refused tool
call ended with no effect; the owner's credential row and the customer's API saw nothing).
"""
import json

import httpx
import pytest
from sqlalchemy import select

import test_invited_person_journey as rig
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import unmarked
from test_http_connector_journey import API_KEY, OPENAPI, PURPOSE, REF, WORDS, evidence
from test_invited_person_journey import NEWCOMER, STRANGER, journey
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets
from brain import designer_ops as ops
from agentogami.adapters.secrets import variable_for
from agentogami.hosts import http_recipes
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
PRIVATE = ('https://10.0.0.7/v1', 'https://localhost/v1', 'https://169.254.169.254/latest')
MAIL = {'host': 'smtp.customer-shop.example', 'port': 587, 'security': 'starttls', 'sender': 'shop@customer-shop.example',
        'allowed_recipients': ['shop@customer-shop.example']}


def _with_vault(monkeypatch, brain_api_db, brain_client, tmp_path, grant=rig.GRANT):
    prepared = rig._prepare(monkeypatch, brain_api_db, brain_client, tmp_path, grant)
    edit_yaml(brain_client / 'deploy/dev.yaml', lambda raw: raw.update(
        credentials={'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}))
    secrets = rig._secret_values
    monkeypatch.setattr(rig, '_secret_values', lambda: {**secrets(), variable_for(KEY_REF): KEY})
    from agentogami.hosts.client import load_client
    return prepared[0], load_client(brain_client, 'dev'), prepared[2]


def _the_customers_api(monkeypatch):
    sent = []

    def wire(request):
        sent.append(request)
        if request.headers.get('X-Api-Key') != API_KEY:
            return httpx.Response(401, json={'error': 'unauthorized'})
        return httpx.Response(200, json={'id': 42, 'status': 'shipped'})
    monkeypatch.setattr(http_recipes, 'create_web_client',
                        lambda **options: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False))
    return sent


async def _operations(run, run_id):
    async with run.host.engine.connect() as conn:
        return {row.tool: row.status for row in (await conn.execute(select(
            tables.operations.c.tool, tables.operations.c.status).where(tables.operations.c.run_id == run_id))).all()}


def test_a_customer_connects_their_api_and_no_other_customer_can_name_test_read_or_use_it(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, client, products = _with_vault(monkeypatch, brain_api_db, brain_client, tmp_path)
    sent, seen = _the_customers_api(monkeypatch), {}

    async def switch_on(_):
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': seen['module'], 'evidence': evidence()}]})
    model = CensusTransport('anthropic', [
        # the owner of the connection
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': OPENAPI}),
        ToolCall('record_connection_need', {'ref': REF, 'service': 'Shop API key', 'kind': 'http', 'scope': 'Read orders'}),
        Text('Please enter the key on the card.'),
        ToolCall('test_connection', {'ref': REF}), Text('Tested'),
        switch_on, Text('Drafted'),
        # another customer, whose Brain was told every name
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('test_connection', {'ref': REF}),
        ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_order', 'arguments': {'order_id': 42}}),
        ToolCall('propose_named_query', {'credential': REF, 'name': 'order_totals', 'sql': 'SELECT 1 AS one'}),
        switch_on, Text('None of it worked')])

    async def scenario():
        async with journey(settings, client, products, model) as run:
            owner = await run.browser(NEWCOMER)
            mine = await run.workspace(owner)
            await run.turn(owner, mine, 'need', WORDS)
            proposed = json.loads(unmarked(next(text for text in run.tool_results() if 'agentogami_conn_' in text)))
            seen['module'] = proposed['module']
            stored = await owner.put(f'/api/credentials/{REF}', json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})
            assert stored.status_code == 204, stored.text
            await run.turn(owner, mine, 'test', WORDS)
            assert json.loads(run.tool_results()[-1])['ok'] is True, run.tool_results()[-1]
            await run.turn(owner, mine, 'design', WORDS)
            assert json.loads(run.tool_results()[-1])['ok'] is True, run.tool_results()[-1]
            draft = ops.loads(products.owned(await run.principal(NEWCOMER), mine).read_file(mine, ops.DRAFT_PATH))
            assert seen['module'] in json.dumps(draft.spec), 'the customer\'s agent has their own connection'
            before, card = len(sent), (await owner.get('/api/credentials')).json()

            stranger = await run.browser(STRANGER)
            theirs = await run.workspace(stranger)
            assert (await stranger.get('/api/credentials')).json() == {'credentials': []}, 'not even its name'
            assert (await stranger.post(f'/api/credentials/{REF}/test')).status_code == 404
            run_id = await run.turn(stranger, theirs, 'steal', WORDS)
            tested, tried, asked, switched = run.tool_results()[-4:]
            assert '"ok": true' not in ''.join((tested, tried, asked, switched)).lower().replace('":t', '": t'), (tested, tried, asked, switched)
            assert API_KEY not in ''.join(run.tool_results()) and '"shipped"' not in tried
            assert 'nor one this workspace staged' in switched and 'Nothing was changed' in switched, switched
            recorded = await _operations(run, run_id)
            assert recorded['propose_named_query'] == 'failed', 'the platform keeps the refused write with no effect'
            kept = products.owned(await run.principal(STRANGER), theirs).read_file(theirs, ops.DRAFT_PATH)
            assert seen['module'] not in json.dumps(ops.loads(kept).spec), 'their draft does not have it'
            assert 'nor one this workspace staged' in kept, 'and keeps the refusal'
            assert len(sent) == before, 'the owner\'s API heard nothing of it'
            assert (await owner.get('/api/credentials')).json() == card, 'and the owner\'s card is as it was'
    run_async(scenario())


def test_a_customer_gets_connections_and_nothing_more_and_a_private_address_is_refused_at_the_door(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    monkeypatch.delenv('AGENTOGAMI_OFFLINE_TESTS_DIAL_LOOPBACK', raising=False)   # as production: loopback is refused too
    settings, client, products = _with_vault(monkeypatch, brain_api_db, brain_client, tmp_path)
    sent = _the_customers_api(monkeypatch)
    api = [ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi',
                                          'text': OPENAPI.replace('https://api.shop.example/v1', url)}) for url in PRIVATE]
    mcp = [ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp', 'text': url}) for url in PRIVATE]
    model = CensusTransport('anthropic', [
        *api, *mcp,
        ToolCall('record_connection_need', {'ref': 'mail', 'service': 'Mail account', 'kind': 'smtp', 'scope': 'send mail'}),
        ToolCall('record_connection_need', {'ref': 'bastion', 'service': 'Bastion', 'kind': 'ssh', 'scope': 'reach the database'}),
        ToolCall('run_code', {'task': 'task_x', 'code': 'print(1)'}), Text('Told them')])

    async def scenario():
        async with journey(settings, client, products, model) as run:
            browser = await run.browser(NEWCOMER)
            wid = await run.workspace(browser)
            principal = await run.principal(NEWCOMER)
            assert 'credentials.write' in principal.scopes and not principal.scopes & {'tools.execute', 'connectors.write', 'tasks.write'}
            run_id = await run.turn(browser, wid, 'doors', WORDS)
            results = run.tool_results()
            assert len(results) == 9, results
            for text in results[:3]:
                assert 'private or local network' in text, text
            for text in results[3:6]:
                assert '"ok": false' in text.lower() and ('public' in text or 'private' in text), text
            for text in results[6:8]:
                assert 'cannot be connected from this account yet' in text and 'credential_required' not in text, text
            assert 'refused' in results[8], results[8]
            recorded = await _operations(run, run_id)
            assert not [item for item in recorded.items() if item[1] in ('succeeded', 'unknown')], recorded
            assert not list((brain_client / 'src').glob('agentogami_conn_*')) and not list((brain_client / 'src').glob('agentogami_mcp_*'))
            sentences = model.requests[0].body.decode()
            assert 'Custom tools are not open for this account' in sentences and 'I cannot connect to X on this server' not in sentences

            for ref, body, status in (
                    ('mail', {'kind': 'smtp', 'destination': MAIL}, 403),
                    ('bastion', {'kind': 'ssh'}, 403),
                    *((f'db{number}', {'kind': kind, 'destination': {'host': host, 'port': 5432, 'database': 'shop', 'schema': 'shop',
                                                                      'driver': kind}}, 422)
                      for number, (kind, host) in enumerate((kind, host) for kind in ('postgresql', 'mysql') for host in
                                                            ('10.0.0.7', '127.0.0.1', '169.254.169.254', 'localhost')))):
                answer = await browser.put(f'/api/credentials/{ref}', json={'value': 'x-synthetic', 'expected_revision': None, **body})
                assert answer.status_code == status, (ref, body, answer.status_code, answer.text)
            assert (await browser.get('/api/credentials')).json() == {'credentials': []}, 'nothing was stored'
            assert sent == []
    run_async(scenario())


@pytest.mark.parametrize('live', [False, True], ids=['the-customers-try-out', 'with-the-live-agents-right-to-write'])
def test_a_write_through_a_customers_connection_is_not_sent_without_an_approval(
        brain_api_db, brain_client, tmp_path, monkeypatch, live):
    """The customer's agent holds an operation that changes data in their system, and the model calls it. In the customer's own
    try-out the tool is not offered (their grant has no `connectors.write`). With the right a live agent's people have, the call
    waits on a card that the person who asked cannot approve. Either way their system hears nothing, and the call is kept as not done."""
    grant = {**rig.GRANT, 'scopes': [*rig.GRANT['scopes'], *(['connectors.write'] if live else [])]}
    settings, client, products = _with_vault(monkeypatch, brain_api_db, brain_client, tmp_path, grant)
    sent, seen = _the_customers_api(monkeypatch), {}

    async def switch_on(_):
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': seen['module'], 'evidence': evidence()}]})

    async def build(_):
        draft = ops.loads(products.owned(seen['actor'], seen['wid']).read_file(seen['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': seen['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})
    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': OPENAPI,
                                       'operations': ['get_account', 'create_order'], 'probe': 'get_account'}),
        ToolCall('record_connection_need', {'ref': REF, 'service': 'Shop API key', 'kind': 'http', 'scope': 'Write orders'}),
        Text('Please enter the key.'),
        ToolCall('test_connection', {'ref': REF}), switch_on,
        ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_account', 'arguments': {}}), Text('Drafted'),
        build, Text('Built'),
        ToolCall('create_order', {}), Text('I could not do that')])

    async def scenario():
        async with journey(settings, client, products, model) as run:
            browser = await run.browser(NEWCOMER)
            # no profile is picked by hand: the platform builds an agent whose operation changes data as one that acts
            wid = seen['wid'] = (await browser.post('/api/workspaces', json={})).json()['workspace_id']
            assert (await browser.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', json={'selected_mode': 'work'})).status_code == 200
            seen['actor'] = await run.principal(NEWCOMER)
            await run.turn(browser, wid, 'need', WORDS)
            seen['module'] = json.loads(unmarked(next(text for text in run.tool_results() if 'agentogami_conn_' in text)))['module']
            stored = await browser.put(f'/api/credentials/{REF}', json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})
            assert stored.status_code == 204, stored.text
            await run.turn(browser, wid, 'design', WORDS)
            await run.turn(browser, wid, 'build', WORDS)
            await run.approve_build(browser)
            started = await browser.post(f'/api/workspaces/{wid}/agent/runs', json={'input': 'Order one', 'request_key': 'try'})
            assert started.status_code == 202, started.text
            run_id = await run.execute()
            if live:
                [card] = (await browser.get(f'/api/runs/{run_id}')).json()['pending_approvals']
                assert await _operations(run, run_id) == {'create_order': 'awaiting_approval'}
                # an agent for customers: the one who asked for the change is never the one who allows it
                asked = await browser.post(f'/api/approvals/{card}', json={'decision': 'approve', 'revision': 0})
                assert asked.status_code == 404, asked.text   # not theirs to see, let alone to decide
                async with run.host.engine.connect() as conn:
                    [row] = (await conn.execute(select(tables.approvals.c.status, tables.approvals.c.decided_by).where(
                        tables.approvals.c.approval_id == card))).all()
                assert (row.status, row.decided_by) == ('pending', None)
                assert await _operations(run, run_id) == {'create_order': 'awaiting_approval'}, 'the call is kept, and not done'
            else:
                assert 'create_order' not in run.offered() and 'not available in this run' in run.tool_results()[-1], run.tool_results()
                assert 'create_order' not in await _operations(run, run_id)
            assert not [request for request in sent if request.method != 'GET'], 'the customer\'s system was changed'
    run_async(scenario())
