"""05.26 exact canonical destination, selection and approved-build evidence."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json

import httpx
import pytest
from sqlalchemy import insert, update
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values
from test_api import no_network
from test_http_credential_probe import declaration
from test_sealed_credentials import KEY, KEY_REF, VALUE
from wiring_harness import edit_yaml, key_secrets, settings_for

from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.knowledge.store import KnowledgeStore, ingest_results
from agentogami.contracts import TenantScope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.policy import scope_of
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
DRAFT = {'v': 1, 'toggles': {}, 'system_prompt': 'Answer the order team.', 'dials': {'max_cost_usd': 0.5}}
NEED = {'ref': 'http-key', 'service': 'Orders API', 'kind': 'http', 'scope': 'Read orders'}


@pytest.fixture
def blueprint_client(tmp_path_factory, monkeypatch):
    root = brain_client.__wrapped__(tmp_path_factory.mktemp('bc'), monkeypatch)
    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0]['scopes'] += ['workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write']
    edit_yaml(root / 'deploy/dev.yaml', configure)
    return root


@asynccontextmanager
async def blueprint_host(schema, tmp, root, model, *, settings=None):
    settings = settings or settings_for(schema, tmp, root)
    client = load_client(root, 'dev')
    products = ProductServices(tmp / 'w')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    deps = await host_brain_deps(settings, client, secrets, products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps,
                _task_sandbox=configured_task_sandbox()) as kernel:
            def factory(**kwargs):
                return httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
                    httpx.Response(200, json={'account_id': 'configured-account'})), trust_env=False)
            app = create_app(kernel, await authenticator_for(kernel), products=products,
                _credential_http_probes=(declaration(settings.client_id),), _credential_http_client_factory=factory)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://blueprint.test') as api:
                yield api, app, kernel, products


async def design_turn(api, kernel, wid, key):
    response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
        json={'input': 'Design the order helper.', 'mode': 'work', 'request_key': key})
    assert response.status_code == 202, response.text
    [lease] = await kernel.runtime.claim('blueprint-records', 1)
    assert lease.run_id == response.json()['run_id']
    await kernel.runtime.execute(lease)
    return lease.run_id


def test_t0526_connection_claim_rotation_and_foreign_receipt_cannot_verify(blueprint_client, brain_api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp('br')
    destination = {'host': 'orders.example.com', 'port': 5432, 'database': 'orders', 'schema': 'public', 'driver': 'postgresql'}
    sql_need = {**NEED, 'ref': 'orders-db', 'kind': 'postgresql', 'destination': destination}
    model = CensusTransport('anthropic', [ToolCall('record_connection_need', NEED), Text('The connection works perfectly.'),
        ToolCall('record_connection_need', sql_need), Text('The requested database is ready.')])
    async def scenario():
        async with blueprint_host(brain_api_db, tmp, blueprint_client, model) as (api, app, kernel, products):
            wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            foreign = (await api.post('/api/workspaces', headers=_headers('bob'), json={})).json()['workspace_id']
            await design_turn(api, kernel, wid, 'connection')
            async def read(workspace=wid):
                response = await api.get(f'/api/workspaces/{workspace}/blueprint', headers=_headers())
                assert response.status_code == 200, response.text
                return response.json(), next(tile for tile in response.json()['tiles'] if tile['key'] == 'connections')
            before, tile = await read()
            assert tile['state'] == 'needs_you'
            assert VALUE not in json.dumps(before) and KEY not in json.dumps(before)
            saved = await api.put('/api/credentials/http-key', headers=_headers(),
                json={'value': VALUE, 'kind': 'http', 'expected_revision': None})
            assert saved.status_code == 204
            assert (await read())[1]['state'] != 'verified'
            assert (await api.post('/api/credentials/http-key/test', headers=_headers())).json()['ok']
            verified, tile = await read()
            assert tile['state'] == 'verified', tile
            assert tile['evidence'] and VALUE not in json.dumps(verified)
            assert (await api.get(f'/api/workspaces/{foreign}/blueprint', headers=_headers())).status_code == 404
            other = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            assert (await read(other))[1]['state'] == 'not_started', 'same credential name is not a workspace association'
            assert (await api.put('/api/credentials/http-key', headers=_headers(),
                json={'value': VALUE + '-rotated', 'kind': 'http', 'expected_revision': 0})).status_code == 204
            rotated, tile = await read()
            assert tile['state'] == 'needs_you' and rotated['fingerprint'] != verified['fingerprint']
            assert (await api.post('/api/credentials/http-key/test', headers=_headers())).json()['ok'] is False
            assert (await read())[1]['state'] != 'verified'
            await design_turn(api, kernel, other, 'sql-destination')
            class Driver:
                async def probe(self, target, credential):
                    assert target.driver == 'postgresql'
                    # The fake driver replaces network I/O only. The real
                    # custodian writes the revision-bound test result.
            app.state.credentials._probe_driver = Driver()
            assert (await api.put('/api/credentials/orders-db', headers=_headers(),
                json={'value': VALUE, 'kind': 'postgresql', 'expected_revision': None, 'destination': destination})).status_code == 204
            assert (await api.post('/api/credentials/orders-db/test', headers=_headers())).json()['ok']
            assert (await read(other))[1]['state'] == 'verified'
            assert (await api.put('/api/credentials/orders-db', headers=_headers(), json={'value': VALUE,
                'kind': 'postgresql', 'expected_revision': 0, 'destination': {**destination, 'database': 'different'}})).status_code == 204
            assert (await api.post('/api/credentials/orders-db/test', headers=_headers())).json()['ok']
            assert (await read(other))[1]['state'] == 'needs_you', 'a passed test for another destination cannot certify the requested database'
    run_async(scenario())


def test_t0526_knowledge_requires_latest_owned_workspace_selection(blueprint_client, brain_api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp('bk')
    edit_yaml(blueprint_client / 'agent.yaml', lambda raw: raw.update(
        capabilities={**raw.get('capabilities', {}), 'memory': {}, 'retrieval': {'index': 'manuals'}}))
    edit_yaml(blueprint_client / 'deploy/dev.yaml', lambda raw: raw.update(
        capabilities={**raw.get('capabilities', {}), 'retrieval': {'indexes': {'manuals': {
            'scheme': 'https', 'host': 'docs.example.test', 'credential': {'secret': 'test-docs-key'}}}}}))
    model = CensusTransport('anthropic', [Text('All pages were read.'), Text('Other workspace pages.')])
    async def scenario():
        async with blueprint_host(brain_api_db, tmp, blueprint_client, model) as (api, app, kernel, products):
            principal = (await app.state.credentials._authority.current(kernel.host.settings.client_id, 't1', 'u1')).principal
            wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            other = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            rid = await design_turn(api, kernel, wid, 'knowledge')
            foreign_rid = await design_turn(api, kernel, other, 'foreign-knowledge')
            content = json.dumps({**DRAFT, 'toggles': {'rag_quality': True}})
            products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
            checked = await api.get(f'/api/workspaces/{wid}/composition', headers=_headers())
            assert checked.json()['knowledge_indexes'] == ['manuals'], checked.text
            scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
            store = KnowledgeStore(kernel.host.engine)
            await store.create_index('manuals', scope=scope, model_id='test:embed', dimensions=768)
            async with kernel.host.units(scope_of(principal)) as uow:
                run = await uow.runs.get(rid)
            choice = {'principal': run.principal.model_dump(mode='json'), 'scope': run.scope.model_dump(mode='json'),
                'model_id': 'test:embed', 'dimensions': 768, 'kind': 'pages', 'sources': ['https://example.com/help']}
            when = datetime(2026, 1, 1, tzinfo=timezone.utc)
            async def seed(job, run_id, state, at, *, owner='u1', selection=choice):
                async with kernel.host.engine.begin() as connection:
                    await connection.execute(insert(ingest_results).values(client_id=scope.client_id,
                        tenant_id=scope.tenant_id, job_id=job, index_name='manuals', owner_subject_id=owner,
                        run_id=run_id, selection=selection, state=state, pages_read=1, pages_skipped=[], chunks=2,
                        tokens=10, cost={'amount': 0, 'usage_complete': True}, created_at=at))
            async def read():
                response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                assert response.status_code == 200, response.text
                return next(tile for tile in response.json()['tiles'] if tile['key'] == 'knowledge')
            await seed('foreign-job', foreign_rid, 'complete', when)
            assert (await read())['state'] == 'drafted', 'foreign workspace ingest cannot certify this index'
            await seed('owned-job', rid, 'complete', when)
            assert (await read())['state'] == 'verified'
            await seed('new-selection', rid, 'partial', when + timedelta(seconds=1))
            assert (await read())['state'] == 'drafted', 'new partial selection invalidates older success'
            async with kernel.host.engine.begin() as connection:
                await connection.execute(update(ingest_results).where(ingest_results.c.job_id == 'new-selection')
                    .values(state='complete', selection={**choice, 'principal': {**choice['principal'], 'subject_id': 'u2'}}))
            assert (await read())['state'] == 'drafted', 'private selection owner must agree with canonical run'
            # A newest ingest that failed or could not be resolved needs the person; a running one is only drafted.
            for step, (state, expected) in enumerate((('failed', 'needs_you'), ('unresolved', 'needs_you'), ('running', 'drafted'))):
                await seed('state-' + state, rid, state, when + timedelta(seconds=10 + step))
                tile = await read()
                assert tile['state'] == expected, state
                if expected == 'needs_you':
                    assert tile['summary'] == 'Reading manuals did not finish. Try it again.'
    run_async(scenario())
