"""explicit real OpenSSH acceptance; select this path, no implicit server.

Requires the hash-recorded owned local fixture. No skip or live external service.
The ordinary suite keeps the offline declaration/lifecycle/custody regressions.
"""
import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import sys
import time
from dataclasses import asdict

import pytest

from agentogami.adapters import sql
from agentogami.adapters.sql.ssh import TrustedSshTunnel
from agentogami.contracts import Secret, SecretRef
from agentogami.testing.db import run_async
from test_sql_connector import sql_database
from test_sql_ssh import host_key
from mysql_server_acceptance import mysql_server
from test_sealed_credentials import credential_api,credential_root
from test_api import api_db, ALICE, on_the_host


def selected_ssh_client(environment):
    explicit = {'AGENTOGAMI_SSH_TEST_CLIENT', 'AGENTOGAMI_SSH_TEST_CLIENT_SHA256'}
    if any(name in environment for name in explicit):
        assert all(environment.get(name) for name in explicit), 'explicit SSH client requires both path and SHA256'
        client = Path(environment['AGENTOGAMI_SSH_TEST_CLIENT'])
        sha = environment['AGENTOGAMI_SSH_TEST_CLIENT_SHA256']
    else:
        client = Path('C:/WINDOWS/System32/OpenSSH/ssh.exe')
        sha = '98d447730047f5df91373e852d057928a921c3d1e89938700ab656ba84b19dc8'
    assert client.is_absolute() and client.is_file() and not client.is_symlink(), 'absolute inspected SSH client required'
    assert len(sha) == 64 and hashlib.sha256(client.read_bytes()).hexdigest() == sha, 'SSH client bytes differ from inventory'
    return client, sha


class SshFixture(tuple):
    def __new__(cls, tunnel, route, secret, targets):
        result = super().__new__(cls, (tunnel, route, secret))
        result.targets = targets
        return result

    def connection(self, destination):
        tunnel, route, secret = self
        target = self.targets.get(destination.driver)
        if target is not None:
            route = replace(route, target_ip=target['ip'])
            destination = replace(destination, port=target['port'])
        return tunnel, route, secret, destination


@pytest.fixture
def ssh_server(monkeypatch):
    path = os.environ.get('AGENTOGAMI_SSH_TEST_RESOURCE')
    assert path, 'explicit acceptance requires AGENTOGAMI_SSH_TEST_RESOURCE'
    resource = json.loads(Path(path).read_text())
    actual = json.loads(subprocess.check_output(['docker','inspect',resource['container_id']],text=True))[0]
    if resource.get('schema') == 'portable-ssh1':
        from scripts.trusted_sql_release_checks import validate_ssh_resource
        validate_ssh_resource(resource, actual, Path(path))
    else:
        assert 'targets' not in resource, 'legacy fixture cannot supply unchecked target overrides'
    assert actual['Id'] == resource['container_id'] and actual['Image'] == resource['image_id']
    assert actual['State']['Running'] and actual['HostConfig']['ReadonlyRootfs']
    assert actual['HostConfig']['Memory'] == 134217728 and actual['HostConfig']['PidsLimit'] == 48
    assert actual['NetworkSettings']['Ports']['2222/tcp'] == [{'HostIp':'127.0.0.1','HostPort':str(resource['port'])}]
    client, sha = selected_ssh_client(os.environ)
    tunnel = TrustedSshTunnel(executable=client,sha256=sha,dev=True)
    route = sql.SqlSshRoute(SecretRef(secret='ssh-native'), '0', '127.0.0.1',resource['port'],
        resource['host_key'],resource['target_ip'])
    secret = Secret(json.dumps({'user':resource['user'],'private_key':Path(resource['client_file']).read_text()}))
    return SshFixture(tunnel, route, secret, resource.get('targets', {}))


@pytest.mark.postgres
def test_sql_ssh_native_postgres_readonly_caps_deadline_and_exact_child_cleanup(sql_database, ssh_server, monkeypatch):
    from agentogami.adapters.sql import ssh as native
    tunnel, route, secret, destination = ssh_server.connection(sql_database.binding.destination)
    children = []
    popen = native._spawn_owned
    def observed(argv, **kwargs):
        child = popen(argv, **kwargs)
        if argv[0] == str(tunnel.executable):
            children.append((child, argv))
        return child
    monkeypatch.setattr(native,'_spawn_owned',observed)
    driver = sql.PostgresDriver(dev=True,ssh_tunnel=tunnel)
    async def scenario():
        selected = replace(destination,host='db.private.example')
        await driver.probe(selected,sql_database.credential,_ssh=(route,secret))
        query = sql.NamedQuery('ssh_rows',f'SELECT tenant_id,total FROM "{selected.schema}".orders',{},True,'tenant_id',2,2000)
        statement, bound = query.bind({},'tenant-a')
        result = await driver.read(selected,sql_database.credential,query,statement,bound,_ssh=(route,secret))
        assert result.ok and result.capped and tuple(row['total'] for row in result.rows)==(10,20)
        # Leave room for native guardian/client startup; this case must reach
        # SQL and cancel the five-second query. Short setup deadlines are tested
        # separately and must refuse before late authentication.
        slow=sql.NamedQuery('ssh_slow','SELECT pg_catalog.pg_sleep(5) AS waited',{},False,None,1,2000)
        with pytest.raises(sql.SqlRefused,match='query_cancelled'):
            await driver.read(selected,sql_database.credential,slow,*slow.bind({},'tenant-a'),_ssh=(route,secret))
        sql_database.grant('INSERT')
        with pytest.raises(sql.SqlRefused,match='credential_not_readonly'):
            await driver.probe(selected,sql_database.credential,_ssh=(route,secret))
    run_async(scenario())
    assert len(children)==4
    for child, argv in children:
        assert child.poll() is not None, 'native SSH child survived its call'
        assert not Path(argv[argv.index('-i')+1]).exists(), 'native secret file survived child teardown'
        port=int(argv[argv.index('-L')+1].split(':')[1])
        with socket.socket() as check:
            assert check.connect_ex(('127.0.0.1',port))!=0, 'native tunnel listener survived teardown'


@pytest.mark.postgres
def test_sql_ssh_native_wrong_host_key_never_authenticates_or_queries(sql_database,ssh_server):
    tunnel, route, secret, destination = ssh_server.connection(sql_database.binding.destination)
    driver=sql.PostgresDriver(dev=True,ssh_tunnel=tunnel)
    async def scenario():
        with pytest.raises(sql.SqlRefused,match='database_unavailable'):
            await driver.probe(destination,sql_database.credential,
                _ssh=(replace(route,host_key=host_key()),secret))
    run_async(scenario())


def test_sql_ssh_native_mysql_keeps_tls_caps_readonly_and_native_drain(mysql_server,ssh_server):
    case=mysql_server
    tunnel,route,secret,destination=ssh_server.connection(replace(case.destination,port=case.resource['port']))
    assert 'ssh_tunnel' in __import__('inspect').signature(sql.MySQLDriver).parameters, 'trusted MySQL SSH hook is missing'
    driver=sql.MySQLDriver(ca_file=case.resource['ca_file'],ssh_tunnel=tunnel)
    async def scenario():
        await driver.probe(destination,case.credential,_ssh=(route,secret))
        with pytest.raises(sql.SqlRefused,match='database_unavailable'):
            await driver.probe(replace(destination,host='wrong-tls-identity.example'),case.credential,_ssh=(route,secret))
        query=sql.NamedQuery('ssh_mysql_rows','SELECT tenant_id,total FROM orders',{},True,'tenant_id',2,2000)
        result=await driver.read(destination,case.credential,query,*query.bind({},'tenant-a'),_ssh=(route,secret))
        assert result.ok and result.capped and tuple(row['total'] for row in result.rows)==(10,20)
        slow=sql.NamedQuery('ssh_mysql_slow','SELECT SLEEP(5) AS waited',{},False,None,1,2000)
        with pytest.raises(sql.SqlRefused,match='query_cancelled'):
            await driver.read(destination,case.credential,slow,*slow.bind({},'tenant-a'),_ssh=(route,secret))
        case.admin(f"GRANT INSERT ON {case.database}.* TO '{case.user}'@'%';")
        with pytest.raises(sql.SqlRefused,match='credential_not_readonly'):
            await driver.probe(destination,case.credential,_ssh=(route,secret))
    run_async(scenario())


@pytest.mark.postgres
def test_sql_ssh_native_repeated_cancel_retains_companion_until_exact_child_reaped(api_db,sql_database,ssh_server,tmp_path,monkeypatch):
    from agentogami.adapters.sql import ssh as native
    tunnel,route,ssh_secret,destination=ssh_server.connection(sql_database.binding.destination)
    root=credential_root(tmp_path)
    reap_entered,release_reap=threading.Event(),threading.Event()
    children=[]
    popen=native._spawn_owned
    def observed(argv,**kwargs):
        child=popen(argv,**kwargs)
        if argv[0]==str(tunnel.executable):
            wait=child.wait
            def held(*args,**kwargs):
                reap_entered.set()
                assert release_reap.wait(5), 'test must release native reaper'
                return wait(*args,**kwargs)
            child.wait=held
            children.append(child)
        return child
    monkeypatch.setattr(native,'_spawn_owned',observed)
    async def scenario():
        async with credential_api(api_db,tmp_path,root) as (client,app,host,model):
            service=app.state.credentials
            actor=(await service._authority.current(host.settings.client_id,'t1','u1')).principal
            selected=replace(destination,host='db.private.example')
            metadata=asdict(selected)
            metadata['ssh']={**asdict(route),'credential':route.credential.secret}
            assert (await client.put('/api/credentials/'+route.credential.secret,headers=ALICE,
                json={'kind':'ssh','value':ssh_secret.reveal(),'expected_revision':None})).status_code==204
            assert (await client.put('/api/credentials/native-db',headers=ALICE,
                json={'kind':'postgresql','value':sql_database.credential.reveal(),'expected_revision':None,'destination':metadata})).status_code==204
            binding=sql.SqlBinding.from_metadata(actor.client_id,actor.tenant_id,actor.subject_id,SecretRef(secret='native-db'),'0',metadata)
            async def allowed(*args): return True
            query=sql.NamedQuery('ssh_cancel','SELECT pg_catalog.pg_sleep(5) AS waited',{},False,None,1,10000)
            helper=sql.SqlHelper(binding=binding,secrets=service._resolver(actor,'native-db',revision=0),
                driver=sql.PostgresDriver(dev=True,ssh_tunnel=tunnel),authorize_metadata=allowed,authorize_rows=allowed,queries=(query,))
            pending=asyncio.create_task(helper.read(actor,query.name,{}))
            deadline=asyncio.get_running_loop().time()+4
            try:
                while not sql_database.admin.execute("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE usename=%s AND state='active' AND query LIKE '%%pg_sleep(5)%%')",(sql_database.role,)).fetchone()[0]:
                    assert asyncio.get_running_loop().time()<deadline,'must reach actual native query'
                    await asyncio.sleep(.005)
                pending.cancel()
                while not reap_entered.is_set():
                    assert asyncio.get_running_loop().time()<deadline
                    await asyncio.sleep(.005)
                pending.cancel()
                rotation=asyncio.create_task(client.put('/api/credentials/'+route.credential.secret,headers=ALICE,
                    json={'kind':'ssh','value':ssh_secret.reveal(),'expected_revision':0}))
                await asyncio.wait({rotation},timeout=.1)
                assert not pending.done() and not rotation.done(), 'repeated cancellation released SSH custody before child reaping'
            finally:
                release_reap.set()
                if not pending.done(): pending.cancel()
                await asyncio.gather(pending,return_exceptions=True)
            assert (await rotation).status_code==204
            assert children and all(child.poll() is not None for child in children)
            assert model.requests==[]
    on_the_host(root,scenario())


@pytest.mark.postgres
def test_sql_ssh_native_private_files_support_windows_paths_with_spaces(sql_database,ssh_server,tmp_path,monkeypatch):
    from agentogami.adapters.sql import ssh as native
    directory=tmp_path/'private path with spaces'
    directory.mkdir()
    monkeypatch.setattr(native.tempfile,'tempdir',str(directory))
    tunnel,route,secret,destination=ssh_server.connection(sql_database.binding.destination)
    run_async(sql.PostgresDriver(dev=True,ssh_tunnel=tunnel).probe(
        destination,sql_database.credential,_ssh=(route,secret)))
    assert list(directory.iterdir())==[], 'secret directory survived the tunneled call'


@pytest.mark.parametrize('phase', ['guard_start','empty','files','spawn','ready'])
def test_sql_ssh_owned_host_death_kills_authenticated_child_and_recovers_private_files(ssh_server,tmp_path,phase):
    """Real owned helper host is killed; the shared sshd is never changed."""
    tunnel, route, secret = ssh_server
    receipt = tmp_path / 'ready.json'
    script = '''import asyncio,json,pathlib,sys
sys.path.insert(0,str(pathlib.Path.cwd()))
import agentogami
assert pathlib.Path(agentogami.__file__).resolve().parent == pathlib.Path.cwd()/'agentogami'
from agentogami.adapters.sql import ssh,SqlSshRoute
from agentogami.contracts import Secret,SecretRef
from agentogami.testing.db import run_async
data=json.loads(sys.stdin.readline())
route=data['route']; route['credential']=SecretRef(secret=route['credential'])
original=ssh._listener_owned
owner=[]
def observed(port,pid):
    result=original(port,pid)
    if result: owner[:]=[port,pid]
    return result
ssh._listener_owned=observed
original_private=ssh._private_directory
private=[]
def stopped(pid=None,port=None):
    pathlib.Path(data['receipt']).write_text(json.dumps({'port':port,'pid':pid,'directory':private[0]}))
    import threading
    threading.Event().wait()
def directory(path):
    private[:]=[str(path)]
    if data['phase']=='empty': stopped()
    return original_private(path)
ssh._private_directory=directory
if data['phase']=='guard_start':
    original_guard=ssh._start_guard
    def before_guard(path,guardians):
        private[:]=[str(path)]
        stopped()
    ssh._start_guard=before_guard
if data['phase'] in ('files','spawn'):
    original_spawn=ssh._spawn_owned
    def spawn(argv,**kwargs):
        if data['phase']=='files': stopped()
        child=original_spawn(argv,**kwargs)
        stopped(child.pid,int(argv[argv.index('-L')+1].split(':')[1]))
    ssh._spawn_owned=spawn
async def main():
    tunnel=ssh.TrustedSshTunnel(executable=data['executable'],sha256=data['sha256'],dev=True)
    async with tunnel.open(SqlSshRoute(**route),5432,Secret(data['secret'])):
        pathlib.Path(data['receipt']).write_text(json.dumps({'port':owner[0],'pid':owner[1],'directory':private[0]}))
        await asyncio.Event().wait()
run_async(main())
'''
    data = {'route':{**asdict(route),'credential':route.credential.secret},
        'secret':secret.reveal(),'executable':str(tunnel.executable),'sha256':tunnel.sha256,
        'receipt':str(receipt),'phase':phase}
    host = subprocess.Popen([sys.executable,'-B','-c',script],stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,text=True)
    handle, child = None, None
    try:
        host.stdin.write(json.dumps(data)+'\n'); host.stdin.flush()
        deadline=time.monotonic()+10
        while not receipt.exists():
            assert host.poll() is None and time.monotonic()<deadline, 'owned helper must authenticate before hostkill'
            time.sleep(.01)
        child=json.loads(receipt.read_text())
        if os.name=='nt' and child['pid'] is not None:
            import _winapi
            handle=_winapi.OpenProcess(0x100001,False,child['pid'])
        host.kill(); host.wait(timeout=5)
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            alive=False
            if child['port'] is not None:
                with socket.socket() as check:
                    alive=check.connect_ex(('127.0.0.1',child['port']))==0
            if not alive and not Path(child['directory']).exists():
                break
            time.sleep(.01)
        assert not alive, 'authenticated SSH child/listener survived custody-owner death'
        if handle is not None:
            assert _winapi.WaitForSingleObject(handle,0)==0, 'exact SSH process survived custody-owner death'
        assert not Path(child['directory']).exists(), 'private key directory survived custody-owner death'
    finally:
        if host.poll() is None:
            host.kill(); host.wait(timeout=5)
        host.stdin.close()
        if handle is not None:
            import _winapi
            if _winapi.WaitForSingleObject(handle,0)==258:
                _winapi.TerminateProcess(handle,1)
                _winapi.WaitForSingleObject(handle,5000)
            _winapi.CloseHandle(handle)
        if child and Path(child['directory']).exists():
            for entry in Path(child['directory']).iterdir():
                entry.unlink()
            Path(child['directory']).rmdir()


def test_sql_ssh_linux_owned_host_death_and_launch_race(ssh_server,tmp_path):
    resource=json.loads(Path(os.environ['AGENTOGAMI_SSH_TEST_RESOURCE']).read_text())
    root=Path.cwd()
    cidfile=tmp_path/'linux-helper.cid'
    command=['docker','run','--detach','--pull','never','--read-only','--memory','128m','--cpus','0.5',
        '--pids-limit','48','--network','container:'+resource['container_id'],
        '--tmpfs','/tmp:rw,nosuid,size=16m','--cidfile',str(cidfile),
        '--mount','type=bind,source='+str(root/'agentogami/adapters/sql')+',target=/adapter,readonly',
        '--mount','type=bind,source='+str(root/'tests/adapters/ssh_linux_lifetime_probe.py')+',target=/probe.py,readonly',
        '--mount','type=bind,source='+os.environ['AGENTOGAMI_SSH_TEST_RESOURCE']+',target=/resource.json,readonly',
        '--mount','type=bind,source='+resource['client_file']+',target=/client,readonly',
        '--entrypoint','/usr/local/bin/python',resource['image_id'],'-I','-B','/probe.py']
    container=None
    try:
        container=subprocess.check_output(command,text=True,timeout=15).strip()
        result=subprocess.check_output(['docker','wait',container],text=True,timeout=35).strip()
        output=subprocess.check_output(['docker','logs',container],text=True,timeout=5)
        actual=json.loads(subprocess.check_output(['docker','inspect',container],text=True,timeout=5))[0]
        record={'container_id':container,'image_id':actual['Image'],'exit':result,'log':output,'command':command}
        (root/('.tmp-fix0458-linux-receipt-'+container[:12]+'.json')).write_text(json.dumps(record,indent=2))
        assert actual['Image']==resource['image_id']
        assert result=='0', output
        assert 'LINUX_HOSTKILL ready PASS' in output and 'LINUX_PARENT_RECHECK PASS' in output
    finally:
        if container is None and cidfile.exists(): container=cidfile.read_text().strip()
        if container:
            # Exact new owned helper only. Never the sshd/PG/MySQL fixtures.
            subprocess.run(['docker','rm','--force',container],check=True,capture_output=True,timeout=10)
