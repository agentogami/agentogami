"""Exact trusted SSH routes; synthetic secrets and offline transports only."""
from dataclasses import asdict, replace
import asyncio
import base64
import struct
import socket
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentogami.adapters import sql
from agentogami.contracts import Secret, SecretRef
from agentogami.testing.db import run_async
from agentogami.hosts.credential_routes import PutCredential


def host_key():
    fields = (b"ssh-ed25519", b"x" * 32)
    return "ssh-ed25519 " + base64.b64encode(b"".join(struct.pack(">I", len(v)) + v for v in fields)).decode()


def route(**changes):
    assert hasattr(sql, "SqlSshRoute"), "immutable trusted SQL SSH declaration is missing"
    return sql.SqlSshRoute(**dict(credential=SecretRef(secret="bastion"), credential_version="0",
        bastion_host="bastion.example.com", bastion_port=22, host_key=host_key(),
        target_ip="10.20.30.40", **changes))


def test_sql_ssh_declaration_binds_exact_route_and_sealed_destination():
    tunnel = route()
    destination = sql.SqlDestination("db.internal.example", 5432, "customer", "public")
    binding = sql.SqlBinding("c", "t", "u", SecretRef(secret="db"), "0", destination, ssh=tunnel)
    assert binding.ssh == tunnel
    declaration = asdict(destination)
    declaration["ssh"] = {**asdict(tunnel), "credential": tunnel.credential.secret}
    body = PutCredential(value="synthetic", kind="postgresql", expected_revision=None, destination=declaration)
    assert body.destination == declaration
    assert replace(binding, ssh=replace(tunnel, target_ip="10.20.30.41")) != binding
    assert replace(binding, ssh=replace(tunnel, credential_version="1")) != binding
    for changes in ({"target_ip": "db.internal.example"}, {"host_key": ""},
                    {"host_key": "ssh-ed25519 eA=="}, {"bastion_host": "-oProxyCommand=bad"},
                    {"bastion_port": True}, {"target_ip": "169.254.169.254"}):
        with pytest.raises(ValueError):
            replace(tunnel, **changes)
    with pytest.raises(ValueError):
        replace(binding, ssh=replace(tunnel, credential=binding.credential))


def test_sql_ssh_client_uses_strict_pinned_identity_scrubbed_env_and_exact_route(tmp_path, monkeypatch):
    from importlib import import_module
    assert hasattr(sql, "SqlSshRoute")
    assert (Path(sql.__file__).parent / "ssh.py").exists(), "trusted native SSH tunnel adapter is missing"
    ssh = import_module("agentogami.adapters.sql.ssh")
    executable = tmp_path / "ssh.exe"
    executable.write_bytes(b"synthetic-client")
    calls = []
    class Child:
        pid = 48123
        returncode = None
        def poll(self):
            return self.returncode
        def kill(self):
            self.returncode = -9
        def wait(self, timeout=None):
            assert self.returncode is not None
            return self.returncode
    child = Child()
    original_popen = subprocess.Popen
    def spawn(argv, **kwargs):
        if argv[0] != str(executable):
            return original_popen(argv, **kwargs)
        calls.append((argv, kwargs))
        identity = Path(argv[argv.index("-i") + 1])
        assert identity.read_text() == "synthetic-private-key\n"
        assert Path(argv[argv.index("-F") + 1]).read_text() == "User dbrelay\n"
        known = next(v.split("=", 1)[1].strip('"') for v in argv if v.startswith("UserKnownHostsFile="))
        assert Path(known).read_text() == "[bastion.example.com]:22 " + host_key() + "\n"
        return child
    monkeypatch.setenv("SSH_AUTH_SOCK", "ambient-agent-secret")
    monkeypatch.setenv("SECRET_TOKEN", "ambient-secret")
    monkeypatch.setattr(ssh, "_spawn_owned", spawn)
    async def addresses(host, port):
        return ["93.184.216.34"]
    monkeypatch.setattr(ssh, "_addresses", addresses)
    monkeypatch.setattr(ssh, "_listener_owned", lambda port, pid: pid == child.pid)
    tunnel = ssh.TrustedSshTunnel(executable=executable,
        sha256=hashlib.sha256(executable.read_bytes()).hexdigest())
    async def scenario():
        async with tunnel.open(route(), 5432, Secret(json.dumps({"user": "dbrelay", "private_key": "synthetic-private-key"}))) as endpoint:
            assert endpoint[0] == "127.0.0.1" and endpoint[1] > 0
            argv, kwargs = calls[0]
            assert argv[-1] == "93.184.216.34" and argv[-2] == "--"
            assert "HostKeyAlias=[bastion.example.com]:22" in argv
            assert any(v.endswith(":10.20.30.40:5432") for v in argv)
            for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                           "ExitOnForwardFailure=yes", "IdentitiesOnly=yes", "IdentityAgent=none",
                           "ProxyCommand=none", "ProxyJump=none", "ForwardAgent=no",
                           "ControlMaster=no", "ControlPath=none", "ControlPersist=no"):
                assert option in argv
            assert "synthetic-private-key" not in repr(argv)
            assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["stderr"] == subprocess.DEVNULL
            assert "SSH_AUTH_SOCK" not in kwargs["env"] and "SECRET_TOKEN" not in kwargs["env"]
        assert child.returncode == -9
        assert not Path(calls[0][0][calls[0][0].index("-i") + 1]).exists()
        assert "dbrelay" not in repr(calls[0][0]), "sealed SSH username entered child argv"
    run_async(scenario())


def test_sql_ssh_driver_preserves_logical_tls_identity_and_numeric_local_dial(tmp_path, monkeypatch):
    import agentogami.adapters.sql.ssh as ssh
    import agentogami.adapters.sql.postgres as postgres
    from contextlib import asynccontextmanager
    calls = []
    @asynccontextmanager
    async def endpoint(self, declaration, port, credential):
        assert declaration == route() and port == 5432
        yield "127.0.0.1", 45678
    async def connect(**kwargs):
        calls.append(kwargs)
        raise sql.SqlRefused("database_unavailable")
    monkeypatch.setattr(ssh.TrustedSshTunnel, "open", endpoint)
    monkeypatch.setattr(postgres._UnpooledConnection, "connect", connect)
    tunnel = ssh.TrustedSshTunnel(executable=tmp_path / "ssh.exe", sha256="0" * 64)
    assert "ssh_tunnel" in __import__("inspect").signature(sql.PostgresDriver).parameters, "trusted SQL transport hook is missing"
    driver = sql.PostgresDriver(ssh_tunnel=tunnel)
    async def scenario():
        with pytest.raises(sql.SqlRefused):
            await driver.probe(sql.SqlDestination("db.private.example", 5432, "customer", "public"),
                Secret('{"user":"reader","password":"synthetic-password"}'),
                _ssh=(route(), Secret('{"user":"relay","private_key":"synthetic-key"}')))
    run_async(scenario())
    assert calls[0]["host"] == "db.private.example" and calls[0]["hostaddr"] == "127.0.0.1"
    assert calls[0]["port"] == 45678 and calls[0]["sslmode"] == "verify-full"


def test_sql_ssh_result_refuses_companion_secret_echo():
    secret = Secret('{"user":"reader","password":"synthetic-password"}')
    ssh = Secret('{"user":"relay","private_key":"synthetic-private-key"}')
    with pytest.raises(sql.SqlRefused, match="result_credential_refused"):
        sql.safe_result(sql.SqlResult(True, rows=({"echo": "synthetic-private-key"},)), secret, ssh)


def test_sql_ssh_total_deadline_includes_secret_custody_wait(monkeypatch):
    from contextlib import asynccontextmanager
    import agentogami.adapters.sql.postgres as postgres
    from test_sql_connector import principal
    monkeypatch.setattr(postgres, '_PROBE_TIMEOUT_MS', 50)
    ended = []
    class Secrets:
        @asynccontextmanager
        async def _resolve_sql_scoped(self, binding):
            try:
                await asyncio.Event().wait()
                yield None
            finally:
                ended.append(True)
    class Driver:
        async def probe(self,*args,**kwargs):
            raise AssertionError('no driver before custody')
    async def allowed(*args):
        return True
    binding=sql.SqlBinding('client-a','tenant-a','staff-a',SecretRef(secret='db'),'0',
        sql.SqlDestination('db.private.example',5432,'customer','public'),ssh=route())
    helper=sql.SqlHelper(binding=binding,secrets=Secrets(),driver=Driver(),authorize_metadata=allowed,authorize_rows=allowed)
    async def scenario():
        pending=asyncio.create_task(helper.probe(principal()))
        try:
            done,_=await asyncio.wait({pending},timeout=.3)
            assert done, 'SSH helper deadline excluded the credential/key/lock wait'
            outcome=await pending
            assert not outcome.ok and outcome.error=='query_cancelled' and ended==[True]
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending,return_exceptions=True)
    run_async(scenario())


def test_sql_ssh_cancelled_admitted_worker_drains_despite_repeated_cancellation():
    import agentogami.adapters.sql.ssh as ssh
    blocker_entered,release=threading.Event(),threading.Event()
    def blocker():
        blocker_entered.set()
        assert release.wait(3)
    async def scenario():
        pending=asyncio.create_task(ssh._joined(blocker, _cancel_queued=True))
        deadline=asyncio.get_running_loop().time()+2
        try:
            while not blocker_entered.is_set():
                assert asyncio.get_running_loop().time()<deadline
                await asyncio.sleep(.001)
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
            assert not pending.done(), 'cancellation abandoned its admitted worker'
        finally:
            release.set()
        await asyncio.gather(pending,return_exceptions=True)
        assert pending.cancelled()
    run_async(scenario())


def test_sql_ssh_listener_ownership_refuses_impostor_pid():
    from agentogami.adapters.sql.ssh import _listener_owned
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        listener.listen(1)
        port=listener.getsockname()[1]
        assert _listener_owned(port,os.getpid())
        assert not _listener_owned(port,os.getpid()+1), 'readiness admitted another process listener'


def test_sql_ssh_deadline_does_not_wait_for_unstarted_shared_executor_job():
    from agentogami.adapters.sql.ssh import _joined
    entered, release = threading.Event(), threading.Event()
    calls = []
    executor = ThreadPoolExecutor(max_workers=1)
    def blocker():
        entered.set()
        assert release.wait(3)
    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(executor)
        occupied = loop.run_in_executor(None, blocker)
        while not entered.is_set():
            await asyncio.sleep(.001)
        helper = object.__new__(sql.SqlHelper)
        async def operation():
            return await _joined(lambda: calls.append(True), _cancel_queued=True)
        pending = asyncio.create_task(helper._deadline(operation, 50))
        try:
            done, _ = await asyncio.wait({pending}, timeout=.3)
            assert done, '50ms deadline retained custody behind an unrelated executor worker at 300ms'
        finally:
            release.set()
            await asyncio.gather(pending, occupied, return_exceptions=True)
    run_async(scenario())


@pytest.mark.skipif(os.name != 'nt', reason='Windows DACL subprocess budget')
@pytest.mark.parametrize('command', ['whoami.exe','icacls.exe'])
def test_sql_ssh_dacl_subprocesses_use_the_remaining_total_deadline(tmp_path,monkeypatch,command):
    from agentogami.adapters.sql import ssh
    calls=[]
    def delayed(argv,*,timeout,**kwargs):
        if Path(argv[0]).name.lower()!=command:
            return subprocess.CompletedProcess(argv,0,stdout=b'"user","S-1-5-21-123"')
        calls.append(timeout)
        time.sleep(min(timeout,.4))
        raise subprocess.TimeoutExpired(argv[0],timeout)
    monkeypatch.setattr(subprocess,'run',delayed)
    async def scenario():
        helper=object.__new__(sql.SqlHelper)
        pending=asyncio.create_task(helper._deadline(
            lambda:ssh._joined(ssh._private_directory,tmp_path,_cancel_queued=True),50))
        try:
            done,_=await asyncio.wait({pending},timeout=.3)
            assert done, 'DACL subprocess retained custody past the 50ms total deadline at 300ms'
            assert calls and 0<calls[0]<=.05
        finally:
            await asyncio.gather(pending,return_exceptions=True)
    run_async(scenario())


def test_sql_ssh_mixed_bastion_answers_refuse_before_any_child(tmp_path,monkeypatch):
    import agentogami.adapters.sql.ssh as ssh
    executable=tmp_path/'ssh.exe'
    executable.write_bytes(b'synthetic-client')
    native_dns=socket.getaddrinfo
    def answers(host,port,*args,**kwargs):
        if host=='bastion.example.com':
            return [(socket.AF_INET,socket.SOCK_STREAM,6,'',('93.184.216.34',port)),
                    (socket.AF_INET,socket.SOCK_STREAM,6,'',('10.0.0.2',port))]
        return native_dns(host,port,*args,**kwargs)
    calls=[]
    native_popen=subprocess.Popen
    def observed(argv,**kwargs):
        if argv[0]==str(executable):
            calls.append(True)
            raise AssertionError('mixed DNS must not spawn SSH')
        return native_popen(argv,**kwargs)
    monkeypatch.setattr(socket,'getaddrinfo',answers)
    monkeypatch.setattr(ssh.subprocess,'Popen',observed)
    tunnel=ssh.TrustedSshTunnel(executable=executable,sha256=hashlib.sha256(executable.read_bytes()).hexdigest())
    async def scenario():
        with pytest.raises(sql.SqlRefused,match='database_unavailable'):
            async with tunnel.open(route(),5432,Secret('{"user":"relay","private_key":"synthetic-key"}')):
                raise AssertionError('mixed DNS was admitted')
    run_async(scenario())
    assert calls==[]


@pytest.mark.parametrize('invalid',[None,[],{'credential':'x'}, {'credential':'x','extra':'field'}])
def test_sql_ssh_malformed_route_metadata_is_an_opaque_validation_refusal(invalid):
    from pydantic import ValidationError
    destination=asdict(sql.SqlDestination('db.private.example',5432,'customer','public'))
    destination['ssh']=invalid
    with pytest.raises(ValidationError):
        PutCredential(value='synthetic-password',kind='postgresql',expected_revision=None,destination=destination)
