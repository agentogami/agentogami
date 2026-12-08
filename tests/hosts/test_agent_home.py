"""05.24 owned named Home: native records only, no visit side effects."""
import copy
import hashlib
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import delete

from test_api import ALICE, BOB, CAROL, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.contracts import BudgetScopeKind, PrincipalKind
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator, authenticator_for
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.postgres
def test_t0524_home_reads_owned_named_agents_without_creating_or_inventing_spend(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            first = await api.client.get('/api/home', headers=ALICE)
            assert first.status_code == 200, first.text
            assert first.json() == {'agents': []}
            assert not api.kernel.client.root.joinpath('workspaces').exists()
            created = await api.client.post('/api/workspaces', headers=ALICE, json={})
            assert created.status_code == 201, created.text
            wid = created.json()['workspace_id']
            home = await api.client.get('/api/home', headers=ALICE)
            assert home.status_code == 200, home.text
            [agent] = home.json()['agents']
            assert agent == {'workspace_id': wid, 'name': 'New agent', 'status': 'draft',
                             'version': None, 'live_version': None, 'spend': None}   # F2: nothing is live
            for foreign in (BOB, CAROL):
                response = await api.client.get('/api/home', headers=foreign)
                assert response.status_code == 200, response.text
                assert response.json() == {'agents': []}
            assert len((await api.client.get('/api/workspaces', headers=ALICE)).json()['workspaces']) == 1

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0524_person_rename_persists_without_changing_engine_state_or_owner(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
            path = f'/api/workspaces/{wid}/name'
            before = (await api.client.get(f'/api/workspaces/{wid}/status', headers=ALICE)).json()
            renamed = await api.client.put(path, headers=ALICE, json={'name': '  Support helper  '})
            assert renamed.status_code == 200, renamed.text
            assert renamed.json() == {'name': 'Support helper'}
            assert (await api.client.get('/api/home', headers=ALICE)).json()['agents'][0]['name'] == 'Support helper'
            fresh = WorkspaceStore(root / 'workspaces').status(wid)
            assert fresh['agent_name'] == 'Support helper'
            unchanged = copy.deepcopy(fresh)
            unchanged.pop('agent_name')
            unchanged['updated_at'] = before['updated_at']
            assert unchanged == before
            for foreign in (BOB, CAROL):
                assert (await api.client.put(path, headers=foreign, json={'name': 'Stolen name'})).status_code == 404
            for body in ({'name': ''}, {'name': ' '}, {'name': 'x' * 129}, {'name': '\x00'},
                         {'name': 'Bypass', 'principal': before['principal']}, {'name': 'Bypass', 'spec_ref': {}}):
                assert (await api.client.put(path, headers=ALICE, json=body)).status_code == 422
            auth = await authenticator_for(api.kernel)
            alice = auth.authenticate(SimpleNamespace(headers=httpx.Headers(ALICE), query_params={}))
            for kind in (PrincipalKind.SERVICE, PrincipalKind.TRIGGER):
                token = f't0524-kind-refused-{kind.value}'
                other = Authenticator([(hashlib.sha256(token.encode()).digest(), alice.model_copy(update={'kind': kind}))])
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(api.kernel, other)), base_url='http://test') as client:
                    headers = {'Authorization': f'Bearer {token}'}
                    assert (await client.get('/api/home', headers=headers)).status_code == 404
                    assert (await client.put(path, headers=headers, json={'name': 'Wrong kind'})).status_code == 404
            assert WorkspaceStore(root / 'workspaces').status(wid)['agent_name'] == 'Support helper'

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0524_home_spend_uses_verified_workspace_root_budgets_and_missing_is_unavailable(api_db, tmp_path):
    root = api_client(tmp_path)
    model = CensusTransport('anthropic', [Text('Measured workspace answer'), Text('Unrelated answer')])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model) as api:
            wid = (await api.client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
            started = await api.client.post(f'/api/sessions/brain:{wid}/runs', headers=ALICE,
                json={'input': 'Measure this workspace', 'request_key': 'home-spend', 'mode': 'chat'})
            assert started.status_code == 202, started.text
            run_id = started.json()['run_id']
            [lease] = await api.kernel.runtime._claim_for_worker('home-test', 1)
            await api.kernel.runtime.execute(lease)
            result = (await api.client.get(f'/api/runs/{run_id}', headers=ALICE)).json()
            assert result['status'] == 'completed'
            assert result['usage']['settled']['amount'] > 0
            unrelated = await api.client.post('/api/sessions/unrelated-home-spend/runs', headers=ALICE,
                json={'input': 'Never include this spend', 'request_key': 'unrelated-home-spend', 'mode': 'chat'})
            assert unrelated.status_code == 202, unrelated.text
            [other_lease] = await api.kernel.runtime._claim_for_worker('home-test', 1)
            await api.kernel.runtime.execute(other_lease)
            [agent] = (await api.client.get('/api/home', headers=ALICE)).json()['agents']
            assert agent['spend'] == result['usage']
            assert agent['status'] == 'draft' and agent['version'] is None
            async with api.host.engine.begin() as connection:
                await connection.execute(delete(tables.budget_scopes).where(
                    tables.budget_scopes.c.key == run_id, tables.budget_scopes.c.kind == BudgetScopeKind.ROOT_RUN.value))
            [missing] = (await api.client.get('/api/home', headers=ALICE)).json()['agents']
            assert missing['spend'] is None

    on_the_host(root, scenario())
