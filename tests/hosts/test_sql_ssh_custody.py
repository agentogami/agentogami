"""SSH companion custody uses real policy/credential locks."""
import asyncio
import base64
from dataclasses import asdict,replace
import json

import pytest

from agentogami.adapters import sql
from agentogami.contracts import SecretRef
from test_sealed_credentials import credential_api, credential_root
from test_api import api_db, ALICE, OPS, on_the_host
from wiring_harness import edit_yaml

def host_key():
    return "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + b"x" * 32).decode()

pytestmark = pytest.mark.postgres


def test_sql_ssh_companion_is_locked_through_io_and_teardown(api_db, tmp_path):
    root = credential_root(tmp_path, staff=True)
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            tunnel = sql.SqlSshRoute(SecretRef(secret="a-ssh"), "0", "bastion.example.com", 22, host_key(), "10.1.2.3")
            destination = asdict(sql.SqlDestination("db.internal", 5432, "customer", "public"))
            destination["ssh"] = {**asdict(tunnel), "credential": tunnel.credential.secret}
            ssh_value = json.dumps({"user": "relay", "private_key": "synthetic-private-key"})
            await client.put("/api/credentials/a-ssh", headers=ALICE,
                json={"kind": "ssh", "value": ssh_value, "expected_revision": None})
            assert (await client.put("/api/credentials/z-db", headers=ALICE,
                json={"kind": "postgresql", "value": json.dumps({"user": "reader", "password": "synthetic-password"}),
                      "expected_revision": None, "destination": destination})).status_code == 204
            binding = sql.SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
                SecretRef(secret="z-db"), "0", destination)
            entered, release, ended = asyncio.Event(), asyncio.Event(), []
            class Driver:
                async def probe(self, destination, credential, *, _ssh=None):
                    assert _ssh is not None and _ssh[0] == tunnel
                    assert _ssh[1].reveal() == ssh_value
                    entered.set()
                    await release.wait()
                    ended.append(True)
            async def allowed(*args):
                return True
            helper = sql.SqlHelper(binding=binding, secrets=service._resolver(actor, "z-db", revision=0),
                driver=Driver(), authorize_metadata=allowed, authorize_rows=allowed)
            pending = asyncio.create_task(helper.probe(actor))
            try:
                done, _ = await asyncio.wait({pending}, timeout=.5)
                assert entered.is_set(), "SQL helper never admitted its bound companion secret"
                rotation = asyncio.create_task(client.put("/api/credentials/a-ssh", headers=ALICE,
                    json={"kind": "ssh", "value": ssh_value + "rotated", "expected_revision": 0}))
                await asyncio.wait({rotation}, timeout=.1)
                assert not rotation.done(), "SSH revision rotated while trusted I/O retained plaintext"
            finally:
                release.set()
            assert (await pending).ok and ended == [True]
            assert (await rotation).status_code == 204
            assert not (await helper.probe(actor)).ok, "stale SSH revision was released after rotation"
            assert model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize('companion', ['owned','foreign','wrong-kind','wrong-version'])
def test_sql_ssh_credential_card_probe_enforces_exact_companion(api_db,tmp_path,companion):
    root=credential_root(tmp_path, staff=True)
    def permissions(deploy):
        for token in deploy['identity']['tokens']:
            if token['user']=='u9':
                token['scopes'].append('credentials.write')
                token['client_staff']=True
    edit_yaml(root/'deploy/dev.yaml',permissions)
    async def scenario():
        async with credential_api(api_db,tmp_path,root) as (client,app,host,model):
            service=app.state.credentials
            tunnel=sql.SqlSshRoute(SecretRef(secret='ssh-card'),'1' if companion=='wrong-version' else '0',
                'bastion.example.com',22,host_key(),'10.1.2.3')
            destination=asdict(sql.SqlDestination('db.private.example',5432,'customer','public'))
            destination['ssh']={**asdict(tunnel),'credential':tunnel.credential.secret}
            ssh_value=json.dumps({'user':'relay','private_key':'synthetic-private-key'})
            response=await client.put('/api/credentials/ssh-card',headers=OPS if companion=='foreign' else ALICE,
                json={'kind':'http' if companion=='wrong-kind' else 'ssh','value':ssh_value,'expected_revision':None})
            assert response.status_code==204
            assert (await client.put('/api/credentials/db-card',headers=ALICE,
                json={'kind':'postgresql','value':'{"user":"reader","password":"synthetic-password"}',
                    'expected_revision':None,'destination':destination})).status_code==204
            calls=[]
            class Driver:
                async def probe(self,destination,credential,*,_ssh=None):
                    assert _ssh[0]==tunnel and _ssh[1].reveal()==ssh_value
                    calls.append(True)
            service._probe_driver=Driver()
            response=await client.post('/api/credentials/db-card/test',headers=ALICE)
            assert response.status_code==200
            assert response.json()['ok'] is (companion=='owned')
            assert calls==([True] if companion=='owned' else [])
            shown=response.text+json.dumps((await client.get('/api/credentials',headers=ALICE)).json())
            assert 'synthetic-private-key' not in shown and 'synthetic-password' not in shown
            assert model.requests==[]
    on_the_host(root,scenario())


def test_sql_ssh_probe_completion_rechecks_companion_after_custody_ends(api_db,tmp_path,monkeypatch):
    root=credential_root(tmp_path, staff=True)
    async def scenario():
        async with credential_api(api_db,tmp_path,root) as (client,app,host,model):
            tunnel=sql.SqlSshRoute(SecretRef(secret='ssh-complete'),'0','bastion.example.com',22,host_key(),'10.1.2.3')
            destination=asdict(sql.SqlDestination('db.private.example',5432,'customer','public'))
            destination['ssh']={**asdict(tunnel),'credential':tunnel.credential.secret}
            value=json.dumps({'user':'relay','private_key':'synthetic-private-key'})
            await client.put('/api/credentials/ssh-complete',headers=ALICE,
                json={'kind':'ssh','value':value,'expected_revision':None})
            await client.put('/api/credentials/db-complete',headers=ALICE,
                json={'kind':'postgresql','value':'{"user":"reader","password":"synthetic-password"}',
                    'expected_revision':None,'destination':destination})
            class Driver:
                async def probe(self,*args,**kwargs):
                    return
            app.state.credentials._probe_driver=Driver()
            captured,release=asyncio.Event(),asyncio.Event()
            original=sql.SqlHelper.probe
            async def pause(helper,actor):
                result=await original(helper,actor)
                assert result.ok
                captured.set()
                await release.wait()
                return result
            monkeypatch.setattr(sql.SqlHelper,'probe',pause)
            pending=asyncio.create_task(client.post('/api/credentials/db-complete/test',headers=ALICE))
            await asyncio.wait_for(captured.wait(),3)
            try:
                assert (await client.put('/api/credentials/ssh-complete',headers=ALICE,
                    json={'kind':'ssh','value':value,'expected_revision':0})).status_code==204
            finally:
                release.set()
            response=await pending
            assert response.json()=={'ok':False,'error':'credential_changed'}, 'rotated SSH companion preserved a stale successful DB verification'
            listed=(await client.get('/api/credentials',headers=ALICE)).json()['credentials']
            assert next(row for row in listed if row['ref']=='db-complete')['verified_read_only_at'] is None
    on_the_host(root,scenario())


def test_sql_ssh_sealed_binding_refuses_all_route_and_destination_substitutions(api_db,tmp_path):
    root=credential_root(tmp_path, staff=True)
    async def scenario():
        async with credential_api(api_db,tmp_path,root) as (client,app,host,model):
            service=app.state.credentials
            actor=(await service._authority.current(host.settings.client_id,'t1','u1')).principal
            tunnel=sql.SqlSshRoute(SecretRef(secret='ssh-exact'),'0','bastion.example.com',22,host_key(),'10.1.2.3')
            destination=asdict(sql.SqlDestination('db.private.example',5432,'customer','public'))
            destination['ssh']={**asdict(tunnel),'credential':tunnel.credential.secret}
            value=json.dumps({'user':'relay','private_key':'synthetic-private-key'})
            for ref,kind,secret,metadata in [('ssh-exact','ssh',value,None),
                    ('db-exact','postgresql','{"user":"reader","password":"synthetic-password"}',destination)]:
                assert (await client.put('/api/credentials/'+ref,headers=ALICE,json={
                    'kind':kind,'value':secret,'expected_revision':None,'destination':metadata})).status_code==204
            binding=sql.SqlBinding.from_metadata(actor.client_id,actor.tenant_id,actor.subject_id,
                SecretRef(secret='db-exact'),'0',destination)
            calls=[]
            class Driver:
                async def probe(self,*args,**kwargs): calls.append(True)
            async def allowed(*args): return True
            variants=[replace(binding,ssh=replace(tunnel,**changes)) for changes in (
                {'bastion_host':'other.example.com'},{'bastion_port':2222},{'target_ip':'10.1.2.4'},
                {'credential':SecretRef(secret='other-ref')},{'credential_version':'1'})]
            variants += [replace(binding,destination=replace(binding.destination,host='other.private.example')),
                         replace(binding,destination=replace(binding.destination,port=5433)),
                         replace(binding,credential_version='1')]
            for changed in variants:
                helper=sql.SqlHelper(binding=changed,secrets=service._resolver(actor,'db-exact',revision=0),
                    driver=Driver(),authorize_metadata=allowed,authorize_rows=allowed)
                assert not (await helper.probe(actor)).ok
            assert calls==[], 'a substituted approved route reached trusted I/O'
    on_the_host(root,scenario())


def test_sql_ssh_card_refuses_its_own_ref_as_companion_before_storage(api_db,tmp_path):
    root=credential_root(tmp_path, staff=True)
    async def scenario():
        async with credential_api(api_db,tmp_path,root) as (client,app,host,model):
            tunnel=sql.SqlSshRoute(SecretRef(secret='self-ref'),'0','bastion.example.com',22,host_key(),'10.1.2.3')
            destination=asdict(sql.SqlDestination('db.private.example',5432,'customer','public'))
            destination['ssh']={**asdict(tunnel),'credential':'self-ref'}
            response=await client.put('/api/credentials/self-ref',headers=ALICE,json={
                'kind':'postgresql','value':'{"user":"reader","password":"synthetic-password"}',
                'expected_revision':None,'destination':destination})
            assert response.status_code==422, 'credential card stored an impossible self-companion route'
            assert (await client.get('/api/credentials',headers=ALICE)).json()['credentials']==[]
    on_the_host(root,scenario())


def test_sql_ssh_rechecks_current_policy_after_external_key_wait(api_db,tmp_path,monkeypatch):
    from agentogami.contracts import PolicySpec
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.revisions import record_revision
    root=credential_root(tmp_path, staff=True)
    async def scenario():
        async with credential_api(api_db,tmp_path,root) as (client,app,host,model):
            service=app.state.credentials
            actor=(await service._authority.current(host.settings.client_id,'t1','u1')).principal
            tunnel=sql.SqlSshRoute(SecretRef(secret='ssh-policy'),'0','bastion.example.com',22,host_key(),'10.1.2.3')
            destination=asdict(sql.SqlDestination('db.private.example',5432,'customer','public'))
            destination['ssh']={**asdict(tunnel),'credential':tunnel.credential.secret}
            await client.put('/api/credentials/ssh-policy',headers=ALICE,json={
                'kind':'ssh','value':'{"user":"relay","private_key":"synthetic-key"}','expected_revision':None})
            await client.put('/api/credentials/db-policy',headers=ALICE,json={
                'kind':'postgresql','value':'{"user":"reader","password":"synthetic-password"}',
                'expected_revision':None,'destination':destination})
            binding=sql.SqlBinding.from_metadata(actor.client_id,actor.tenant_id,actor.subject_id,
                SecretRef(secret='db-policy'),'0',destination)
            entered,release=asyncio.Event(),asyncio.Event()
            original=host.secrets.resolve
            async def key(ref):
                value=await original(ref)
                entered.set()
                await release.wait()
                return value
            monkeypatch.setattr(host.secrets,'resolve',key)
            calls=[]
            class Driver:
                async def probe(self,*args,**kwargs): calls.append(True)
            async def allowed(*args): return True
            helper=sql.SqlHelper(binding=binding,secrets=service._resolver(actor,'db-policy',revision=0),
                driver=Driver(),authorize_metadata=allowed,authorize_rows=allowed)
            pending=asyncio.create_task(helper.probe(actor))
            await asyncio.wait_for(entered.wait(),3)
            try:
                async with host.units(scope_of(actor)) as uow:
                    await record_revision(uow,actor.client_id,PolicySpec(roles={'no_credential_role':[]}),
                        author='ssh-policy-test',effective_at=service._kernel.clock())
            finally:
                release.set()
            assert not (await pending).ok and calls==[], 'current policy revocation released a companion credential'
    on_the_host(root,scenario())
