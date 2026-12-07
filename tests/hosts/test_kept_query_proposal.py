"""04.88: native proposals may select only an owned, exact inert query draft."""
import json

import httpx
import pytest
from sqlalchemy import func, select

from clients.brain.test_asgi_brain import brain_api_db, _headers, _secrets
from test_database_design_journey import database_journey_client, _tool_results
from test_dedicated_connection import _seed_login
from test_api import no_network
from wiring_harness import edit_yaml, settings_for
from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
from agentogami.contracts import SecretRef
from brain.draft_check import check_draft
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['none', 'wrong-version', 'changed-source'])
def test_kept_query_native_proposal_checks_owned_source_without_build_authority(
        brain_api_db, database_journey_client, tmp_path_factory, change):
    root, tmp = database_journey_client, tmp_path_factory.mktemp('kp')
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'][0]['scopes'].extend(
        ['workspace.notes', 'workspace.propose', 'workspace.build']))
    settings, client = settings_for(brain_api_db, tmp, root), load_client(root, 'dev')
    products = ProductServices(tmp / 'w')
    draft = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Read approved orders.',
        'dials': {'max_cost_usd': 0.5}, 'registered_tools': [
            {'name': 'orders', 'version': 2 if change == 'wrong-version' else 1}]})
    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': 'Read approved orders with a fixed query'}),
        ToolCall('propose_spec', {'spec': draft}), Text('Draft checked')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                actor = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://proposal.test') as api:
                    wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id,
                        SecretRef(secret='orders'), '0', SqlDestination('db.test', 5432, 'orders', 'public'))
                    query = NamedQuery('orders', 'SELECT tenant_id,total FROM orders', {}, True, 'tenant_id', 2, 2000)
                    # the owner's stored login the query is pinned to (staging builds the binding from it; a manifest rereads it)
                    await _seed_login(host, actor, ref='orders', destination={'host': 'db.test', 'port': 5432,
                        'database': 'orders', 'schema': 'public', 'driver': 'postgresql'}, dedicated=False)
                    candidate = stage_kept_query(products, actor, wid, root, binding, query, version=1)
                    if change == 'changed-source':
                        path = root / 'src' / candidate['module'] / '__init__.py'
                        path.write_text(candidate['source'] + '# unreviewed change\n', encoding='utf-8')
                    # A person chooses ACT. This neither confirms the proposal
                    # nor supplies tool module metadata or approval authority.
                    selected = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})
                    assert selected.status_code == 200, selected.text
                    mode = await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})
                    assert mode.status_code == 200, mode.text
                    plain = check_draft(draft)
                    assert not plain.ok and any('no approved module' in finding.message for finding in plain.refusals)
                    async with host.engine.connect() as connection:
                        before = await connection.scalar(select(func.count()).select_from(tables.spec_snapshots))
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Propose the fixed query design', 'request_key': 'kept-draft'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime.claim('kept-draft', 1)
                    await kernel.runtime.execute(lease)
                    result = json.loads(_tool_results(model, 'propose_spec')[-1])
                    path = products.store()._proposal_path(wid, 'design/proposed-spec.json')
                    if change == 'none':
                        assert 'spec_hash' in result, result
                        assert json.loads(path.read_text(encoding='utf-8')) == json.loads(draft)
                    else:
                        assert result['ok'] is False and any(item['rule'] == 'compile' for item in result['refusals'])
                        assert not path.exists()
                    status = products.store().status(wid)
                    assert status.get('spec_ref') is None and status.get('build_keys', {}) == {}
                    assert (await api.get('/api/approvals', headers=_headers())).json() == []
                    async with host.engine.connect() as connection:
                        after = await connection.scalar(select(func.count()).select_from(tables.spec_snapshots))
                    assert before == after, 'draft validation must not register an AgentSpec'
    run_async(scenario())
