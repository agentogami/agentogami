"""04.07/D153: native PyMySQL over an offline, scripted TLS transport.

This is recorded protocol evidence, not a MySQL server/privilege implementation.
Server semantics still require the separately approved real-server resource.
"""
import asyncio
import builtins
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
import json
import socket
import ssl
import struct
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pymysql.constants import CLIENT, FIELD_TYPE

from agentogami.adapters import sql
from agentogami.contracts import Secret, SecretRef
from agentogami.testing.db import run_async
from test_sql_connector import FixedSecrets, allowed, principal


def _packet(payload, sequence):
    return struct.pack('<I', len(payload))[:3] + bytes([sequence]) + payload


def _read_packet(peer):
    def take(size):
        result = b''
        while len(result) < size:
            part = peer.recv(size - len(result))
            if not part:
                raise EOFError
            result += part
        return result
    header = take(4)
    return take(int.from_bytes(header[:3], 'little'))


def _text(value):
    if value is None:
        return b'\xfb'
    raw = str(value).encode()
    assert len(raw) < 251
    return bytes([len(raw)]) + raw


def _result(columns, rows):
    packets = [bytes([len(columns)])]
    for name in columns:
        packets.append(b''.join(_text(v) for v in ('def', '', '', '', name, ''))
            + b'\x0c' + struct.pack('<HIBHB', 45, 4096, FIELD_TYPE.LONGLONG if name == 'count' else FIELD_TYPE.VAR_STRING, 0, 0) + b'\0\0')
    eof = b'\xfe\0\0\x02\0'
    packets += [eof] + [b''.join(_text(v) for v in row) for row in rows] + [eof]
    return b''.join(_packet(p, i + 1) for i, p in enumerate(packets))


@pytest.fixture
def mysql_ca(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'db.example.com')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(17).not_valid_before(datetime.utcnow() - timedelta(days=1))
        .not_valid_after(datetime.utcnow() + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('db.example.com')]), critical=False)
        .add_extension(x509.KeyUsage(True, False, True, False, False, True, True, False, False), critical=True)
        .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / 'transport-ca.pem', tmp_path / 'transport-key.pem'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


@contextmanager
def transport(monkeypatch, mysql_ca, *, grants=None, identity=None, tls=True, stall=None, columns=None, metadata=0, refusal=None, tables=1):
    """Finite canned responses around real TLS/driver I/O; no database effects."""
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    listener.settimeout(3)
    state = {'queries': [], 'auth': 0, 'dials': [], 'sockets': [], 'closed': threading.Event(),
             'stalled': threading.Event(), 'release': threading.Event(), 'errors': []}
    native_connect, native_dns = socket.socket.connect, socket.getaddrinfo
    port = listener.getsockname()[1]

    def connect(sock, address):
        if address == ('93.184.216.34', 3306):
            state['dials'].append(address)
            state['sockets'].append(sock)
            return native_connect(sock, ('127.0.0.1', port))
        return native_connect(sock, address)

    def dns(host, service, *args, **kwargs):
        if host == 'db.example.com':
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', service))]
        return native_dns(host, service, *args, **kwargs)

    monkeypatch.setattr(socket.socket, 'connect', connect)
    monkeypatch.setattr(socket, 'getaddrinfo', dns)

    def serve():
        peer = None
        try:
            peer, _ = listener.accept()
            peer.settimeout(3)
            caps = CLIENT.PROTOCOL_41 | CLIENT.SECURE_CONNECTION | CLIENT.PLUGIN_AUTH | CLIENT.CONNECT_WITH_DB
            if tls:
                caps |= CLIENT.SSL
            handshake = (b'\x0a8.0.36\0' + struct.pack('<I', 1) + b'12345678\0'
                + struct.pack('<H', caps & 65535) + b'\x2d\x02\0' + struct.pack('<H', caps >> 16)
                + b'\x15' + b'\0' * 10 + b'abcdefghijkl\0mysql_native_password\0')
            if stall == 'handshake':
                state['stalled'].set()
            else:
                peer.sendall(_packet(handshake, 0))
                first = _read_packet(peer)
                if tls:
                    assert len(first) == 32, 'TLS request must precede credential authentication'
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(*map(str, mysql_ca))
                    peer = context.wrap_socket(peer, server_side=True)
                    _read_packet(peer)
                state['auth'] += 1
                answer = b'\0\0\0\x02\0\0\0'
                if refusal is not None:   # an ERR packet: the server's error number and SQLSTATE, then its words
                    answer = b'\xff' + struct.pack('<H', refusal) + b'#HY000 private words of the server'
                peer.sendall(_packet(answer, 2 if not tls else 3))
            while True:
                if stall == 'handshake':
                    if not peer.recv(1):
                        break
                    continue
                command = _read_packet(peer)
                assert command[:1] == b'\x03', 'cleanup must not send QUIT or rollback'
                query = command[1:].decode()
                state['queries'].append(query)
                if stall == 'query' and query.startswith('SELECT * FROM ('):
                    state['stalled'].set()
                    while peer.recv(1):
                        pass
                    break
                if 'CURRENT_USER()' in query:
                    reply = _result(('account', 'login', 'database', 'roles', 'mandatory'),
                        [identity or ('reader@%', 'reader@localhost', 'customer', 'NONE', '')])
                elif query == 'SHOW GRANTS':
                    reply = _result(('Grants',), [(g,) for g in (grants if grants is not None else [
                        'GRANT USAGE ON *.* TO `reader`@`%`',
                        'GRANT SELECT ON `customer`.* TO `reader`@`%`'])])
                elif "TABLE_TYPE = 'BASE TABLE'" in query:   # the probe's count of the tables the login sees
                    reply = _result(('count',), [(tables,)])
                elif 'information_schema' in query:
                    count = metadata.get('ROUTINES' if 'ROUTINES' in query else 'TABLES', 0) if isinstance(metadata, dict) else metadata
                    reply = _result(('count',), [(count,)])
                elif query.startswith('SELECT * FROM ('):
                    reply = _result(columns or ('tenant_id', 'total'),
                        [('tenant-a', '10'), ('tenant-a', '20'), ('tenant-a', '30')])
                else:
                    reply = _packet(b'\0\0\0\x02\0\0\0', 1)
                peer.sendall(reply)
        except (EOFError, OSError):
            pass
        except Exception as error:
            state['errors'].append(type(error).__name__)
        finally:
            if peer is not None:
                peer.close()
            state['closed'].set()
    thread = threading.Thread(target=serve)
    thread.start()
    try:
        yield state
    finally:
        listener.close()
        thread.join(4)
        assert not thread.is_alive(), 'offline transport leaked its owned thread'
        assert not state['errors'], state['errors']


def helper(mysql_ca, *, timeout=1000, password='synthetic-mysql-password'):
    destination = sql.SqlDestination('db.example.com', 3306, 'customer', 'customer', 'mysql')
    binding = sql.SqlBinding('client-a', 'tenant-a', 'staff-a', SecretRef(secret='mysql'), 'v1', destination)
    # Existing driver is a real refusal until the new driver exists, not an import failure.
    driver_type = getattr(sql, 'MySQLDriver', sql.PostgresDriver)
    driver = driver_type(ca_file=str(mysql_ca[0])) if driver_type is not sql.PostgresDriver else driver_type()
    query = sql.NamedQuery('orders', 'SELECT tenant_id, total FROM orders WHERE label = %(label)s',
        {'label': str}, True, 'tenant_id', 2, timeout)
    return sql.SqlHelper(binding=binding, secrets=FixedSecrets(Secret(json.dumps(
        {'user': 'reader', 'password': password}))), driver=driver,
        authorize_metadata=allowed, authorize_rows=allowed, queries=(query,))


def test_mysql_native_named_read_keeps_tenant_bind_tls_cap_and_readonly(monkeypatch, mysql_ca):
    with transport(monkeypatch, mysql_ca) as state:
        service = helper(mysql_ca)
        result = run_async(service.read(principal(), 'orders', {'label': "x' OR true --"}))
        assert result.ok, result.error
        assert result.untrusted and result.capped
        assert result.rows == ({'tenant_id': 'tenant-a', 'total': '10'}, {'tenant_id': 'tenant-a', 'total': '20'})
        assert state['dials'] == [('93.184.216.34', 3306)] and state['auth'] == 1
        assert state['closed'].wait(1)
        queries = state['queries']
        assert 'START TRANSACTION READ ONLY' in queries
        assert any('MAX_EXECUTION_TIME' in q for q in queries)
        assert queries[-1].endswith('WHERE "tenant_id" = \'tenant-a\' LIMIT 3')
        assert "label = 'x\\\' OR true --'" in queries[-1]
        assert not any(q.startswith(('CREATE', 'INSERT', 'UPDATE', 'DELETE', 'ROLLBACK')) for q in queries)


@pytest.mark.parametrize('errno,code', [(1049, 'database_not_found'), (1044, 'database_access_refused'),
                                        (1040, 'database_unavailable')])
def test_mysql_a_refused_database_is_named_by_the_servers_error_number(monkeypatch, mysql_ca, errno, code):
    """1049 is the unknown database; a user with grants on another database only gets 1044 for a name that does not exist."""
    with transport(monkeypatch, mysql_ca, refusal=errno) as state:
        result = run_async(helper(mysql_ca).probe(principal()))
        assert result == sql.SqlResult(False, code)
        assert state['auth'] == 1 and state['queries'] == []


@pytest.mark.parametrize('tables,expected', [(3, sql.ProbeResult(True, tables=3)),
                                             (0, sql.SqlResult(False, 'database_schema_empty'))])
def test_mysql_a_probe_counts_the_tables_the_login_sees(monkeypatch, mysql_ca, tables, expected):
    with transport(monkeypatch, mysql_ca, tables=tables):
        assert run_async(helper(mysql_ca).probe(principal())) == expected


def test_mysql_user_without_a_password_authenticates_and_reads(monkeypatch, mysql_ca):
    with transport(monkeypatch, mysql_ca) as state:
        result = run_async(helper(mysql_ca, password='').read(principal(), 'orders', {'label': 'x'}))
        assert result.ok, result.error
        assert result.rows == ({'tenant_id': 'tenant-a', 'total': '10'}, {'tenant_id': 'tenant-a', 'total': '20'})
        assert state['auth'] == 1


def test_mysql_missing_optional_dependency_closes_the_owned_socket(monkeypatch, mysql_ca):
    native_import = builtins.__import__
    def missing(name, *args, **kwargs):
        if name == 'pymysql':
            raise ImportError('optional client absent')
        return native_import(name, *args, **kwargs)
    with transport(monkeypatch, mysql_ca) as state:
        monkeypatch.setattr(builtins, '__import__', missing)
        result = run_async(helper(mysql_ca).probe(principal()))
        assert not result.ok and result.error == 'database_unavailable'
        assert len(state['sockets']) == 1 and state['sockets'][0].fileno() == -1


@pytest.mark.parametrize('grants', [
    ['GRANT USAGE ON *.* TO "reader"@"%"',
     'GRANT SELECT ON "customer".* TO "reader"@"%"'],
    ['GRANT SELECT ON "customer"."ord""ers" TO "reader"@"%"'],
])
def test_mysql_native_ansi_quotes_grants_reach_the_bound_read(monkeypatch, mysql_ca, grants):
    with transport(monkeypatch, mysql_ca, grants=grants) as state:
        result = run_async(helper(mysql_ca).read(principal(), 'orders', {'label': 'one'}))
        assert result.ok, result.error
        assert result.capped and result.rows[0] == {'tenant_id': 'tenant-a', 'total': '10'}
        assert "SET SESSION sql_mode = CONCAT(@@SESSION.sql_mode, ',ANSI_QUOTES')" in state['queries']
        assert 'START TRANSACTION READ ONLY' in state['queries']
        assert state['queries'][-1].endswith('WHERE "tenant_id" = \'tenant-a\' LIMIT 3')
        assert state['auth'] == 1 and state['closed'].wait(1)


@pytest.mark.parametrize('grant,accepted', [
    ('GRANT SELECT ON "cust""omer"."ord""ers" TO "read""er"@"ho""st"', True),
    ('GRANT USAGE ON *.* TO ""@"%"', True),
    ('GRANT SELECT, SHOW VIEW ON `customer`."orders" TO \'read\'\'er\'@"%"', True),
    ('GRANT SELECT ON "customer`.* TO "reader"@"%"', False),
    ('GRANT SELECT ON "customer".* TO "reader`@"%"', False),
    ('GRANT SELECT ON "customer".* TO "read"er"@"%"', False),
    ('GRANT SELECT ON "customer".* TO "reader"@"%`', False),
    ('GRANT SELECT ON "".* TO "reader"@"%"', False),
    ('GRANT SELECT ON "customer".* TO "reader"@"%" trailing', False),
])
def test_mysql_ansi_grant_tokens_require_balanced_quotes_and_doubled_escapes(grant, accepted):
    from agentogami.adapters.sql.mysql import _GRANT
    assert bool(_GRANT.fullmatch(grant)) is accepted


@pytest.mark.parametrize('evidence', [
    'GRANT SELECT, INSERT ON `customer`.* TO `reader`@`%`',
    'GRANT UPDATE (`total`) ON `customer`.`orders` TO `reader`@`%`',
    'GRANT SELECT ON `customer`.* TO `reader`@`%` WITH GRANT OPTION',
    'GRANT EXECUTE ON PROCEDURE `customer`.`writer` TO `reader`@`%`',
    'GRANT SYSTEM_USER ON *.* TO `reader`@`%`',
    'GRANT `dormant_writer`@`%` TO `reader`@`%`',
    'GRANT ALL PRIVILEGES ON *.* TO `reader`@`%`',
    'unrecognized grant evidence',
    'GRANT SELECT, INSERT ON "customer".* TO "reader"@"%"',
    'GRANT SELECT ON "customer".* TO "reader"@"%" WITH GRANT OPTION',
    'GRANT EXECUTE ON PROCEDURE "customer"."writer" TO "reader"@"%"',
    'GRANT "dormant_writer"@"%" TO "reader"@"%"',
    'GRANT SELECT ON "customer`.* TO "reader"@"%"',
    'GRANT SELECT ON "customer".* TO "reader"@"%"; GRANT UPDATE ON *.* TO "reader"@"%"',
])
def test_mysql_native_probe_refuses_writable_role_routine_and_ambiguous_grants(monkeypatch, mysql_ca, evidence):
    with transport(monkeypatch, mysql_ca, grants=['GRANT SELECT ON `customer`.* TO `reader`@`%`', evidence]) as state:
        result = run_async(helper(mysql_ca).probe(principal()))
        assert result.error == 'credential_not_readonly' and not result.ok
        assert not any(q.startswith(('CREATE', 'INSERT', 'UPDATE', 'DELETE', 'DROP')) for q in state['queries'])
        assert state['closed'].wait(1)


@pytest.mark.parametrize('identity,metadata,error', [
    (('writer@%', 'reader@localhost', 'customer', 'NONE', ''), 0, 'credential_identity_changed'),
    (('reader@%', 'reader@localhost', 'other', 'NONE', ''), 0, 'credential_identity_changed'),
    (('reader@%', 'reader@localhost', 'customer', '`writer`@`%`', ''), 0, 'credential_not_readonly'),
    (('reader@%', 'reader@localhost', 'customer', 'NONE', 'mandatory_writer'), 0, 'credential_not_readonly'),
    (None, 1, 'credential_not_readonly'),
    pytest.param(None, {'ROUTINES': 0, 'TABLES': 1}, 'credential_not_readonly', id='definer_view'),
])
def test_mysql_native_probe_refuses_changed_identity_roles_and_stored_code(monkeypatch, mysql_ca, identity, metadata, error):
    with transport(monkeypatch, mysql_ca, identity=identity, metadata=metadata):
        result = run_async(helper(mysql_ca).probe(principal()))
        assert not result.ok and result.error == error


@pytest.mark.parametrize('attack', ['downgrade', 'hostname', 'untrusted_ca'])
def test_mysql_native_auth_requires_verified_tls_before_credentials(monkeypatch, mysql_ca, attack):
    with transport(monkeypatch, mysql_ca, tls=attack != 'downgrade') as state:
        service = helper(mysql_ca)
        if attack == 'hostname':
            service.binding = replace(service.binding, destination=replace(service.binding.destination, host='93.184.216.34'))
        elif attack == 'untrusted_ca':
            service.driver = sql.MySQLDriver()
        result = run_async(service.probe(principal()))
        assert not result.ok and result.error == 'database_unavailable'
        assert state['auth'] == 0, 'credentials sent before verified TLS'
        assert state['closed'].wait(1)


def test_mysql_dns_rejects_a_private_answer_after_the_candidate_cap(monkeypatch, mysql_ca):
    with transport(monkeypatch, mysql_ca) as state:
        def mixed(*args):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (f'93.184.216.{i}', 3306))
                for i in range(34, 43)] + [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 3306))]
        monkeypatch.setattr(socket, 'getaddrinfo', mixed)
        result = run_async(helper(mysql_ca).probe(principal()))
        assert not result.ok and state['dials'] == []


@pytest.mark.parametrize('stop', ['deadline', 'cancel'])
def test_mysql_late_dns_has_no_dial_authority_after_total_deadline_or_cancel(monkeypatch, mysql_ca, stop):
    entered, release, ended = threading.Event(), threading.Event(), threading.Event()
    with transport(monkeypatch, mysql_ca) as state:
        def delayed(*args):
            entered.set()
            assert release.wait(3)
            ended.set()
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 3306))]
        monkeypatch.setattr(socket, 'getaddrinfo', delayed)
        async def scenario():
            task = asyncio.create_task(helper(mysql_ca, timeout=150).read(principal(), 'orders', {'label': 'one'}))
            try:
                assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), 2)
                if stop == 'cancel':
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 1)
                else:
                    result = await asyncio.wait_for(task, 1)
                    assert result.error == 'query_cancelled'
                assert state['dials'] == []
            finally:
                release.set()
                assert await asyncio.wait_for(asyncio.to_thread(ended.wait, 1), 2)
            await asyncio.sleep(0)  # flush only the already-finished DNS delivery
            assert state['dials'] == []
        run_async(scenario())


@pytest.mark.parametrize('phase', ['handshake', 'query'])
@pytest.mark.parametrize('stop', ['deadline', 'cancel'])
def test_mysql_native_socket_wait_is_closed_and_drained_at_total_deadline(monkeypatch, mysql_ca, phase, stop):
    from agentogami.adapters.sql import mysql as driver_module
    monkeypatch.setattr(driver_module, '_PROBE_TIMEOUT_MS', 200)
    with transport(monkeypatch, mysql_ca, stall=phase) as state:
        async def scenario():
            service = helper(mysql_ca, timeout=200)
            task = asyncio.create_task(service.probe(principal()) if phase == 'handshake'
                else service.read(principal(), 'orders', {'label': 'one'}))
            assert await asyncio.wait_for(asyncio.to_thread(state['stalled'].wait, 1), 2)
            if stop == 'cancel':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
            else:
                result = await asyncio.wait_for(task, 1)
                assert not result.ok and result.error == 'query_cancelled'
            assert await asyncio.wait_for(asyncio.to_thread(state['closed'].wait, 1), 2)
            assert not any(q.startswith(('ROLLBACK', 'QUIT')) for q in state['queries'])
        run_async(scenario())


@pytest.mark.parametrize('stop', ['deadline', 'cancel'])
def test_mysql_unrelated_default_executor_saturation_cannot_extend_credential_custody(monkeypatch, mysql_ca, stop):
    release = threading.Event()
    with transport(monkeypatch, mysql_ca, stall='query') as state:
        async def scenario():
            loop = asyncio.get_running_loop()
            executor = ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(executor)
            occupied, connected = asyncio.Event(), asyncio.Event()
            native_connect = socket.socket.connect
            def observe_connect(sock, address):
                if address == ('93.184.216.34', 3306):
                    connected.set()
                return native_connect(sock, address)
            monkeypatch.setattr(socket.socket, 'connect', observe_connect)
            def occupy():
                loop.call_soon_threadsafe(occupied.set)
                assert release.wait(3)
            blocker = loop.run_in_executor(None, occupy)
            await occupied.wait()
            service = helper(mysql_ca, timeout=100 if stop == 'deadline' else 1000)
            pending = asyncio.create_task(service.read(principal(), 'orders', {'label': 'one'}))
            ended = False
            try:
                await asyncio.wait_for(connected.wait(), 1)
                if stop == 'cancel':
                    await asyncio.wait({pending}, timeout=.05)
                    pending.cancel()
                done, _ = await asyncio.wait({pending}, timeout=.5)
                ended = bool(done)
            finally:
                release.set()
                await blocker
                try:
                    outcome = await asyncio.wait_for(pending, 2)
                except asyncio.CancelledError:
                    outcome = None
            assert ended, 'unrelated default-executor work extended MySQL deadline/cancellation and credential custody'
            if stop == 'deadline':
                assert outcome is not None and outcome.error == 'query_cancelled'
            else:
                assert outcome is None
        run_async(scenario())


def test_mysql_exhausted_native_capacity_refuses_without_authentication_or_late_work(monkeypatch, mysql_ca):
    from agentogami.adapters.sql import mysql as driver_module
    capacity = threading.BoundedSemaphore(1)
    assert capacity.acquire(blocking=False)
    monkeypatch.setattr(driver_module, '_NATIVE_SLOTS', capacity, raising=False)
    with transport(monkeypatch, mysql_ca) as state:
        result = run_async(helper(mysql_ca).read(principal(), 'orders', {'label': 'one'}))
        try:
            assert not result.ok and result.error == 'query_cancelled'
            assert state['auth'] == 0 and state['queries'] == []
            assert len(state['sockets']) == 1 and state['sockets'][0].fileno() == -1
        finally:
            capacity.release()
        assert state['closed'].wait(1)
        assert state['auth'] == 0 and state['queries'] == []
