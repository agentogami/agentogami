"""05.26: current credential success includes the tested dependency group."""
from dataclasses import asdict, replace
import json
from types import MappingProxyType

import pytest
import httpx
from sqlalchemy import select, update

from test_blueprint_records import (blueprint_client, blueprint_host, brain_api_db,
    design_turn, _headers, no_network, NEED, VALUE, KEY)
from test_sql_ssh_custody import host_key
from test_http_credential_probe import declaration
from wiring_harness import edit_yaml
from agentogami.adapters import sql
from agentogami.adapters.http.connector import KeyPairAuth, HeaderAuth
from agentogami.contracts import SecretRef
from agentogami.hosts.credential_schema import sealed
from agentogami.hosts.credentials import CredentialService
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres


def test_t0526_ssh_rotation_invalidates_current_success_without_reprobe(blueprint_client, brain_api_db, tmp_path):
    # an SSH host asks for the right to change things too, as the shipped staff hold it (hosts/credentials.py `check_kind`)
    edit_yaml(blueprint_client / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'][0]['scopes'].append('connectors.write'))
    tunnel = sql.SqlSshRoute(SecretRef(secret='ssh-proof'), '0',
        'bastion.example.com', 22, host_key(), '10.1.2.3')
    destination = asdict(sql.SqlDestination('db.internal', 5432, 'orders', 'public'))
    destination['ssh'] = {**asdict(tunnel), 'credential': tunnel.credential.secret}
    need = {**NEED, 'ref': 'orders-proof', 'kind': 'postgresql', 'destination': destination}
    model = CensusTransport('anthropic', [ToolCall('record_connection_need', need), Text('Requested.')])
    async def scenario():
        async with blueprint_host(brain_api_db, tmp_path, blueprint_client, model) as (api, app, kernel, products):
            calls = []
            class Driver:
                async def probe(self, target, credential, *, _ssh=None):
                    assert _ssh is not None
                    calls.append(True)
            app.state.credentials._probe_driver = Driver()
            wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            await design_turn(api, kernel, wid, 'ssh-proof')
            async def save(ref, kind, revision=None, target=None):
                response = await api.put('/api/credentials/' + ref, headers=_headers(), json={
                    'kind': kind, 'value': VALUE, 'expected_revision': revision, 'destination': target})
                assert response.status_code == 204, response.text
            async def state():
                response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                assert response.status_code == 200, response.text
                assert VALUE not in response.text and KEY not in response.text and 'success_proof' not in response.text
                return next(tile['state'] for tile in response.json()['tiles'] if tile['key'] == 'connections')
            await save('ssh-proof', 'ssh')
            await save('orders-proof', 'postgresql', target=destination)
            assert (await api.post('/api/credentials/orders-proof/test', headers=_headers())).json()['ok']
            assert await state() == 'verified'
            # Reconstruct the custodian: proof must live in Postgres, not a process cache.
            service = app.state.credentials
            app.state.credentials = type(service)(kernel, service._authority, _probe_driver=Driver())
            assert await state() == 'verified'
            await save('ssh-proof', 'ssh', 0)
            assert await state() == 'needs_you', 'root success cannot survive companion-only rotation'
            assert calls == [True], 'blueprint GET must never probe'
    run_async(scenario())


def test_t0526_http_current_receipt_binds_companions_and_exact_probe_after_restart(blueprint_client, brain_api_db, tmp_path):
    model = CensusTransport('anthropic', [ToolCall('record_connection_need', NEED), Text('Requested.')])
    async def scenario():
        async with blueprint_host(brain_api_db, tmp_path, blueprint_client, model) as (api, app, kernel, products):
            service = app.state.credentials
            frozen_settings = kernel.host.settings
            first, second = SecretRef(secret='http-key'), SecretRef(secret='http-companion-proof')
            probe = declaration(kernel.host.settings.client_id, auth=KeyPairAuth(key=first, secret=second),
                versions=((first, 0), (second, 0)))
            sent = []
            status = [200]
            def factory(**kwargs):
                def wire(request):
                    sent.append((request.url.host, request.url.path))
                    return httpx.Response(status[0], json={'account_id': 'configured-account'})
                return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)
            def restart(declaration):
                # Credential routes capture their custodian at app creation;
                # configure that trusted test producer identically to the fresh reader.
                service._http_probes = MappingProxyType({declaration.key: declaration})
                service._http_client_factory = factory
                app.state.credentials = CredentialService(kernel, service._authority, _http_probes=(declaration,),
                    _http_client_factory=factory)
            restart(probe)
            wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            await design_turn(api, kernel, wid, 'http-proof')
            async def save(ref, revision=None):
                response = await api.put('/api/credentials/' + ref, headers=_headers(),
                    json={'kind': 'http', 'value': VALUE, 'expected_revision': revision})
                assert response.status_code == 204, response.text
            summaries, actions = [], []
            async def state():
                count = len(sent)
                response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                assert response.status_code == 200, response.text
                assert len(sent) == count, 'projection must never perform HTTP I/O'
                assert all(value not in response.text for value in (VALUE, KEY, 'success_proof', 'ciphertext', 'nonce'))
                tile = next(tile for tile in response.json()['tiles'] if tile['key'] == 'connections')
                summaries.append(tile['summary']); actions.append(tile['action'])
                return tile['state']
            async def genuine_test():
                response = await api.post('/api/credentials/http-key/test', headers=_headers())
                assert response.json() == {'ok': True, 'error': None}, response.text
                assert await state() == 'verified'
            assert await state() == 'needs_you' and summaries[-1] == 'Orders API · needs a key' and actions[-1] == 'add_key', 'nothing stored yet'
            await save(first.secret)
            await save(second.secret)
            assert await state() == 'needs_you' and summaries[-1] == 'Orders API · needs a test' and actions[-1] == 'test_connection', 'stored but never tested'
            await genuine_test()
            assert summaries[-1] == 'Orders API · connected' and actions[-1] is None
            restart(probe)
            assert await state() == 'verified', 'success proof must survive a fresh custodian'
            await save(second.secret, 0)
            assert await state() == 'needs_you', 'HTTP companion-only rotation invalidates root success'
            probe = replace(probe, credential_versions=((first, 0), (second, 1)))
            restart(probe)
            assert await state() == 'needs_you', 'current versions alone cannot certify an untested declaration'
            await genuine_test()
            # Every changed fixed contract must earn its own successful test.
            for changed in (
                replace(probe, path='/v2/account'),
                replace(probe, destination=replace(probe.destination, host='changed.example.com')),
                replace(probe, timeout_s=1, max_response_bytes=2048),
                replace(probe, success_json=(('account_id', 'different-account'),)),
                declaration(kernel.host.settings.client_id, auth=HeaderAuth(ref=first)),
            ):
                restart(changed)
                assert await state() == 'needs_you', 'a changed fixed probe cannot inherit old success'
            restart(probe)
            assert await state() == 'verified'
            # A legacy row can have green strings/timestamps but no actual identity receipt.
            async with kernel.host.engine.begin() as connection:
                await connection.execute(update(sealed).where(sealed.c.client_id == kernel.host.settings.client_id,
                    sealed.c.tenant_id == 't1', sealed.c.ref == first.secret).values(success_proof=None))
            restart(probe)
            assert await state() == 'needs_you', 'legacy null receipt is never grandfathered'
            await genuine_test()
            status[0] = 403
            assert (await api.post('/api/credentials/http-key/test', headers=_headers())).json()['ok'] is False
            assert await state() == 'needs_you'
            async with kernel.host.engine.connect() as connection:
                proof = (await connection.execute(select(sealed.c.success_proof).where(
                    sealed.c.client_id == kernel.host.settings.client_id, sealed.c.tenant_id == 't1',
                    sealed.c.ref == first.secret))).scalar_one()
            assert proof is None, 'failure clears the durable receipt'
            assert (await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers('bob'))).status_code == 404
            status[0] = 200
            await genuine_test()
            # Actual kernel/host reopen keeps current proof and workspace attribution.
        async with blueprint_host(brain_api_db, tmp_path, blueprint_client, CensusTransport('anthropic', []),
                settings=frozen_settings) as (api, app, kernel, products):
            app.state.credentials = CredentialService(kernel, app.state.credentials._authority,
                _http_probes=(probe,), _http_client_factory=factory)
            response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
            assert response.status_code == 200, response.text
            assert next(tile['state'] for tile in response.json()['tiles'] if tile['key'] == 'connections') == 'verified'
            assert (await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers('carol'))).status_code == 404
    run_async(scenario())
