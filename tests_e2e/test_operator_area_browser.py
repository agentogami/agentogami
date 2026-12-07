"""05.29: native operator routes using the established offline host harness.

Only unrelated legacy read chrome is stubbed. Identity, admin projections,
agent names and tenant boundaries go through create_app and real Postgres.
"""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import httpx
import pytest
import uvicorn
from sqlalchemy import func, select
from test_api import (ALICE_TOKEN, CAROL_TOKEN, OPS_TOKEN, api_client, api_db,
                      no_network, on_the_host, serving)
from wiring_harness import settings_for

from agentogami.contracts import Principal
from brain.ext import connections
from brain.ext.vault import DevSealer, Vault
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices, principal_binding
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE
from agentogami.kernel.state import tables

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0529_native_browser_operator_addresses_scope_links_and_auth_disposal(api_db, tmp_path, monkeypatch):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    vault = Vault(tmp_path / 'platform' / 'native-vault.sqlite', DevSealer('native-vault-test-key'))
    products = ProductServices(tmp_path / 'operator-workspaces', vault=vault)
    # Inject only the connector transport: real vault resolution, readonly probe,
    # test recording and metadata-only introspection still execute through the host.
    source = tmp_path / 'connector-fixture.sqlite'
    with sqlite3.connect(source) as connection:
        connection.execute('CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT)')
        connection.execute("INSERT INTO orders VALUES (1, 'native-private-row-canary')")
    connector_inputs = []

    def connect_fixture(dsn):
        connector_inputs.append(dsn)
        return sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, isolation_level=None)

    monkeypatch.setattr(connections, '_sqlite_connect', connect_fixture)
    owner = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u9',
                      kind='user', scopes=('text.read', OPERATOR_SCOPE))
    foreign = owner.model_copy(update={'tenant_id': 't2', 'subject_id': 'u1'})
    for principal, name in ((owner, 'Operator helper'), (foreign, 'Foreign operator private agent')):
        workspace = products.create(principal)
        products.store().set_agent_name(workspace, name=name, principal=principal_binding(principal))
        if principal == owner:
            versions_workspace = workspace
            store = products.store()
            store.write_spec_version(workspace, {'v': 1, 'enabled_cards': ['memory', 'web_search'], 'auto_enabled': []})
            store.write_spec_version(workspace, {'v': 1, 'enabled_cards': ['memory', 'knowledge'], 'auto_enabled': []})
            store.set_current(workspace, 2, reason='build')
            store.write_spec_diff(workspace, 1, 2, {
                'schema': 1, 'cards': {'added': ['knowledge'], 'removed': ['web_search']},
                'dials': {'changed': [{'key': 'temperature', 'from': 0.2, 'to': 0.4}]},
                'system_prompt_changed': True, 'evidence': {'driven_by': 'saved-confirmation'},
            })

    async def scenario():
        async with serving(settings, root) as api:
            app = create_app(api.kernel, await authenticator_for(api.kernel), products=products)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communicate_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started, 'native operator API did not start'
                    env = {**os.environ, 'OPERATOR_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                           'OPERATOR_NATIVE_TOKEN': OPS_TOKEN, 'OPERATOR_NATIVE_READER': ALICE_TOKEN,
                           'OPERATOR_NATIVE_FOREIGN': CAROL_TOKEN,
                           'OPERATOR_NATIVE_WORKSPACE': versions_workspace}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                        'test', '--config', 'operator-area-native.playwright.config.ts',
                        '--grep-invert', 'T05.10 native restore'], cwd=LANE / 'ui',
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    async with api.host.engine.connect() as connection:
                        assert await connection.scalar(select(func.count()).select_from(tables.runs)) == 0
                    assert len(products.list(owner)) == len(products.list(foreign)) == 1
                    assert len(connector_inputs) == 2
                    assert all(value == 'sqlite:///native-vault-rotated-canary?mode=ro'
                               for value in connector_inputs), 'connector must resolve the rotated value'
                    metadata = vault.list_secrets(versions_workspace)
                    assert len(metadata) == 1 and metadata[0]['revoked'] is True
                    surfaces = json.dumps([metadata, vault.audit_log()])
                    assert not any(value in surfaces for value in (
                        'sqlite:///native-vault-original-canary?mode=ro',
                        'sqlite:///native-vault-rotated-canary?mode=ro',
                    )), 'vault metadata and audit must omit values'
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    server.should_exit = True
                    await server_task
    on_the_host(root, scenario())


@pytest.fixture
def restore_browser_db(pg_schema):
    # The existing read-only operator journey asserts no runs in its schema.
    # Give this write journey its own database regardless of collection order.
    from agentogami.testing.db import isolated_schema, run_async
    from agentogami.kernel.state.migrate import upgrade
    with isolated_schema(pg_schema.url) as schema:
        async def migrate():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(migrate())
        yield schema


def test_t0510_native_browser_restore_uses_committed_assist_binding(restore_browser_db, tmp_path_factory):
    from test_api import ALICE
    from test_product_rollback import restore_client, versions
    from agentogami.contracts import Scope, SpecRef
    root = restore_client(tmp_path_factory.mktemp('r'), act=True)
    settings = settings_for(restore_browser_db, root.parent, root)

    async def scenario():
        async with serving(settings, root) as api:
            products, store, wid, actor, first, second, _ = await versions(api, root, act=True)
            # Existing Versions discovers historical targets through stored diffs.
            store.write_spec_diff(wid, 1, 2, {'schema': 1, 'cards': {'added': [], 'removed': []},
                'dials': {'changed': []}, 'system_prompt_changed': True, 'evidence': {}})
            proposal = store.read_file(wid, 'design/proposed-spec.json')
            confirmation = store.confirmed_ref(wid, 'spec')
            app = create_app(api.kernel, await authenticator_for(api.kernel), products=products)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communicate_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started, 'native restore API did not start'
                    env = {**os.environ, 'OPERATOR_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                           'RESTORE_NATIVE_TOKEN': ALICE_TOKEN, 'RESTORE_NATIVE_WORKSPACE': wid}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                        'test', '--config', 'product-restore-native.playwright.config.ts'], cwd=LANE / 'ui',
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    status = store.status(wid)
                    assert status['spec_current'] == 1
                    assert status['client_agent_id'] not in {first['agent_id'], second['agent_id']}
                    spec = await api.kernel.composer._snapshot(SpecRef.model_validate(status['spec_ref']))
                    assert spec.profile.value == 'assist'
                    assert store.read_file(wid, 'design/proposed-spec.json') == proposal
                    assert store.confirmed_ref(wid, 'spec') == confirmation
                    # The workspace routes belong to the product layer, which this test's `app` carries (the in-process `api.client`'s
                    # app is the bare kernel's, since 889a968c): ask `app` in process (the network guard refuses a socket).
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://agentogami.test') as served:
                        replay = await served.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                            json={'input': 'Run the restored design', 'request_key': 'native-restored-run'})
                    assert replay.status_code == 202, replay.text
                    async with api.host.units(Scope.system(actor.client_id)) as uow:
                        run = await uow.runs.get(replay.json()['run_id'])
                    assert run.spec_hash == status['spec_ref']['spec_hash']
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    server.should_exit = True
                    await server_task
    on_the_host(root, scenario())
