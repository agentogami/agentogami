"""04.86/D153: MySQL uses the existing sealed credential/authority port."""
import asyncio
import json
from pathlib import Path
import sys
import socket
import threading

import pytest
from sqlalchemy import text
from test_api import ALICE, api_db, on_the_host
from test_sealed_credentials import credential_api, credential_root
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'adapters'))
from test_mysql_driver import helper, mysql_ca, transport
from test_credential_probe_races import revoke

from agentogami.adapters.sql import SqlBinding, SqlDestination, SqlHelper
from agentogami.contracts import SecretRef

pytestmark = pytest.mark.postgres


def test_mysql_probe_routes_native_driver_and_keeps_current_credential_custody(api_db, tmp_path, monkeypatch, mysql_ca):
    root = credential_root(tmp_path)
    destination = {'host': 'db.example.com', 'port': 3306, 'database': 'customer', 'schema': 'customer', 'driver': 'mysql'}
    value = json.dumps({'user': 'reader', 'password': 'synthetic-mysql-password'})
    with transport(monkeypatch, mysql_ca) as state:
        async def scenario():
            async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
                service = app.state.credentials
                service._probe_driver = helper(mysql_ca).driver
                assert (await client.put('/api/credentials/mysql', headers=ALICE, json={
                    'value': value, 'kind': 'mysql', 'expected_revision': None, 'destination': destination})).status_code == 204
                response = await client.post('/api/credentials/mysql/test', headers=ALICE)
                assert response.json() == {'ok': True, 'error': None, 'tables': 1}
                listing = (await client.get('/api/credentials', headers=ALICE)).json()['credentials'][0]
                assert listing['verified_read_only_at'] and listing['last_test'] == 'ok'
                assert value not in response.text and value not in json.dumps(listing)
                assert model.requests == [] and state['auth'] == 1
        on_the_host(root, scenario())


@pytest.mark.parametrize('stop', ['deadline', 'cancel'])
@pytest.mark.parametrize('change', ['rotation', 'policy'])
def test_mysql_native_cleanup_drains_before_sealed_rotation_or_policy_commit(api_db, tmp_path, monkeypatch, mysql_ca, stop, change):
    import pymysql
    from agentogami.adapters.sql import mysql as driver_module
    from agentogami.kernel.policy.revisions import lock_name
    from agentogami.kernel.state.advisory import advisory_key
    root = credential_root(tmp_path)
    value = json.dumps({'user': 'reader', 'password': 'synthetic-mysql-password'})
    destination = {'host': 'db.example.com', 'port': 3306, 'database': 'customer', 'schema': 'customer', 'driver': 'mysql'}
    entered, release, native_wait = threading.Event(), threading.Event(), threading.Event()
    force_close = pymysql.connections.Connection._force_close
    read_bytes = pymysql.connections.Connection._read_bytes
    closed_before_drain = []
    def slow_drain(conn):
        was_open = conn._sock is not None
        force_close(conn)
        if was_open and not entered.is_set():
            closed_before_drain.append(conn._sock is None)
            entered.set()
            assert release.wait(4), 'test cleanup did not release the native worker'
    monkeypatch.setattr(pymysql.connections.Connection, '_force_close', slow_drain)
    def observed_read(conn, size):
        native_wait.set()
        return read_bytes(conn, size)
    monkeypatch.setattr(pymysql.connections.Connection, '_read_bytes', observed_read)
    monkeypatch.setattr(driver_module, '_PROBE_TIMEOUT_MS', 250)
    with transport(monkeypatch, mysql_ca, stall='handshake') as state:
        async def scenario():
            async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
                service = app.state.credentials
                body = {'value': value, 'kind': 'mysql', 'expected_revision': None, 'destination': destination}
                assert (await client.put('/api/credentials/mysql-drain', headers=ALICE, json=body)).status_code == 204
                actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
                binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id,
                    SecretRef(secret='mysql-drain'), '0', SqlDestination(**destination))
                driver = helper(mysql_ca).driver
                tool = SqlHelper(binding=binding, secrets=service._resolver(actor, 'mysql-drain', revision=0),
                    driver=driver, authorize_metadata=allowed_probe, authorize_rows=allowed_probe)
                pending = asyncio.create_task(tool.probe(actor))
                mutation = None
                commits = []
                try:
                    assert await asyncio.wait_for(asyncio.to_thread(state['stalled'].wait, 1), 2)
                    assert await asyncio.wait_for(asyncio.to_thread(native_wait.wait, 1), 2)
                    async def mutate():
                        result = await (revoke(service, host, actor) if change == 'policy' else
                            client.put('/api/credentials/mysql-drain', headers=ALICE,
                                json={**body, 'expected_revision': 0}))
                        commits.append(release.is_set())
                        return result
                    mutation = asyncio.create_task(mutate())
                    async with host.engine.connect() as connection:
                        blocked = False
                        for _ in range(100):
                            if change == 'policy':
                                key = advisory_key(lock_name(actor.client_id))
                                blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted AND classid::bigint=:high AND objid::bigint=:low)"),
                                    {'high': (key >> 32) & 0xffffffff, 'low': key & 0xffffffff})).scalar_one()
                            else:
                                schema = host.engine.get_execution_options()['schema_translate_map']['cap_credentials']
                                blocked = (await connection.execute(text('SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation=to_regclass(:table) AND cardinality(pg_blocking_pids(pid)) > 0)'),
                                    {'table': schema + '.sealed'})).scalar_one()
                            if blocked:
                                break
                            await asyncio.sleep(0)
                        assert blocked and not mutation.done(), 'credential/policy mutation did not wait on custody'
                    if stop == 'cancel':
                        pending.cancel()
                    assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), 2)
                    await asyncio.wait({pending, mutation}, timeout=.2)
                    assert not mutation.done() and not pending.done(), 'custody ended while the native worker still held plaintext'
                    with socket.socket() as unrelated:
                        unrelated.bind(('127.0.0.1', 0))
                        pending.cancel()
                        await asyncio.wait({pending, mutation}, timeout=.2)
                        assert not mutation.done() and not pending.done()
                        assert unrelated.getsockname()[1] != 0
                finally:
                    release.set()
                    if not entered.is_set():
                        pending.cancel()
                    try:
                        await asyncio.wait_for(pending, 2)
                    except asyncio.CancelledError:
                        pass
                    if mutation is not None:
                        outcome = await asyncio.wait_for(mutation, 2)
                        if change == 'rotation':
                            assert outcome.status_code == 204
                assert closed_before_drain == [True] and commits == [True]
                assert model.requests == []
        on_the_host(root, scenario())


async def allowed_probe(*args):
    return True
