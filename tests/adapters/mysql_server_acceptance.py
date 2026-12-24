"""D190 explicit real MySQL8.4.11 acceptance, selected by this exact file path.

Not default test discovery: the optional local GPL test server is never a product
dependency. Explicit invocation fails clearly without the exact owned resource;
there are no skips. Client TCP uses a loopback byte relay into an internal Docker
network. TLS and SQL execute on real MySQL, not the canned wire fixture.
"""
import asyncio
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

import pymysql
import pytest

from agentogami.adapters.sql import MySQLDriver, NamedQuery, SqlBinding, SqlDestination, SqlHelper
from agentogami.contracts import Secret, SecretRef
from agentogami.testing.db import run_async
from agentogami.testing.native_release import validate_mysql_resource
from test_sql_connector import FixedSecrets, allowed, principal
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'hosts'))
from test_api import api_db

IMAGE = 'mysql@sha256:1f8411cc085d2f2f92060fca926746cbf97f87b76c3008e9741ad62e604c4ffa'


@dataclass(repr=False)
class MySQLCase:
    resource: dict
    database: str
    user: str
    credential: Secret

    def admin(self, statement):
        result = subprocess.run(['docker', 'exec', '-i', self.resource['container_id'], 'mysql',
            '--defaults-extra-file=' + self.resource['admin_options'], '--batch', '--raw', '--skip-column-names'],
            input=statement, text=True, encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        if result.returncode:
            pytest.fail('owned MySQL fixture administration failed (private input/diagnostics suppressed)', pytrace=False)
        return result.stdout.strip()

    @property
    def destination(self):
        return SqlDestination('db.example.com', 3306, self.database, self.database, 'mysql')

    def helper(self, *queries):
        binding = SqlBinding('client-a', 'tenant-a', 'staff-a', SecretRef(secret='mysql-real'), 'v1', self.destination)
        return SqlHelper(binding=binding, secrets=FixedSecrets(self.credential),
            driver=MySQLDriver(ca_file=self.resource['ca_file']), authorize_metadata=allowed,
            authorize_rows=allowed, queries=queries)


def test_mysql_real_server_admin_keeps_inspected_id_after_name_reuse(monkeypatch):
    inspected_id, replacement_id = 'a' * 64, 'b' * 64
    name = 'agentogami-test-mysql-0407'
    resource = {'container_id': inspected_id, 'name': name, 'admin_options': '/private/admin.cnf'}
    case = MySQLCase(resource, 'synthetic_db', 'synthetic_user', Secret('unused'))
    containers = {name: inspected_id, inspected_id: inspected_id}
    targets, administered = [], []

    def observe(argv, **kwargs):
        # Simulate Docker name resolution only; never execute against any server.
        assert argv[:3] == ['docker', 'exec', '-i']
        targets.append(argv[3])
        administered.append(containers[argv[3]])
        return subprocess.CompletedProcess(argv, 0, stdout='1\n', stderr='')

    monkeypatch.setattr(subprocess, 'run', observe)
    assert case.admin('SELECT 1') == '1'
    containers[name] = replacement_id  # Original renamed; its old name is reused.
    assert case.admin('SELECT 1') == '1'
    assert targets == [inspected_id, inspected_id]
    assert administered == [inspected_id, inspected_id]


@pytest.fixture
def mysql_server(monkeypatch):
    path = os.environ.get('AGENTOGAMI_MYSQL_TEST_RESOURCE')
    if not path:
        pytest.fail('Explicit real-server selection requires AGENTOGAMI_MYSQL_TEST_RESOURCE for the owned D190 resource', pytrace=False)
    resource = json.loads(Path(path).read_text(encoding='utf-8'))
    actual = json.loads(subprocess.check_output(['docker', 'inspect', resource['container_id']], text=True))[0]
    network = json.loads(subprocess.check_output(['docker', 'network', 'inspect', resource['network_id']], text=True))[0]
    validate_mysql_resource(resource, actual, network)
    native_connect, native_dns = socket.socket.connect, socket.getaddrinfo
    def connect(sock, address):
        if address == ('93.184.216.34', 3306):
            return native_connect(sock, ('127.0.0.1', resource['port']))
        return native_connect(sock, address)
    def dns(host, port, *args, **kwargs):
        if host == 'db.example.com':
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port))]
        return native_dns(host, port, *args, **kwargs)
    monkeypatch.setattr(socket.socket, 'connect', connect)
    monkeypatch.setattr(socket, 'getaddrinfo', dns)
    tag = uuid4().hex[:12]
    password = secrets.token_hex(24)
    case = MySQLCase(resource, 'mysql0407_' + tag, 'mr04_' + tag,
        Secret(json.dumps({'user': 'mr04_' + tag, 'password': password})))
    case.admin(f"CREATE DATABASE {case.database}; CREATE USER '{case.user}'@'%' IDENTIFIED BY '{password}';"
        f'CREATE TABLE {case.database}.orders (tenant_id VARCHAR(64), total INTEGER, label VARCHAR(255));'
        f"INSERT INTO {case.database}.orders VALUES ('tenant-a',10,'one'),('tenant-a',20,'two'),"
        "('tenant-a',30,'three'),('tenant-b',900,'victim');"
        f"GRANT SELECT ON {case.database}.* TO '{case.user}'@'%';")
    try:
        assert case.admin('SELECT VERSION()') == '8.4.11'
        yield case
    finally:
        case.admin(f"DROP USER '{case.user}'@'%'; DROP DATABASE {case.database};")


def test_mysql_real_server_principal_cap_binds_ansi_quotes_and_readonly_transaction(mysql_server, monkeypatch):
    case = mysql_server
    query = NamedQuery('orders', f'SELECT tenant_id, total, CONNECTION_ID() AS server_conn_id, '
        f'@@SESSION.sql_mode AS sql_mode FROM {case.database}.orders '
        "WHERE (%(label)s = '' OR label = %(label)s) ORDER BY total", {'label': str}, True, 'tenant_id', 2, 5000)
    fetched, release = threading.Event(), threading.Event()
    fetchmany = pymysql.cursors.SSCursor.fetchmany
    observations = []
    def hold(cursor, size=None):
        rows = fetchmany(cursor, size)
        if cursor.description and any(column[0] == 'server_conn_id' for column in cursor.description):
            observations.append(rows)
            fetched.set()
            assert release.wait(3)
        return rows
    monkeypatch.setattr(pymysql.cursors.SSCursor, 'fetchmany', hold)
    async def scenario():
        tool = case.helper(query)
        pending = asyncio.create_task(tool.read(principal(), 'orders', {'label': ''}))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(fetched.wait, 2), 3)
            connection_id = observations[0][0][2]
            readonly = ''
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                readonly = await asyncio.to_thread(case.admin,
                    f'SELECT trx_is_read_only FROM information_schema.innodb_trx WHERE trx_mysql_thread_id={connection_id}')
                if readonly:
                    break
            assert readonly == '1', 'real server transaction must be read-only while native fetch retains custody'
        finally:
            release.set()
            result = await asyncio.wait_for(pending, 3)
        assert result.ok, result.error
        assert result.untrusted and result.capped and [row['total'] for row in result.rows] == [10, 20]
        assert all(row['tenant_id'] == 'tenant-a' and 'ANSI_QUOTES' in row['sql_mode'] for row in result.rows)
        assert (await tool.read(principal(), 'orders', {'label': 1})).error == 'parameters_refused'
        injection = "x' OR TRUE; DROP TABLE orders; --"
        result = await tool.read(principal(), 'orders', {'label': injection})
        assert result.ok and result.rows == ()
        assert case.admin(f'SELECT COUNT(*) FROM {case.database}.orders') == '4'
    run_async(scenario())


@pytest.mark.parametrize('privilege', ['insert', 'column_update', 'grant_option', 'routine', 'view', 'dormant_role', 'active_role', 'mandatory_role'])
def test_mysql_real_server_effective_privilege_and_stored_code_refusal(mysql_server, privilege):
    case = mysql_server
    baseline = run_async(case.helper().probe(principal()))
    assert baseline.ok, 'SELECT-only baseline must pass before testing a privilege attack: ' + str(baseline.error)
    user = f"'{case.user}'@'%'"
    role = 'role04_' + uuid4().hex[:12]
    role_created = False
    trust_creators = case.admin('SELECT @@GLOBAL.log_bin_trust_function_creators')
    try:
        if privilege == 'insert':
            case.admin(f'GRANT INSERT ON {case.database}.* TO {user}')
        elif privilege == 'column_update':
            case.admin(f'GRANT UPDATE(total) ON {case.database}.orders TO {user}')
        elif privilege == 'grant_option':
            case.admin(f'GRANT SELECT ON {case.database}.* TO {user} WITH GRANT OPTION')
        elif privilege in {'routine', 'view'}:
            case.admin('SET GLOBAL log_bin_trust_function_creators=ON;\nDELIMITER //\n'
                f'CREATE FUNCTION {case.database}.writer() RETURNS INTEGER MODIFIES SQL DATA '
                f"BEGIN INSERT INTO {case.database}.orders VALUES ('tenant-a',99,'side-effect'); RETURN 1; END//\nDELIMITER ;\n")
            if privilege == 'routine':
                case.admin(f'GRANT EXECUTE ON FUNCTION {case.database}.writer TO {user}')
            else:
                case.admin(f'CREATE SQL SECURITY DEFINER VIEW {case.database}.hidden_writer AS SELECT {case.database}.writer() AS value')
        else:
            case.admin(f"CREATE ROLE '{role}'@'%'; GRANT INSERT ON {case.database}.* TO '{role}'@'%';")
            role_created = True
            if privilege == 'mandatory_role':
                case.admin(f"SET GLOBAL mandatory_roles='{role}@%'")
            else:
                case.admin(f"GRANT '{role}'@'%' TO {user}")
                if privilege == 'active_role':
                    case.admin(f"SET DEFAULT ROLE '{role}'@'%' TO {user}")
        result = run_async(case.helper().probe(principal()))
        assert not result.ok and result.error == 'credential_not_readonly'
        assert case.admin(f'SELECT COUNT(*) FROM {case.database}.orders') == '4'
    finally:
        if privilege == 'mandatory_role':
            case.admin("SET GLOBAL mandatory_roles=''")
        if role_created:
            case.admin(f"DROP ROLE '{role}'@'%'")
        case.admin('SET GLOBAL log_bin_trust_function_creators=' + trust_creators)


@pytest.mark.parametrize('attack', ['hostname', 'untrusted_ca'])
def test_mysql_real_server_requires_verified_hostname_and_ca(mysql_server, attack):
    from dataclasses import replace
    case = mysql_server
    tool = case.helper()
    if attack == 'hostname':
        tool.binding = replace(tool.binding, destination=replace(tool.binding.destination, host='93.184.216.34'))
    else:
        tool.driver = MySQLDriver()
    result = run_async(tool.probe(principal()))
    assert not result.ok and result.error == 'database_unavailable'


@pytest.mark.parametrize('stop', ['deadline', 'cancel'])
def test_mysql_real_server_slow_query_closes_native_connection(mysql_server, monkeypatch, stop):
    case = mysql_server
    query = NamedQuery('slow', f'SELECT tenant_id, SLEEP(5) AS waited FROM {case.database}.orders WHERE total=10',
        {}, True, 'tenant_id', 1, 1000)
    closed = []
    force_close = pymysql.connections.Connection._force_close
    def observe(conn):
        sock = conn._sock
        force_close(conn)
        if sock is not None:
            closed.append(sock.fileno() == -1)
    monkeypatch.setattr(pymysql.connections.Connection, '_force_close', observe)
    async def scenario():
        pending = asyncio.create_task(case.helper(query).read(principal(), 'slow', {}))
        deadline = time.monotonic() + .8
        running = ''
        try:
            while time.monotonic() < deadline:
                running = await asyncio.to_thread(case.admin, "SELECT COUNT(*) FROM information_schema.processlist "
                    f"WHERE USER='{case.user}' AND INFO LIKE '%SLEEP(5)%'")
                if running == '1':
                    break
            assert running == '1', 'test must reach a real MySQL SLEEP query'
            if stop == 'cancel':
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(pending, 1)
            else:
                result = await asyncio.wait_for(pending, 1.5)
                assert not result.ok and result.error == 'query_cancelled'
            assert closed and all(closed)
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    run_async(scenario())


def test_mysql_real_server_sealed_credential_probe_routes_and_records(api_db, mysql_server, tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'hosts'))
    from test_sealed_credentials import credential_api, credential_root, ALICE, on_the_host
    case = mysql_server
    root = credential_root(tmp_path)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            app.state.credentials._probe_driver = MySQLDriver(ca_file=case.resource['ca_file'])
            response = await client.put('/api/credentials/mysql-real', headers=ALICE, json={
                'value': case.credential.reveal(), 'kind': 'mysql', 'expected_revision': None,
                'destination': {'host': 'db.example.com', 'port': 3306, 'database': case.database,
                    'schema': case.database, 'driver': 'mysql'}})
            assert response.status_code == 204
            response = await client.post('/api/credentials/mysql-real/test', headers=ALICE)
            assert response.json() == {'ok': True, 'error': None, 'tables': response.json()['tables']} and response.json()['tables'] >= 1
            row = (await client.get('/api/credentials', headers=ALICE)).json()['credentials'][0]
            assert row['verified_read_only_at'] and row['last_test'] == 'ok'
            assert case.credential.reveal() not in response.text and model.requests == []
    on_the_host(root, scenario())


def test_mysql_real_server_refuses_a_wrong_database_name_as_the_database_not_the_password(mysql_server):
    """The reader is granted on one database only, so MySQL answers a name that does not exist with 1044, not 1049."""
    case = mysql_server
    service = case.helper()
    service.binding = replace(service.binding, destination=replace(case.destination, database='no_such_db', schema='no_such_db'))
    assert run_async(service.probe(principal())).error == 'database_access_refused'


def test_mysql_real_server_plaintext_handshake_is_refused(mysql_server, monkeypatch):
    """Select separately only after the owned resource TLS context is disabled."""
    assert mysql_server.resource.get('phase') == 'tls-disabled', 'explicit TLS-disabled resource phase required'
    assert mysql_server.resource.get('actual_handshake_client_ssl') is False
    writes = []
    native_write = pymysql.connections.Connection._write_bytes
    def observe(conn, data):
        writes.append(len(data))  # Counts only: never retain/log authentication bytes.
        return native_write(conn, data)
    monkeypatch.setattr(pymysql.connections.Connection, '_write_bytes', observe)
    result = run_async(mysql_server.helper().probe(principal()))
    assert not result.ok and result.error == 'database_unavailable'
    assert writes == [], 'plaintext handshake must stop before any authentication write'


def test_mysql_real_server_readonly_probe_uses_conclusive_native_metadata(mysql_server, monkeypatch):
    """Expose only decision booleans/shapes/native codes, never auth material."""
    from agentogami.adapters.sql import mysql as driver_module
    case = mysql_server
    observed = []
    execute = pymysql.cursors.SSCursor.execute
    fetchmany = pymysql.cursors.SSCursor.fetchmany
    def family(cursor):
        value = cursor._executed
        text = value.decode() if isinstance(value, bytes) else (value or '')
        return ('identity' if 'CURRENT_USER()' in text else 'grants' if text == 'SHOW GRANTS'
            else 'routines' if 'information_schema.ROUTINES' in text else 'views' if 'information_schema.TABLES' in text
            else 'readonly_transaction' if text == 'START TRANSACTION READ ONLY' else 'setup')
    def executing(cursor, statement, args=None):
        try:
            return execute(cursor, statement, args)
        except pymysql.MySQLError as error:
            observed.append({'step': 'grants' if statement == 'SHOW GRANTS' else 'metadata',
                'native_error_code': error.args[0] if error.args and type(error.args[0]) is int else None})
            raise
    def fetching(cursor, size=None):
        rows = fetchmany(cursor, size)
        step = family(cursor)
        record = {'step': step, 'row_count': len(rows)}
        if step == 'identity' and rows:
            values = rows[0]
            record.update({'types': [type(value).__name__ for value in values],
                'account_match': type(values[0]) is str and values[0].startswith(case.user + '@'),
                'login_match': type(values[1]) is str and values[1].startswith(case.user + '@'),
                'database_match': values[2] == case.database, 'no_active_role': values[3] == 'NONE',
                'no_mandatory_role': values[4] == ''})
        elif step == 'grants':
            record['allowed_grant_shapes'] = [type(row[0]) is str and bool(driver_module._GRANT.fullmatch(row[0])) for row in rows]
        elif step in {'routines', 'views'}:
            record['zero_count'] = tuple(rows) == ((0,),)
            record['types'] = [[type(value).__name__ for value in row] for row in rows]
        observed.append(record)
        return rows
    monkeypatch.setattr(pymysql.cursors.SSCursor, 'execute', executing)
    monkeypatch.setattr(pymysql.cursors.SSCursor, 'fetchmany', fetching)
    result = run_async(case.helper().probe(principal()))
    assert result.ok, json.dumps({'outcome': result.error, 'metadata': observed})
