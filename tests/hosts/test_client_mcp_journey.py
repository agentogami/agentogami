"""Item C: the brain connects a client's own MCP server by conversation.

The client gives the address in chat; the key goes only through the credential card (never chat); the platform lists the
server's tools with the stored key and classifies them (only `readOnlyHint: true` is a read); the brain switches the server on;
the built agent carries the server as its module and the pinned allowlist. On our own platform the built agent's try-out
cannot reach a loopback server (the guard), whatever the module says. The server is a real FastMCP app on loopback and is
reachable by the brain's staging and listing only through the test seam `client_mcp.PLATFORM_ALLOW_PRIVATE`."""
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import EffectClass, SpecRef
from brain import designer_ops as ops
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
WORDS = 'Look up and update records in our CRM server'
PURPOSE = 'Answer questions about CRM records and update them when staff approve.'
REF = 'mcp_crm_key'


def evidence(text=WORDS):
    return {'kind': 'client_words', 'text': text}


def test_the_brain_connects_an_mcp_server_the_key_stays_on_its_card_and_the_tools_are_classified(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    tmp = tmp_path_factory.mktemp('mj')
    monkeypatch.setattr(host_mcp, 'PLATFORM_ALLOW_PRIVATE', True)    # the test server is on loopback
    port = free_port()
    url = f'http://127.0.0.1:{port}/mcp'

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
    capture = {}

    async def design(_):
        found = json.loads(_tool_results(model, 'propose_connector')[-1])
        capture['discovered'] = found
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
            {'op': 'add_mcp_server', 'name': 'crm', 'tools': ['lookup', 'change'], 'evidence': evidence()}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})

    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp', 'text': url}),
        ToolCall('record_connection_need', {'ref': REF, 'service': 'CRM server key', 'kind': 'http',
                                            'scope': 'Read and update CRM records'}), Text('Please enter the key on the card.'),
        ToolCall('test_connection', {'ref': REF}), Text('Tested'),
        ToolCall('propose_connector', {'name': 'crm', 'source': 'mcp_discover', 'text': 'discover'}), Text('Listed'),
        design, Text('Drafted'), build, Text('Build complete'),
        ToolCall('mcp__crm__lookup', {'thing': 'order 7'}), Text('The server could not be reached.')])

    async def scenario():
        fake = Fake()
        async with serve(fake, port=port):
            deps = await host_brain_deps(settings, client, secrets, products=products)
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                async with open_kernel(host, client, http_client=http, client_deps=deps,
                                       _task_sandbox=configured_task_sandbox()) as kernel:
                    authority = await authenticator_for(kernel)
                    app = create_app(kernel, authority, products=products)
                    actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://mcp.test') as api:
                        async def turn(key, *, target=False):
                            path = (f"/api/workspaces/{capture['wid']}/agent/runs" if target else
                                    f"/api/sessions/brain:{capture['wid']}/runs")
                            response = await api.post(path, headers=_headers(), json={'input': WORDS, 'request_key': key})
                            assert response.status_code == 202, response.text
                            [lease] = await kernel.runtime.claim('mcp-journey', 1)
                            assert lease.run_id == response.json()['run_id']
                            await kernel.runtime.execute(lease)
                            return lease.run_id
                        wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                        assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                            json={'selected_mode': 'work'})).status_code == 200
                        await turn('need')
                        connected = json.loads(_tool_results(model, 'propose_connector')[-1])
                        assert connected['ok'] is True and connected['ref'] == REF and connected['module'].startswith('agentogami_mcp_'), connected
                        assert fake.auth_headers == [], 'connecting only records the address: nothing was called'
                        assert (brain_client / 'src' / connected['module'] / '__init__.py').exists()
                        # the client enters the key on the card the brain opened; the brain tests it by listing the tools
                        stored = await api.put(f'/api/credentials/{REF}', headers=_headers(),
                            json={'value': SERVER_KEY, 'kind': 'http', 'expected_revision': None})
                        assert stored.status_code == 204, stored.text
                        await turn('test')
                        tested = json.loads(_tool_results(model, 'test_connection')[-1])
                        assert tested['ok'] is True and tested['error'] is None, tested
                        assert f'Bearer {SERVER_KEY}' in fake.auth_headers
                        [card] = await app.state.credentials.current_tests(actor, [REF])
                        assert card['current_success'] is True, 'a passed key test is the key\'s current test'
                        await turn('discover')
                        found = capture['discovered'] = json.loads(_tool_results(model, 'propose_connector')[-1])
                        assert {tool['name']: tool['kind'] for tool in found['tools']} == {
                            'lookup': 'read', 'change': 'write', 'sloppy': 'write', 'plain': 'write'}
                        await turn('design')
                        designed = json.loads(_tool_results(model, 'propose_agent_ops')[-1])
                        assert designed['ok'] is True, designed
                        build_run = await turn('build')
                        pending = (await api.get('/api/approvals', headers=_headers())).json()
                        [build_card] = [item for item in pending if item['run_id'] == build_run]
                        decided = await api.post(f"/api/approvals/{build_card['approval_id']}", headers=_headers(),
                            json={'decision': 'approve', 'revision': build_card['revision']})
                        assert decided.status_code == 200, decided.text
                        [lease] = await kernel.runtime.claim('mcp-journey', 1)
                        await kernel.runtime.execute(lease)
                        ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
                        target = await kernel.composer._snapshot(ref)
                        assert found['module'] in target.tools.modules and 'crm' in target.mcp
                        allow = target.mcp['crm'].allow
                        assert set(allow) == {'lookup', 'change'}, 'only the tools the brain chose'
                        assert allow['lookup'].effect is EffectClass.READ and allow['change'].effect is EffectClass.WRITE_UNSAFE
                        assert allow['change'].approval == 'always'
                        # on OUR platform the built agent's try-out cannot reach a server on a private address, whatever its module
                        # says: the guard refuses the connection, so the server sees nothing more
                        seen = len(fake.auth_headers)
                        await turn('tryout', target=True)
                        assert len(fake.auth_headers) == seen, 'the platform reached a loopback MCP server'
                        assert [call for call in fake.calls if call[0] == 'lookup'] == []
                        # nothing the client entered, nor the server's key, is in the model's requests, the module or the spec
                        everything = '\n'.join(request.body.decode() for request in model.requests)
                        assert SERVER_KEY not in everything
                        assert SERVER_KEY not in (brain_client / 'src' / found['module'] / '__init__.py').read_text()
                        assert SERVER_KEY not in json.dumps(target.model_dump(mode='json'))
    run_async(scenario())
