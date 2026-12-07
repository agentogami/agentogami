"""05.24: governed proposal display metadata survives a host restart."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from clients.brain.test_designer_isolation import _services
from clients.brain.test_designer_kernel import brain_api_db, brain_client, designer_client, TOKENS, _secrets
from agentogami.testing.brain_build import _BindOnlyHost
from agentogami.hosts.brain import brain_client_services
from agentogami.hosts.product import ProductServices
from agentogami.testing.brain_designer import headers, serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture
def title_root():
    # Existing native build/proposal fixtures use a short root on Windows:
    # hashed owners plus deterministic snapshot names otherwise exceed MAX_PATH.
    with TemporaryDirectory(prefix='f0524-') as folder:
        yield Path(folder)


@pytest.mark.postgres
def test_t0524_typed_proposal_title_restarts_as_home_default_without_engine_authority(
        brain_api_db, designer_client, title_root):
    settings, products, host, bound = _services(brain_api_db, title_root, designer_client)
    draft = {'v': 1, 'toggles': {}, 'system_prompt': 'Answer briefly.', 'dials': {'max_cost_usd': 0.5}}
    title = '<b>راهنمای پشتیبانی</b>'
    model = CensusTransport('anthropic', [ToolCall('propose_spec', {
        'spec': json.dumps(draft), 'design_title': title}), Text('Proposed.')])

    async def scenario():
        async with serving_designer(settings, designer_client, model, destination=bound,
                secrets=_secrets(), products=products) as rig:
            wid = (await rig.api.post('/api/workspaces', headers=headers(TOKENS['alice']), json={})).json()['workspace_id']
            before = products.store().status(wid)
            run_id = await rig.start(f'brain:{wid}', token=TOKENS['alice'], request_key='typed-home-title')
            await rig.execute(run_id)
            [operation] = await rig.rows("SELECT status,receipt FROM operations WHERE run_id=:r AND tool='propose_spec'", r=run_id)
            assert operation['status'] == 'succeeded', operation
            result = json.loads(operation['receipt']['model_result'])
            assert result['design_title'] == title
            canonical = json.dumps(draft, indent=2)
            assert result['spec_hash'] == 'sha256:' + hashlib.sha256(canonical.encode()).hexdigest()
            assert products.store().read_file(wid, 'design/proposed-spec.json') == canonical
            after = products.store().status(wid)
            after['updated_at'] = before['updated_at']  # existing event timestamp, not title authority
            assert after == before
            assert not host.resident
            assert (await rig.api.get('/api/home', headers=headers(TOKENS['alice']))).json()['agents'][0]['name'] == title
        fresh = ProductServices(title_root / 'w')
        fresh_host = _BindOnlyHost()
        fresh_bound = brain_client_services(settings.client_id, fresh, fresh_host,
            budget_ceiling=designer_client.spec.budget.per_run)
        later = CensusTransport('anthropic', [ToolCall('propose_spec', {
            'spec': json.dumps(draft), 'design_title': 'Later model name'}), Text('Proposed again.')])
        async with serving_designer(settings, designer_client, later, destination=fresh_bound,
                secrets=_secrets(), products=fresh) as restarted:
            assert (await restarted.api.get('/api/home', headers=headers(TOKENS['alice']))).json()['agents'][0]['name'] == title
            for actor in ('bob', 'carol'):
                assert (await restarted.api.get('/api/home', headers=headers(TOKENS[actor]))).json() == {'agents': []}
            renamed = await restarted.api.put(f'/api/workspaces/{wid}/name', headers=headers(TOKENS['alice']),
                json={'name': 'My helper'})
            assert renamed.status_code == 200, renamed.text
            run_id = await restarted.start(f'brain:{wid}', token=TOKENS['alice'], request_key='person-name-wins')
            await restarted.execute(run_id)
            [operation] = await restarted.rows("SELECT status,receipt FROM operations WHERE run_id=:r AND tool='propose_spec'", r=run_id)
            assert operation['status'] == 'succeeded', operation
            assert json.loads(operation['receipt']['model_result'])['design_title'] == 'Later model name'
            assert (await restarted.api.get('/api/home', headers=headers(TOKENS['alice']))).json()['agents'][0]['name'] == 'My helper'
            assert ProductServices(title_root / 'w').store().status(wid)['agent_name'] == 'My helper'

    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('failure', ['invalid-spec', 'invalid-title'])
def test_t0524_refused_native_proposal_never_publishes_a_home_title(
        brain_api_db, designer_client, tmp_path, failure):
    settings, products, host, bound = _services(brain_api_db, tmp_path, designer_client)
    draft = {'v': 1, 'toggles': {}, 'system_prompt': 'Answer briefly.', 'dials': {'max_cost_usd': 0.5}}
    if failure == 'invalid-spec':
        draft['dials']['max_cost_usd'] = 60.0
    title = 'Unaccepted model name' if failure == 'invalid-spec' else 'Misleading\u202elabel'
    model = CensusTransport('anthropic', [ToolCall('propose_spec', {'spec': json.dumps(draft), 'design_title': title}), Text('Refused.')])

    async def scenario():
        async with serving_designer(settings, designer_client, model, destination=bound,
                secrets=_secrets(), products=products) as rig:
            wid = (await rig.api.post('/api/workspaces', headers=headers(TOKENS['alice']), json={})).json()['workspace_id']
            run_id = await rig.start(f'brain:{wid}', token=TOKENS['alice'], request_key='refused-home-title')
            await rig.execute(run_id)
            assert products.store()._events(wid) == []
            assert not (products.store()._find(wid) / 'design/proposed-spec.json').exists()
            [agent] = (await rig.api.get('/api/home', headers=headers(TOKENS['alice']))).json()['agents']
            assert agent['name'] == 'New agent' and agent['status'] == 'draft'
            assert not host.resident

    run_async(scenario())
