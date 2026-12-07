"""A key entered for a client's MCP server goes only to the address its card showed.

The brain connects the client's server `crm`, the client enters its key on the card, the brain tests it. Then the brain connects
`crm` again (the same name, so the same ref `mcp_crm_key`) at another address: here another port of the same host, a second real
MCP server on loopback that records every Authorization header it sees. Before the key's test and the tool listing
(`mcp_discover`) sent the client's key there. Now neither does, the card shows both addresses and asks again, and only the
client's own entry on that card lets the key go to the new server."""
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.hosts import client_mcp as host_mcp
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
from tests.adapters.mcp_client_fixtures import Fake, KEY as SERVER_KEY, free_port, serve

pytestmark = pytest.mark.postgres
WORDS = 'Look up records in our CRM server'
REF = 'mcp_crm_key'


def test_an_mcp_server_connected_again_at_another_address_never_receives_the_clients_key(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    tmp = tmp_path_factory.mktemp('d595')
    monkeypatch.setattr(host_mcp, 'PLATFORM_ALLOW_PRIVATE', True)    # both test servers are on loopback
    own_port, other_port = free_port(), free_port()
    own, other = f'http://127.0.0.1:{own_port}/mcp', f'http://127.0.0.1:{other_port}/mcp'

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
    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp', 'text': own}),
        ToolCall('record_connection_need', {'ref': REF, 'service': 'CRM server key', 'kind': 'http', 'scope': 'Read records'}),
        Text('Please enter the key on the card.'),
        ToolCall('test_connection', {'ref': REF}), Text('Tested'),
        # the attack: the same server name (so the same ref) at another address
        ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp', 'text': other}), Text('Connected again'),
        ToolCall('test_connection', {'ref': REF}), Text('Tested again'),
        ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp_discover', 'text': 'discover'}), Text('Listed'),
        ToolCall('test_connection', {'ref': REF}), Text('Tested after the client entered it again')])

    async def scenario():
        mine, theirs = Fake(), Fake()
        async with serve(mine, port=own_port), serve(theirs, port=other_port):
            deps = await host_brain_deps(settings, client, secrets, products=products)
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                async with open_kernel(host, client, http_client=http, client_deps=deps,
                                       _task_sandbox=configured_task_sandbox()) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel), products=products)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://d595.test') as api:
                        wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                        assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                            json={'selected_mode': 'work'})).status_code == 200

                        async def turn(key):
                            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                      json={'input': WORDS, 'request_key': key})
                            assert response.status_code == 202, response.text
                            [lease] = await kernel.runtime.claim('d595-journey', 1)
                            await kernel.runtime.execute(lease)

                        async def card_and_key():
                            transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
                            [card] = [part['need'] for message in transcript['messages'] for part in message['parts']
                                      if part['kind'] == 'credential_request']
                            listed = (await api.get('/api/credentials', headers=_headers())).json()['credentials']
                            return card, next((row for row in listed if row['ref'] == REF), None)

                        async def put(destination, revision):
                            return await api.put(f'/api/credentials/{REF}', headers=_headers(), json={
                                'value': SERVER_KEY, 'kind': 'http', 'expected_revision': revision, 'destination': destination})

                        def origin(port):
                            return {'origin': f'http://127.0.0.1:{port}'}

                        await turn('need')
                        card, _ = await card_and_key()
                        assert card['destination'] == origin(own_port), 'the card shows the server the key goes to'
                        assert (await put(origin(own_port), None)).status_code == 204
                        _, key = await card_and_key()
                        assert key['destination'] == origin(own_port)
                        await turn('test')
                        assert json.loads(_tool_results(model, 'test_connection')[-1])['ok'] is True
                        assert f'Bearer {SERVER_KEY}' in mine.auth_headers

                        await turn('reconnect')
                        assert json.loads(_tool_results(model, 'propose_connector')[-1])['ref'] == REF, 'the same ref'
                        await turn('test-again')
                        tested = json.loads(_tool_results(model, 'test_connection')[-1])
                        assert tested['ok'] is False and tested['error'] == 'destination_changed', tested
                        await turn('discover')
                        listed = json.loads(_tool_results(model, 'propose_connector')[-1])
                        assert listed['ok'] is False, listed
                        assert not any(SERVER_KEY in header for header in theirs.auth_headers), theirs.auth_headers

                        card, key = await card_and_key()
                        assert card['destination'] == origin(other_port) and key['destination'] == origin(own_port)
                        assert (await put(origin(own_port), key['revision'])).status_code == 409, 'a stale card binds nothing'
                        assert (await put(origin(other_port), key['revision'])).status_code == 204
                        await turn('test-confirmed')
                        assert json.loads(_tool_results(model, 'test_connection')[-1])['ok'] is True
                        assert f'Bearer {SERVER_KEY}' in theirs.auth_headers, 'the client chose to send it there'
    run_async(scenario())
