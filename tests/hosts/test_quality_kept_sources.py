"""04.96: genuine taskless kept READ completion survives a fresh composition."""
from contextlib import asynccontextmanager
import asyncio
from dataclasses import asdict, replace
import json

import httpx
import pytest
from psycopg import sql as pgsql
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values
from test_credential_introspection import sql_database
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import NamedQuery, PostgresDriver, SqlBinding
from agentogami.capabilities.quality import tables as quality
from agentogami.contracts import GuardViolation, Principal, PrincipalKind, SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


def kept_source_setup(db, case, tmp, monkeypatch, *, cap=2, quality_enabled=True, requester='u1'):
    root = credential_root(tmp)
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].extend(
        ['tools.read', 'workspace.propose']) for token in raw['identity']['tokens'] if token['user'] in {'u1','u2'}])
    settings = settings_for(db, tmp, root)
    actor = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        kind=PrincipalKind.USER, scopes=frozenset({'tools.read', 'credentials.write', 'workspace.propose'}))
    products = ProductServices(tmp / 'workspaces')
    wid = products.create(actor)
    binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret='orders'),
        '0', case.binding.destination)
    query = NamedQuery('orders', f'SELECT tenant_id,total FROM {binding.destination.schema}.orders WHERE total>=%(minimum)s',
        {'minimum': int}, True, 'tenant_id', cap, 5000)
    record = stage_kept_query(products, actor, wid, root, binding, query, version=1)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules':[record['module']]}))
    if quality_enabled:
        edit_yaml(root/'agent.yaml',lambda raw:raw.update(profile='act',audience='internal',
            capabilities={'quality':{'idempotency_window_s':300.0}}))
        # Every quality tool that asks has a reviewer rule (internal audience).
        edit_yaml(root/'agent.yaml',lambda raw:raw.setdefault('policy',{}).setdefault('approvals',{}).update(
            {name: {'reviewers': {'role': 'supervisor'}} for name in (
            'approve_quality_set', 'approve_quality_fixture', 'transition_quality_case', 'publish_quality_change', 'eval_run', 'run_agent_test')}))
    if requester!='u1':
        wid=products.create(actor.model_copy(update={'subject_id':requester,
            'scopes':frozenset({'tools.read','workspace.propose'})}))
    case.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'").format(
        pgsql.Identifier(binding.destination.schema)))
    class Calls(list):
        errors = ()
    calls = Calls()
    from agentogami.hosts.quality_kept_sources import QualityKeptSources
    original_sources=QualityKeptSources.read_captures
    async def observed_sources(*args,**kwargs):
        try:
            return await original_sources(*args,**kwargs)
        except BaseException as error:
            import traceback
            calls.errors=(*calls.errors,(type(error).__name__,str(error),
                [(frame.filename,frame.lineno) for frame in traceback.extract_tb(error.__traceback__)]))
            raise
    monkeypatch.setattr(QualityKeptSources,'read_captures',observed_sources)
    class LocalDriver(PostgresDriver):
        def __init__(self):
            super().__init__(dev=True)
        async def read(self, *args, **kwargs):
            calls.append(True)
            return await super().read(*args, **kwargs)
    from agentogami.hosts import kept_query_reads
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', LocalDriver)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF):KEY})
    @asynccontextmanager
    async def serve(model, *, client_id=None, sql_exploration=False):
        selected=settings if client_id is None else replace(settings,client_id=client_id)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(selected, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products,
                    _sql_exploration=sql_exploration) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://kept.test') as api:
                    yield api, kernel
    return root, actor, wid, binding, record, products, calls, serve


async def kept_turn(api, kernel, wid, key, *, headers=ALICE):
    session='ordinary-kept' if wid is None else 'brain:'+wid
    response = await api.post(f'/api/sessions/{session}/runs', headers=headers,
        json={'input':'Read the sample', 'request_key':key, 'mode':'work'})
    assert response.status_code==202, response.text
    [lease] = await kernel.runtime._claim_for_worker('quality-kept', 1)
    await kernel.runtime.execute(lease)
    return lease


def kept_result(model):
    blocks = [block for message in json.loads(model.requests[-1].body)['messages']
        for block in message.get('content',[]) if isinstance(block,dict) and block.get('type')=='tool_result']
    content = blocks[-1]['content'][0]['text']
    return json.loads(next(line for line in content.splitlines() if line.startswith('{')))


@pytest.mark.postgres
@pytest.mark.parametrize('requester',['u1','u2'])
def test_quality_kept_read_capture_is_taskless_and_generates_after_reload(api_db, sql_database, tmp_path, monkeypatch,requester):
    root, actor, wid, binding, record, products, calls, serve = kept_source_setup(api_db,sql_database,tmp_path,monkeypatch,requester=requester)
    headers=ALICE if requester=='u1' else BOB
    read = CensusTransport('anthropic',[ToolCall('orders',{'minimum':10}),Text('Read')])
    async def scenario():
        async with serve(read) as (api,kernel):
            response = await api.put('/api/credentials/orders',headers=ALICE,json={
                'value':sql_database.credential.reveal(),'kind':'postgresql','expected_revision':None,
                'destination':asdict(binding.destination)})
            assert response.status_code==204,response.text
            lease = await kept_turn(api,kernel,wid,'kept-read',headers=headers)
            result = kept_result(read)
            assert result['ok'],result
            assert 'quality_source' in result,'successful packaged kept READ has no authentic source capture'
            async with kernel.host.engine.connect() as conn:
                [capture] = (await conn.execute(select(quality.source_captures).where(
                    quality.source_captures.c.workspace_id==wid))).mappings().all()
                assert not (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==lease.run_id))).all()
            assert capture['metadata']['producer']=='kept_query'
            assert capture['metadata']['spec_ref']==kernel.spec_ref.model_dump(mode='json')
            assert 'task_id' not in capture['metadata']
            assert capture['payload']['rows']==[{'tenant_id':'t1','total':10},{'tenant_id':'t1','total':20}]
            source = result['quality_source']
        # Reopen the exact pinned session spec; no live source closure survives.
        propose = CensusTransport('anthropic',[ToolCall('propose_cases',{
            'workspace_id':wid,'draft_id':'kept-sample','expected_revision':None,
            'sources':[source],'tiles':['orders']}),Text('Drafted')])
        async with serve(propose) as (api,kernel):
            assert 'tasks' not in kernel.spec.capabilities and 'exec' not in kernel.spec.capabilities
            await kept_turn(api,kernel,wid,'kept-propose',headers=headers)
            async with kernel.host.engine.connect() as conn:
                rows = (await conn.execute(select(quality.drafts).where(quality.drafts.c.workspace_id==wid))).mappings().all()
                assert rows, calls.errors
                [draft] = rows
                assert not (await conn.execute(select(quality.versions).where(quality.versions.c.workspace_id==wid))).all()
            [real] = [case for case in draft['payload']['cases'] if case['source']=='real_data']
            assert real['expected']=={'answer':'2'} and draft['state']=='draft'
            assert json.loads(real['provenance'])['source_sha256']==source['sha256']
            assert calls==[True], 'generation dispatched another source request'
    on_the_host(root,scenario())


async def captured_source(api,kernel,wid,binding,case,read):
    response=await api.put('/api/credentials/orders',headers=ALICE,json={
        'value':case.credential.reveal(),'kind':'postgresql','expected_revision':None,
        'destination':asdict(binding.destination)})
    assert response.status_code==204,response.text
    await kept_turn(api,kernel,wid,'source-read')
    result=kept_result(read)
    assert result['ok'],result
    return result['quality_source']


@pytest.mark.postgres
@pytest.mark.parametrize('change',['requester','owner','revision','destination','payload',
    'prepared','declaration','spec_ref','workspace','late-requester','credential-lock','escaped','destination-malformed'])
def test_quality_kept_source_revalidates_current_custody_and_exact_origin(api_db,sql_database,tmp_path,monkeypatch,change):
    from agentogami.capabilities.quality.models import digest
    from agentogami.hosts.credential_schema import sealed
    from agentogami.hosts.quality_kept_sources import QualityKeptSources
    from agentogami.kernel.state.namespaces import _NamespaceTransaction
    root,actor,wid,binding,record,products,calls,serve=kept_source_setup(api_db,sql_database,tmp_path,monkeypatch)
    read=CensusTransport('anthropic',[ToolCall('orders',{'minimum':10}),Text('Read')])
    state,observed,revoked={},{},set()
    original_insert=_NamespaceTransaction.insert
    async def at_cas(tx,alias,value):
        if alias=='drafts' and value.get('draft_id')=='guarded':
            state['cas']=True
            if change=='credential-lock':
                with pytest.raises(DBAPIError) as denied:
                    async with state['kernel'].host.engine.begin() as conn:
                        await conn.execute(select(sealed).where(sealed.c.client_id==actor.client_id,
                            sealed.c.ref=='orders').with_for_update(nowait=True))
                assert denied.value.orig.sqlstate=='55P03'
                observed['locked']=True
        return await original_insert(tx,alias,value)
    monkeypatch.setattr(_NamespaceTransaction,'insert',at_cas)
    owned=products.owned
    def final_owner(*args):
        result=owned(*args)
        if state.get('cas') and change=='late-requester':
            revoked.add('tools.read')
        return result
    monkeypatch.setattr(products,'owned',final_owner)
    original_read=QualityKeptSources.read_captures
    async def escaped(reader,*args):
        if change=='escaped' and not observed:
            with pytest.raises(GuardViolation):
                await asyncio.create_task(original_read(reader,*args))
            observed['escaped']=True
        return await original_read(reader,*args)
    monkeypatch.setattr(QualityKeptSources,'read_captures',escaped)
    async def scenario():
        nonlocal wid
        async with serve(read) as (api,kernel):
            source=await captured_source(api,kernel,wid,binding,sql_database,read)
            async with kernel.host.engine.begin() as conn:
                if change in {'revision','destination','destination-malformed'}:
                    values={'revision':1} if change=='revision' else {'destination':{
                        **asdict(binding.destination),'database':(
                            'different_database' if change=='destination' else 'not a fixed identifier')}}
                    await conn.execute(update(sealed).where(sealed.c.client_id==actor.client_id,
                        sealed.c.ref=='orders').values(**values))
                if change in {'payload','prepared','declaration','spec_ref'}:
                    row=dict((await conn.execute(select(quality.source_captures).where(
                        quality.source_captures.c.capture_id==source['source_id']))).mappings().one())
                    if change=='payload':
                        row['payload']={**row['payload'],'rows':[{'total':666}]}
                    elif change=='prepared':
                        row['metadata']['prepared']['args']['minimum']=999
                    elif change=='declaration':
                        row['metadata']['declaration']['declaration']['query']['sql']='SELECT 666'
                    else:
                        row['metadata']['spec_ref']['version']='invented-version'
                    # Even a self-hashed fabricated declaration/prepared request
                    # cannot replace the independently revalidated package/run.
                    sha=digest({'kind':'sql','metadata':row['metadata'],'payload':row['payload']})
                    values={'metadata':row['metadata'],'payload':row['payload']}
                    if change!='payload':
                        values['sha256']=sha
                        source['sha256']=sha
                    await conn.execute(update(quality.source_captures).where(
                        quality.source_captures.c.capture_id==source['source_id']).values(**values))
        if change=='workspace':
            wid=products.create(actor)
        propose=CensusTransport('anthropic',[ToolCall('propose_cases',{'workspace_id':wid,
            'draft_id':'guarded','expected_revision':None,'sources':[source],'tiles':['orders']}),Text('Drafted')])
        async with serve(propose) as (api,kernel):
            state['kernel']=kernel
            authority=kernel.composer._authority
            current=authority.current
            if change in {'requester','owner'}:
                revoked.add('tools.read' if change=='requester' else 'credentials.write')
            async def changed(*args):
                value=await current(*args)
                if value is not None:
                    value=replace(value,principal=value.principal.model_copy(update={
                        'scopes':value.principal.scopes-revoked}))
                return value
            monkeypatch.setattr(authority,'current',changed)
            if change in {'credential-lock','escaped'}:
                await kept_turn(api,kernel,wid,'guarded-propose')
                assert observed
            elif change in {'requester','owner','late-requester'}:
                # These existing authority refusals are handled by runtime.
                # Assert their actual guard and durable outcome below.
                await kept_turn(api,kernel,wid,'guarded-propose')
                assert {error[0] for error in calls.errors} & {'PolicyRefusal','NotFound'},calls.errors
            else:
                # A changed or malformed stored destination is a guard, never an
                # ordinary tool error the runtime could turn into a retry.
                with pytest.raises((GuardViolation,) if change.startswith('destination') else
                        (GuardViolation,ValueError,KeyError)):
                    await kept_turn(api,kernel,wid,'guarded-propose')
            async with kernel.host.engine.connect() as conn:
                rows=(await conn.execute(select(quality.drafts).where(quality.drafts.c.workspace_id==wid))).all()
                [operation]=(await conn.execute(select(tables.operations).where(
                    tables.operations.c.client_id==actor.client_id,tables.operations.c.tool=='propose_cases',
                    tables.operations.c.args['draft_id'].astext=='guarded'))).mappings().all()
            assert bool(rows)==(change in {'credential-lock','escaped'}), 'invalid source produced a quality draft'
            assert operation['status']==('succeeded' if rows else 'unknown')
            assert calls==[True]
    on_the_host(root,scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('outcome',['customer','ordinary','large','bytes','failed','secret','rollback','late-revoke'])
def test_quality_kept_completion_only_advertises_committed_safe_samples(api_db,sql_database,tmp_path,monkeypatch,outcome):
    from agentogami.adapters.sql import SqlResult
    from agentogami.hosts import kept_query_reads
    from agentogami.hosts.quality_source_captures import QualitySourceCaptures
    root,actor,wid,binding,record,products,calls,serve=kept_source_setup(api_db,sql_database,tmp_path,monkeypatch,
        cap=201 if outcome=='large' else 2)
    driver=kept_query_reads.PostgresDriver
    class ResultDriver(driver):
        async def read(self,*args,**kwargs):
            result=await super().read(*args,**kwargs)
            if outcome=='failed':
                return SqlResult(False,'query_refused')
            if outcome=='secret':
                return SqlResult(True,rows=({'value':sql_database.credential.reveal()},))
            if outcome=='bytes':
                return SqlResult(True,rows=({'value':'\u4e00'*750000},))
            return result
    monkeypatch.setattr(kept_query_reads,'PostgresDriver',ResultDriver)
    helper_read=kept_query_reads.SqlHelper._read
    native=[]
    async def observed_read(*args,**kwargs):
        result=await helper_read(*args,**kwargs)
        native.append(result)
        return result
    monkeypatch.setattr(kept_query_reads.SqlHelper,'_read',observed_read)
    record_capture=QualitySourceCaptures.record
    state={}
    async def completed(service,uow,*args,**kwargs):
        pin=await record_capture(service,uow,*args,**kwargs)
        if outcome=='rollback':
            async def fail():
                raise GuardViolation('injected capture commit refusal')
            uow.before_commit(fail)
        if outcome=='late-revoke':
            state['captured']=True
        return pin
    monkeypatch.setattr(QualitySourceCaptures,'record',completed)
    owned=products.owned
    def owner_wait(*args):
        value=owned(*args)
        if state.get('captured'):
            state['revoked']=True
        return value
    monkeypatch.setattr(products,'owned',owner_wait)
    read=CensusTransport('anthropic',[ToolCall('orders',{'minimum':10}),Text('Read')])
    async def scenario():
        async with serve(read) as (api,kernel):
            authority=kernel.composer._authority
            current=authority.current
            async def after_owner(*args):
                value=await current(*args)
                if value is not None and state.get('revoked'):
                    value=replace(value,principal=value.principal.model_copy(update={
                        'scopes':value.principal.scopes-{'tools.read'}}))
                return value
            monkeypatch.setattr(authority,'current',after_owner)
            response=await api.put('/api/credentials/orders',headers=ALICE,json={
                'value':sql_database.credential.reveal(),'kind':'postgresql','expected_revision':None,
                'destination':asdict(binding.destination)})
            assert response.status_code==204,response.text
            await kept_turn(api,kernel,None if outcome=='ordinary' else wid,'kept-completion')
            result=kept_result(read) if outcome!='bytes' else {'ok':native[0].ok}
            assert result['ok']==(outcome in {'customer','ordinary','large','bytes'}),result
            if outcome=='bytes':
                assert native[0].rows==({'value':'\u4e00'*750000},)
            async with kernel.host.engine.connect() as conn:
                rows=(await conn.execute(select(quality.source_captures).where(
                    quality.source_captures.c.workspace_id==wid))).mappings().all()
            assert len(rows)==(1 if outcome=='customer' else 0)
            assert ('quality_source' in result)==(outcome=='customer'), 'uncommitted/unsafe sample escaped'
            # the sample's mark is a tool-result field; tool descriptions may name it (propose_cases)
            assert 'quality_source' not in model_results(read) if outcome=='bytes' else True
            assert sql_database.credential.reveal() not in model_body(read)
            assert KEY not in model_body(read)
    on_the_host(root,scenario())


def model_body(model):
    return '\n'.join(request.body.decode() for request in model.requests)


def model_results(model):
    """Every tool result the model was shown, as text (the request bodies' tool_result blocks)."""
    return '\n'.join(json.dumps(block) for request in model.requests for message in json.loads(request.body)['messages']
                     for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result')


@pytest.mark.postgres
@pytest.mark.parametrize('foreign',['subject','tenant','client'])
def test_quality_kept_capture_cannot_cross_requester_tenant_or_client(api_db,sql_database,tmp_path,monkeypatch,foreign):
    from test_api import CAROL
    root,actor,wid,binding,record,products,calls,serve=kept_source_setup(api_db,sql_database,tmp_path,monkeypatch)
    read=CensusTransport('anthropic',[ToolCall('orders',{'minimum':10}),Text('Read')])
    async def scenario():
        async with serve(read) as (api,kernel):
            source=await captured_source(api,kernel,wid,binding,sql_database,read)
        foreign_actor=actor.model_copy(update=({'subject_id':'u2'} if foreign=='subject' else
            {'tenant_id':'t2'} if foreign=='tenant' else {'client_id':'foreign-client'}))
        other=products.create(foreign_actor)
        if foreign=='client':
            edit_yaml(root/'agent.yaml',lambda raw:raw.update(tools={'modules':[]}))
        proposed=CensusTransport('anthropic',[ToolCall('propose_cases',{'workspace_id':other,
            'draft_id':'foreign','expected_revision':None,'sources':[source],'tiles':['orders']}),Text('Drafted')])
        async with serve(proposed,client_id=foreign_actor.client_id) as (api,kernel):
            # A foreign client's composition has no kept/SQL reader at all, so it is refused before
            # any capture lookup; subject and tenant reach the scoped lookup and find no row.
            with pytest.raises(GuardViolation,match=('persisted trusted read proof' if foreign=='client'
                    else 'captured source is unavailable')):
                await kept_turn(api,kernel,other,'foreign-source',headers=(BOB if foreign=='subject' else
                    CAROL if foreign=='tenant' else ALICE))
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(quality.drafts).where(quality.drafts.c.workspace_id==other))).all()
            assert calls==[True]
    on_the_host(root,scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('quality_enabled',[True,False])
def test_sample_retention_is_gated_by_the_quality_capability(api_db,sql_database,tmp_path,monkeypatch,quality_enabled):
    """Task SQL exploration and kept reads of a non-quality spec never persist row samples."""
    root,actor,wid,binding,record,products,calls,serve=kept_source_setup(api_db,sql_database,tmp_path,monkeypatch,
        quality_enabled=quality_enabled)
    read=CensusTransport('anthropic',[ToolCall('orders',{'minimum':10}),Text('Read')])
    async def scenario():
        async with serve(read,sql_exploration=True) as (api,kernel):
            captures=kernel.composer._sql_tools._captures
            assert (captures is not None)==quality_enabled
            response=await api.put('/api/credentials/orders',headers=ALICE,json={
                'value':sql_database.credential.reveal(),'kind':'postgresql','expected_revision':None,
                'destination':asdict(binding.destination)})
            assert response.status_code==204,response.text
            await kept_turn(api,kernel,wid,'gated-read')
            result=kept_result(read)
            assert result['ok'],result
            assert ('quality_source' in result)==quality_enabled
            async with kernel.host.engine.connect() as conn:
                rows=(await conn.execute(select(quality.source_captures).where(
                    quality.source_captures.c.workspace_id==wid))).all()
            assert len(rows)==(1 if quality_enabled else 0)
    on_the_host(root,scenario())


def _malformed_destination_rows():
    import base64
    from agentogami.adapters.sql import SqlDestination, SqlSshRoute
    key = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + b'x' * 32).decode()
    destination = SqlDestination('127.0.0.1', 5432, 'orders_db', 'public')
    binding = SqlBinding('c', 't', 'u', SecretRef(secret='db'), '0', destination,
        SqlSshRoute(SecretRef(secret='ssh'), '0', 'bastion.test', 22, key, '10.1.2.3'))
    root = {'ref': 'db', 'revision': 0, 'kind': 'postgresql', 'owner_subject_id': 'u',
        'destination': {**asdict(destination), 'database': 'not a fixed identifier'}}
    companion = {'ref': 'ssh', 'revision': 0, 'kind': 'ssh', 'owner_subject_id': 'u', 'destination': None}
    return binding, root, companion


def test_malformed_stored_destination_is_a_changed_binding_on_the_ssh_and_task_paths(monkeypatch):
    """ValueError from a corrupt stored destination must be a refusal result, not a raw error."""
    from types import SimpleNamespace
    from agentogami.hosts import credential_sql
    from agentogami.hosts.sql_tools import _BoundSqlTools
    binding, root, companion = _malformed_destination_rows()
    actor = Principal(client_id='c', tenant_id='t', subject_id='u', kind=PrincipalKind.USER, scopes=frozenset())
    async def owned(uow, ref, owner, lock=False):
        return {'db': root, 'ssh': companion}[ref]
    monkeypatch.setattr(credential_sql.rows, 'owned', owned)
    class Service:
        async def _authorize(self, uow, owner):
            return None
    _, matches = asyncio.run(credential_sql.locked_sql_rows(Service(), None, actor, binding))
    assert matches is False
    assert _BoundSqlTools._matches(SimpleNamespace(), root, actor, binding) is False
