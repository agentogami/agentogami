"""05.24 Home state follows actual native build/approval/binding records."""
import hashlib
import json

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who
from test_api import no_network
from wiring_harness import settings_for

from developer_harness import serve_state, write_state

from agentogami.contracts import SpecRef
from agentogami.hosts import brain_home
from agentogami.hosts.api import create_app
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_t0524_home_needs_you_building_and_live_follow_actual_native_records(brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    """A committed build is `ready`, never `live`, until the host's one live fact holds (the person's Go live click AND a
    real receipt or this server's deployer serving it); `list_my_agents` says exactly what /api/home says at every step."""
    tmp_path = tmp_path_factory.mktemp('home-build')
    spool = tmp_path / 'spool'
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(spool))     # this server serves agents; its deployer is the state file below
    deploy_path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(_who(settings.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'A Home status proof.',
                         'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    model = CensusTransport('anthropic', [ToolCall('brain.build_agent', {
        'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
        Text('Actual build completed.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    selected = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})
                    assert selected.status_code == 200, selected.text
                    initial = (await api.get('/api/home', headers=_headers())).json()['agents'][0]
                    assert initial['status'] == 'draft' and initial['spend'] is None
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Build the status proof', 'request_key': 'home-native-build'})
                    assert started.status_code == 202, started.text
                    run_id = started.json()['run_id']
                    [lease] = await kernel.runtime._claim_for_worker('home-status', 1)
                    await kernel.runtime.execute(lease)
                    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
                    [attention] = (await api.get('/api/home', headers=_headers())).json()['agents']
                    assert attention['status'] == 'needs_you' and attention['version'] is None
                    assert products.store().status(wid).get('spec_ref') is None
                    decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': pending['revision']})
                    assert decided.status_code == 200, decided.text
                    [building] = (await api.get('/api/home', headers=_headers())).json()['agents']
                    assert building['status'] == 'building' and building['version'] is None
                    [lease] = await kernel.runtime._claim_for_worker('home-status', 1)
                    await kernel.runtime.execute(lease)
                    async def same_as_home():
                        """T-BF2c parity: the brain's list_my_agents reads the same projection as /api/home."""
                        [home] = (await api.get('/api/home', headers=_headers())).json()['agents']
                        listed = await brain_home.home_facet(kernel, products, authority, _who(settings.client_id)).agents(None)
                        [agent] = listed['agents']
                        assert (agent['status'], agent['committed_version'], agent['live_version']) == (
                            home['status'], home['version'], home['live_version'])
                        return home
                    built = await same_as_home()
                    assert built['status'] == 'ready' and built['version'] == 1, 'a committed build is not live'
                    result = (await api.get(f'/api/runs/{run_id}', headers=_headers())).json()
                    assert built['spend'] == result['usage']
                    binding = products.store().status(wid)['spec_ref']
                    ref = SpecRef.model_validate(binding)
                    owner = _who(settings.client_id)
                    record_spec_decision(products.owned(owner, wid), wid, owner, ref, decision='confirm', request_id='go-live',
                                         subject=DELIVER_SUBJECT)
                    assert (await same_as_home())['status'] == 'ready', 'the Go live click alone is not live'
                    write_state(spool, serve_state(wid, spec=ref))
                    live = await same_as_home()
                    assert (live['status'], live['version'], live['live_version']) == ('live', 1, 1), 'this server serves exactly the committed build'
                    assert 'stopped' not in live
                    write_state(spool, serve_state(wid, spec=ref, kind='stop', status='stopped', serving=False))
                    stopped = await same_as_home()
                    assert stopped['status'] == 'ready', 'a stopped agent is not live'
                    assert stopped['stopped'] is True, 'and Home says it was stopped, so it is not listed as waiting for the person'
                    renamed = await api.put(f'/api/workspaces/{wid}/name', headers=_headers(), json={'name': 'Home helper'})
                    assert renamed.status_code == 200, renamed.text
                    assert products.store().status(wid)['spec_ref'] == binding

    run_async(scenario())
