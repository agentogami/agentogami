"""T04.57 test_tcp_egress_needs_approved_host_port: helper-side TCP egress, offline.

Exact database/bastion host:port, DNS/address checks and SSH tunnels belong to the
trusted SQL helper; model-written code in the sandbox gets none of it. Fixtures follow
test_sql_connector.py (offline driver factory), test_sql_ssh.py (route, mixed bastion DNS) and
test_egress_policy.py (broker Policy); no real network, database or SSH client is used. MySQL's
private-answer refusal is pinned in test_mysql_driver.py (state['dials'] == []).
"""
import base64
from dataclasses import replace
import hashlib
import json
import socket
import struct
import subprocess
from types import SimpleNamespace

import psycopg
import pytest

from agentogami.adapters import egress_broker
from agentogami.adapters.sql import (NamedQuery, PostgresDriver, SqlBinding, SqlDestination, SqlHelper,
    SqlRefused, SqlSshRoute)
from agentogami.contracts import Principal, PrincipalKind, Secret, SecretRef
from agentogami.hosts.sql_tools import SqlTools, endpoints
from agentogami.testing.db import run_async

PRIVATE_ANSWERS = ['10.0.0.5', '127.0.0.1', '169.254.169.254', '100.64.0.1', '192.168.1.9', '::1', 'fd00::1']


def principal():
    return Principal(client_id='c', tenant_id='t', subject_id='u', kind=PrincipalKind.USER, scopes=frozenset())


def binding(**changes):
    destination = SqlDestination('db.example.com', 5432, 'customer', 'data')
    return SqlBinding('c', 't', 'u', SecretRef(secret='db'), '0', destination, **changes)


def query():
    return NamedQuery('orders', 'SELECT tenant_id,total FROM orders', {}, True, 'tenant_id', 100, 1000)


def route():
    key = 'ssh-ed25519 ' + base64.b64encode(b''.join(struct.pack('>I', len(v)) + v for v in (b'ssh-ed25519', b'x' * 32))).decode()
    return SqlSshRoute(SecretRef(secret='bastion'), '0', 'bastion.example.com', 22, key, '10.20.30.40')


class Secrets:
    def __init__(self, raw):
        self.value = Secret(json.dumps(raw))

    async def resolve(self, ref):
        return self.value


async def allowed(*args):
    return True


def dns(monkeypatch, *addresses, port=5432):
    answers = [(socket.AF_INET6 if ':' in ip else socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port)) for ip in addresses]
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args: answers)


def dials(monkeypatch):
    sent = []

    async def connect(**kwargs):
        sent.append((kwargs['host'], kwargs['hostaddr'], kwargs['port']))
        raise RuntimeError('backend error must never be copied into a result')
    monkeypatch.setattr(psycopg.AsyncConnection, 'connect', connect)
    return sent


def probe(raw=None, **bound):
    helper = SqlHelper(binding=binding(**bound), secrets=Secrets(raw or {'user': 'reader', 'password': 'synthetic-only-password'}),
        driver=PostgresDriver(), authorize_metadata=allowed, authorize_rows=allowed)
    return run_async(helper.probe(principal()))


def test_tcp_egress_needs_approved_host_port(monkeypatch):
    """Only the sealed destination host:port is ever dialled; everything else is refused before any dial."""
    sent = dials(monkeypatch)
    dns(monkeypatch, '8.8.8.8')
    # The approved destination is dialled exactly once, at its own port and at the checked public address.
    assert probe().error == 'database_unavailable'
    assert sent == [('db.example.com', '8.8.8.8', 5432)]
    # An unapproved port cannot arrive through the credential: host/port/address keys are refused unused.
    for extra in ({'port': 5433}, {'host': 'other.example.com'}, {'hostaddr': '8.8.4.4'}, {'port': '5433'}):
        sent.clear()
        result = probe({'user': 'reader', 'password': 'synthetic-only-password', **extra})
        assert (result.ok, result.error, sent) == (False, 'credential_invalid', [])
    # ... nor through a declaration or stored destination that differs from the reviewed binding.
    declared = binding()
    source = SqlTools(credentials=None, declarations=((declared, query()),)).bind(SimpleNamespace(), fence=None)

    def stored(port):
        return {'ref': 'db', 'revision': 0, 'owner_subject_id': 'u', 'kind': 'postgresql',
            'destination': {'host': 'db.example.com', 'port': port, 'database': 'customer', 'schema': 'data'}}
    assert source._matches(stored(5432), principal(), declared) is True
    for port in (5433, 22, 3306):
        assert source._matches(stored(port), principal(), declared) is False
    for bad in (0, 65536, True, '5432', None):
        with pytest.raises(ValueError):
            SqlDestination('db.example.com', bad, 'customer', 'data')
    # The bastion is approved by exact host:port as well: a different port is a different (invalid) route.
    assert endpoints(binding(ssh=route())) == ('db.example.com:5432', 'bastion.example.com:22')
    for changes in ({'bastion_port': 0}, {'bastion_port': '22'}, {'bastion_port': True}, {'bastion_host': 'bastion.example.com:22'}):
        with pytest.raises(ValueError):
            replace(route(), **changes)


@pytest.mark.parametrize('private', PRIVATE_ANSWERS)
@pytest.mark.parametrize('mixed', [False, True])
def test_tcp_egress_private_dns_answer_stops_the_database_dial(monkeypatch, private, mixed):
    sent = dials(monkeypatch)
    dns(monkeypatch, *(['8.8.8.8'] if mixed else []), private)
    result = probe()
    # The refusal names its stage (a private answer, by WebAddressRefused's class); still nothing is dialled
    assert (result.ok, result.error, sent) == (False, 'database_address_not_public', [])


def test_tcp_egress_private_bastion_answer_spawns_no_ssh_client(monkeypatch, tmp_path):
    import agentogami.adapters.sql.ssh as ssh
    executable = tmp_path / 'ssh'
    executable.write_bytes(b'synthetic-client')
    spawned = []
    native = subprocess.Popen

    def observed(argv, **kwargs):
        if argv[0] == str(executable):
            spawned.append(argv)
            raise AssertionError('a private bastion answer must not spawn SSH')
        return native(argv, **kwargs)
    monkeypatch.setattr(ssh.subprocess, 'Popen', observed)
    tunnel = ssh.TrustedSshTunnel(executable=executable, sha256=hashlib.sha256(executable.read_bytes()).hexdigest())
    for private in PRIVATE_ANSWERS:
        dns(monkeypatch, private, port=22)

        async def scenario():
            with pytest.raises(SqlRefused, match='database_unavailable'):
                async with tunnel.open(route(), 5432, Secret('{"user":"relay","private_key":"synthetic-key"}')):
                    raise AssertionError('private bastion answer was admitted')
        run_async(scenario())
    assert spawned == []
    # The tunnel's database target must itself be an exact numeric, non-metadata address.
    for target in ('db.example.com', '169.254.169.254', ''):
        with pytest.raises(ValueError):
            replace(route(), target_ip=target)


def test_tcp_egress_sandbox_gets_no_direct_database_or_ssh_authority():
    """The sandbox's own policy never carries the helper's host:port entries, so the broker refuses them."""
    tunnelled = binding(ssh=route())
    source = SqlTools(credentials=None, declarations=((tunnelled, query()),)).bind(SimpleNamespace(), fence=None)
    requested = ['db.example.com:5432', 'DB.EXAMPLE.COM.:5432', 'bastion.example.com:22', 'api.example.com:443',
        'db.example.com:443', 'bastion.example.com:2222']
    kept = run_async(source.sandbox_hosts(None, None, SimpleNamespace(credential_refs=[]), requested))
    assert kept == ['api.example.com:443', 'db.example.com:443', 'bastion.example.com:2222']
    # Same policy object the host builds for the sandbox broker (agentogami/hosts/sandbox_outputs.py:approve_egress).
    policy = egress_broker.Policy(tuple(kept), 2 ** 40)
    for target in ('db.example.com:5432', 'bastion.example.com:22', 'db.example.com:3306', 'db.example.com:22',
            '10.20.30.40:5432', '127.0.0.1:5432', '169.254.169.254:80'):
        with pytest.raises(ValueError):
            policy.authorize(target)
    assert policy.authorize('api.example.com:443') == ('api.example.com', 443)
    # Without any task approval the broker has nothing to authorize at all (denied by default).
    with pytest.raises(ValueError):
        egress_broker.Policy((), 2 ** 40).authorize('db.example.com:5432')
