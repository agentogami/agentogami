"""05.25: the made-up sample world is readable by its owner only, is the host's own invented data, and says whether the agent can
be tried (it has a committed build)."""
import hashlib

import httpx
import pytest
from fastapi import FastAPI

from agentogami.contracts import Principal, PrincipalKind
from agentogami.capabilities.quality.models import QualityScope
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.brain_sample_world import sample_world_router
from agentogami.hosts.product import ProductServices
from agentogami.hosts.test_world import demo_fixture
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.testing.db import run_async

TOKEN = 'sample-world-token-0123456789abcdef'
HEADERS = {'Authorization': 'Bearer ' + TOKEN}


def app_for(tmp_path):
    principal = Principal(client_id='assist-minimal', tenant_id='tenant', subject_id='owner', kind=PrincipalKind.USER,
                          scopes=frozenset({'workspace.build'}))
    auth = Authenticator([(hashlib.sha256(TOKEN.encode()).digest(), principal)], identities=[CurrentIdentity(principal, frozenset())])
    store = WorkspaceStore(tmp_path)
    products = ProductServices(tmp_path, workspaces=store)
    app = FastAPI()
    app.include_router(sample_world_router(products, auth))
    return app, store, products, principal, products.create(principal)


def get(app, path, headers=HEADERS):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.get(path, headers=headers)
    return run_async(go())


def test_the_owner_reads_the_hosts_invented_world_and_whether_the_agent_is_built(tmp_path):
    app, store, products, principal, wid = app_for(tmp_path)
    response = get(app, f'/api/workspaces/{wid}/sample-world')
    assert response.status_code == 200, response.text
    world = response.json()
    exact = demo_fixture(QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id,
                                      subject_id=principal.subject_id, workspace_id=wid)).model_dump(mode='json', by_alias=True)
    [table] = world['tables']
    assert table['name'] == 'orders' and table['columns'] == ['id', 'customer_id', 'tenant_id', 'status', 'total']
    assert table['rows'] == exact['synthetic_rows']['orders'] and len(table['rows']) == 2
    assert world['provenance'] == 'synthetic:agentogami-demo-v1' == exact['provenance']
    assert world['made_up'] is True and world['built'] is False
    status = store.status(wid)
    with store.writer(wid):
        store._write_status(wid, {**status, 'spec_ref': {'client_id': 'c', 'name': 'n', 'version': '1', 'spec_hash': 'a' * 64}})
    assert get(app, f'/api/workspaces/{wid}/sample-world').json()['built'] is True


def test_nobody_else_reads_it(tmp_path):
    app, store, products, principal, wid = app_for(tmp_path)
    foreign = products.create(principal.model_copy(update={'subject_id': 'someone-else'}))
    assert get(app, f'/api/workspaces/{foreign}/sample-world').status_code == 404
    assert get(app, f'/api/workspaces/{wid}/sample-world', headers={}).status_code == 401
