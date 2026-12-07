"""the live uc22 sequence through the real host (scripted brain, real kernel and Postgres): a key card follows the draft.

The brain stages a connector and opens its key card (turn 2 of the live run), switches the connector on (turn 3), the client says
they do not use it and the brain switches it off (turn 4). The Review card, the blueprint tile and the chat transcript then show
the card as withdrawn (no longer part of the agent): Learn passes without it, no Go live reason names it, and the client's Skip is
refused because nothing waits for them. Attack: while the connector is in the draft, a removal the brain records for another
module withdraws nothing and no tool marks the key as present. The connector coming back makes the card count again.

Go live itself (a passing self-test, the approval, the click) is replayed on the designer flow in
test_d591_withdrawn_golive.py; the host computes the same sources for both."""
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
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
WORDS = 'Our contacts are in HubSpot. Follow up with our webinar leads.'
DECLINED = 'Please do not ask for a HubSpot login and do not build a connection.'
BACK = 'We changed our mind: connect HubSpot after all.'
PURPOSE = 'Draft follow-up emails for webinar leads.'
OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'HubSpot contacts'}, 'servers': [{'url': 'https://api.hubapi.example/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/properties': {'get': {'operationId': 'listProperties', 'summary': 'Contact properties'}}},
})
OTHER = 'agentogami_conn_' + '0' * 64   # a module this workspace never staged


def test_a_removed_connectors_key_card_is_withdrawn_and_comes_back_with_the_connector(brain_api_db, brain_client, tmp_path_factory):
    tmp = tmp_path_factory.mktemp('d591')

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

    def module():
        return json.loads(_tool_results(model, 'propose_connector')[-1])['module']

    async def need(_):
        staged = json.loads(_tool_results(model, 'propose_connector')[-1])
        capture['ref'] = staged['refs'][0]
        return ToolCall('record_connection_need', {'ref': capture['ref'], 'service': 'HubSpot (contacts, read only)',
                                                   'kind': 'http', 'scope': 'Read contacts'})

    def set_tool(name, present, words):
        async def call(_):
            return ToolCall('propose_agent_ops', {'ops': ([{'op': 'set_purpose', 'text': PURPOSE,
                                                             'evidence': {'kind': 'client_words', 'text': WORDS}}]
                                                           if name == 'design' else []) + [
                {'op': 'set_tool', 'module': OTHER if name == 'attack' else module(), 'present': present,
                 'evidence': {'kind': 'client_words', 'text': words}}]})
        return call

    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_connector', {'name': 'hubspot', 'source': 'openapi', 'text': OPENAPI}),
        need, Text('Please enter the key on the card.'),
        set_tool('design', True, WORDS), Text('Drafted with HubSpot.'),
        set_tool('attack', False, WORDS), Text('Removed something else.'),
        set_tool('remove', False, DECLINED), ToolCall('project_read', {'path': 'connections.md'}), Text('HubSpot is out of the draft.'),
        set_tool('back', True, BACK), ToolCall('project_read', {'path': 'connections.md'}), Text('HubSpot is back in the draft.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://d591.test') as api:
                    async def turn(key, words):
                        response = await api.post(f"/api/sessions/brain:{capture['wid']}/runs", headers=_headers(),
                                                  json={'input': words, 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('d591-journey', 1)
                        await kernel.runtime.execute(lease)

                    async def read():
                        wid = capture['wid']
                        review = (await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())).json()
                        transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
                        blueprint = (await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())).json()
                        cards = [part for message in transcript['messages'] for part in message['parts']
                                 if part['kind'] == 'credential_request']
                        tile = next(item for item in blueprint['tiles'] if item['key'] == 'connections')
                        return review, cards, tile

                    def source(review):
                        return [(item['key'], item['state']) for item in review['sources'] if item['kind'] == 'connection']

                    capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})).status_code == 200
                    await turn('need', WORDS)
                    ref = capture['ref']
                    review, cards, tile = await read()
                    assert source(review) == [(ref, 'pending')] and 'withdrawn' not in cards[0]
                    # turn 3: switched on; the reason names the card and both ways out
                    await turn('design', WORDS)
                    assert json.loads(_tool_results(model, 'propose_agent_ops')[-1])['ok'] is True
                    review, cards, tile = await read()
                    learn = next(item for item in review['phases'] if item['phase'] == 'learn')
                    assert source(review) == [(ref, 'pending')]
                    assert learn['reasons'] == [f'Enter the key on the card for {ref}, or ask the designer to remove that connection']
                    # the attack: a removal recorded for a module that is not this connector withdraws nothing
                    await turn('attack', WORDS)
                    assert json.loads(_tool_results(model, 'propose_agent_ops')[-1])['ok'] is True
                    review, cards, tile = await read()
                    assert source(review) == [(ref, 'pending')] and not any('withdrawn' in card for card in cards)
                    assert tile['state'] == 'needs_you', 'no tool marks the key as present'
                    # turn 4: the client declines and the brain removes the connector: the card is withdrawn by the host
                    await turn('remove', DECLINED)
                    assert json.loads(_tool_results(model, 'propose_agent_ops')[-1])['ok'] is True
                    review, cards, tile = await read()
                    assert source(review) == [(ref, 'withdrawn')]
                    assert next(item for item in review['phases'] if item['phase'] == 'learn')['status'] == 'passed'
                    assert not any(ref in reason for reason in review['deliver']['reasons'] + review['blockers']), review
                    assert [card.get('withdrawn') for card in cards] == [True]
                    # the brain's own read of its connection records says the request waits for nothing (the stored note is kept: the
                    # credentials custodian reads it at the workspace's retirement)
                    note = _tool_results(model, 'project_read')[-1]
                    assert 'Withdrawn by the platform' in note and ref in note.split('Withdrawn by the platform', 1)[1], note
                    stored = products.owned(capture['actor'], wid).read_file(wid, 'connections.md')
                    assert ref in stored
                    assert tile['state'] != 'needs_you', tile
                    # nothing waits for the client, so their Skip records nothing
                    skipped = await api.post(f'/api/workspaces/{wid}/designer/sources/waive', headers=_headers(),
                                             json={'key': ref, 'request_id': 'skip-1'})
                    assert skipped.status_code == 409, skipped.text
                    # the connector comes back: the same card counts again and asks for the key
                    await turn('back', BACK)
                    assert json.loads(_tool_results(model, 'propose_agent_ops')[-1])['ok'] is True
                    review, cards, tile = await read()
                    assert source(review) == [(ref, 'pending')] and not any('withdrawn' in card for card in cards)
                    assert tile['state'] == 'needs_you'
                    assert 'Withdrawn by the platform' not in _tool_results(model, 'project_read')[-1]
    run_async(scenario())
