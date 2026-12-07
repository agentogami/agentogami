"""04.96: actual dispatched SQL completion, durable sample, later native draft."""
import json
from types import MappingProxyType

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.exc import DBAPIError

import test_sql_tool_bridge as bridge
from test_sql_tool_bridge import sql_database, rpc_rows, stdout
from test_task_mutations import mutate
from agentogami.capabilities.quality import tables as quality_tables
from agentogami.contracts import AgentSpec, GuardViolation
from agentogami.kernel.compose import Composer


def source_rig(db,monkeypatch,tmp_path,case,*,driver=None,declarations=None,workspace=True,exploration=False):
    from agentogami.adapters.sql import SqlHelper
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.quality import QualityHost
    from agentogami.hosts.quality_generation import QualityGeneration
    from agentogami.hosts.quality_source_captures import QualitySourceCaptures
    from agentogami.hosts.quality_schema import quality_tables as registered_tables
    from agentogami.hosts.sql_tools import SqlTools
    from agentogami.kernel.events.registry import WorkspaceAttribution
    from agentogami.kernel.runtime import Runtime
    products=ProductServices(tmp_path/'products')
    captures=QualitySourceCaptures(products)
    completion_errors=[]
    completed=SqlHelper._finished
    async def observed_completion(self,*args):
        capture=self._completed
        async def observe(result,query,safe_metadata):
            def metadata(value,**options):
                safe=safe_metadata(value,**options)
                def changed(left,right,path=()):
                    if isinstance(left,dict):
                        return [p for key in left for p in changed(left[key],right[key],(*path,key))]
                    if isinstance(left,(list,tuple)):
                        return [p for i,item in enumerate(left) for p in changed(item,right[i],(*path,i))]
                    return [path] if left!=right else []
                paths=changed(value,safe)
                if paths:
                    completion_errors.append(('metadata_paths',paths))
                return safe
            return await capture(result,query,metadata)
        if capture is not None:
            self._completed=observe
        try:
            return await completed(self,*args)
        except Exception as exc:
            import traceback
            completion_errors.append((type(exc).__name__,str(exc) if isinstance(exc,GuardViolation) else '',
                [(frame.filename,frame.lineno,frame.name) for frame in traceback.extract_tb(exc.__traceback__)]))
            raise
        finally:
            self._completed=capture
    monkeypatch.setattr(SqlHelper,'_finished',observed_completion)
    original=bridge.code_rig
    def configured(*args,**kwargs):
        rig,authority,task=original(*args,**kwargs)
        rig.scopes|={'workspace.propose'}
        rig.allowed_tools|={'propose_cases','stage_quality_set','approve_quality_set'}
        if exploration:
            rig.allowed_tools|={'sql_explore'}
        raw=rig.agent.model_dump(mode='json')
        raw['capabilities']['quality']={'idempotency_window_s':600.0}
        # Every quality tool that asks has a reviewer rule that excludes the requester.
        raw['policy']['approvals'].update({name:{'reviewers':{'role':'supervisor','not_requester':True}} for name in
            ('approve_quality_set','approve_quality_fixture','transition_quality_case','publish_quality_change','eval_run','run_agent_test')})
        rig.agent=AgentSpec.model_validate(raw)
        rig.workspace_id=products.create(rig.principal())
        if workspace:
            rig.session_id='brain:'+rig.workspace_id
        old_start=Runtime._start_authenticated
        async def workspace_start(runtime,actor,session,*rest,**options):
            if workspace and actor.client_id==rig.client_id and session==rig.session_id:
                products.owned(actor,rig.workspace_id)
                options['_workspace']=WorkspaceAttribution(workspace_id=rig.workspace_id,
                    client_id=actor.client_id,tenant_id=actor.tenant_id,subject_id=actor.subject_id,kind=actor.kind.value)
                # Base admission skips the routed host's trusted registration (0027).
                from agentogami.testing.workspace_registration import register_fixture_workspace
                await register_fixture_workspace(runtime._units,actor,rig.workspace_id,workspace=options['_workspace'])
            return await old_start(runtime,actor,session,*rest,**options)
        monkeypatch.setattr(Runtime,'_start_authenticated',workspace_start)
        previous=Composer.__init__
        def wired(self,**options):
            previous(self,**options)
            self._quality=QualityHost(products,fence=options['fence'],authority=authority,
                clock=rig.clock,units=options['units'],generation=QualityGeneration(
                    units=options['units'],artifacts=options['artifacts']))
            self._capability_tables=MappingProxyType({**self._capability_tables,'quality':registered_tables()})
        monkeypatch.setattr(Composer,'__init__',wired)
        rig.products=products
        rig.capture_errors=completion_errors
        return rig,authority,task
    monkeypatch.setattr(bridge,'code_rig',configured)
    def factory(**options):
        if exploration:
            options['declarations']=()
        return SqlTools(**options,_captures=captures,exploration=exploration)
    monkeypatch.setattr(bridge,'SqlTools',factory)
    return bridge.bridge_rig(db,monkeypatch,tmp_path,case,driver=driver,declarations=declarations)


def captures_for(db,client):
    async def read(engine):
        async with engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(select(quality_tables.source_captures).where(
                quality_tables.source_captures.c.client_id==client))).mappings()]
    return db.run(read)


def proposal(rig,source):
    return {'workspace_id':rig.workspace_id,'draft_id':'sample','expected_revision':None,
        'sources':[source],'tiles':['orders']}


def draft_rows(db,rig):
    async def read(engine):
        async with engine.connect() as conn:
            return (await conn.execute(select(quality_tables.drafts).where(
                quality_tables.drafts.c.client_id==rig.client_id))).mappings().all()
    return db.run(read)


@pytest.mark.postgres
@pytest.mark.docker
def test_quality_actual_sql_capture_survives_reload_and_ignores_rpc_selfhash(runtime_db,sql_database,monkeypatch,tmp_path):
    assert hasattr(quality_tables,'source_captures'),'quality lacks authentic durable source completion storage'
    rig,authority,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database)
    run=bridge.sql_run(rig,task)
    assert "'total': 10" in stdout(runtime_db,run,rig.code_errors),rig.capture_errors
    [capture]=captures_for(runtime_db,rig.client_id)
    assert capture['metadata']['run_id']==run and capture['metadata']['task_id']==task['task_id']
    assert capture['metadata']['scope_operation']==task['execution_scope_operation']
    assert capture['payload']['rows']==[{'tenant_id':'t1','total':10,'label':'one'},
                                      {'tenant_id':'t1','total':20,'label':'two'}]
    assert capture['payload']['capped'] is True
    [rpc]=rpc_rows(runtime_db,run)
    assert rpc['result']['quality_source']=={'kind':'sql','source_id':capture['capture_id'],'sha256':capture['sha256']}
    async def forge(engine):
        from agentogami.capabilities.exec.rpc import rpc as journal
        from agentogami.capabilities.quality.models import digest
        forged={**rpc['result'],'rows':[{'total':666}]}
        async with engine.begin() as conn:
            await conn.execute(update(journal).where(journal.c.run_id==run).values(result=forged,result_hash=digest(forged)))
    runtime_db.run(forge)
    # mutate constructs a fresh host/composition. No live READ object or reply
    # is reused as authority, and no additional source request is allowed.
    proposed=mutate(rig,'propose_cases',{'workspace_id':rig.workspace_id,'draft_id':'sample',
        'expected_revision':None,'sources':[rpc['result']['quality_source']],'tiles':['orders']})
    [operation]=runtime_db.rows('operations','run_id=:r',{'r':proposed})
    assert operation['status']=='succeeded',rig.code_errors
    assert len(rig.sql_reads)==1,'draft generation performed another source READ'
    async def drafts(engine):
        async with engine.connect() as conn:
            return (await conn.execute(select(quality_tables.drafts).where(
                quality_tables.drafts.c.workspace_id==rig.workspace_id))).mappings().one()
    draft=runtime_db.run(drafts)
    [real]=[case for case in draft['payload']['cases'] if case['source']=='real_data']
    assert real['expected']=={'answer':'2'} and draft['state']=='draft' and draft['revision']==0
    assert json.loads(real['provenance'])['source_sha256']==capture['sha256']
    assert captures_for(runtime_db,rig.client_id)==[capture],'generation overwrote an immutable capture'


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('eligible',['ordinary_run','large_reviewed_query'])
def test_quality_capture_opt_in_preserves_unrelated_sql_reads(runtime_db,sql_database,monkeypatch,tmp_path,eligible):
    from dataclasses import replace
    def queries(binding,query):
        return ((binding,replace(query,row_cap=201)),)
    rig,_,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database,
        workspace=eligible!='ordinary_run',declarations=queries if eligible=='large_reviewed_query' else None)
    run=bridge.sql_run(rig,task)
    assert "'total': 10" in stdout(runtime_db,run,rig.code_errors),rig.capture_errors
    [request]=rpc_rows(runtime_db,run)
    assert request['result']['ok'] and 'quality_source' not in request['result']
    assert len(rig.sql_reads)==1 and captures_for(runtime_db,rig.client_id)==[]


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('revoke',['task_scope','credential_revision','source_permission','scope_approver','payload_pin','foreign_tenant','foreign_client'])
def test_quality_capture_consumption_requires_current_source_authority(runtime_db,sql_database,monkeypatch,tmp_path,revoke):
    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.credential_schema import sealed
    rig,authority,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database)
    captured_run=bridge.sql_run(rig,task)
    [rpc]=rpc_rows(runtime_db,captured_run)
    source=rpc['result']['quality_source']
    [capture]=captures_for(runtime_db,rig.client_id)
    async def revoke_row(engine):
        async with engine.begin() as conn:
            if revoke=='task_scope':
                snapshot={**task['scope_snapshot'],'allowed_tools':[name for name in task['scope_snapshot']['allowed_tools'] if name!='sql_orders']}
                await conn.execute(update(tasks).where(tasks.c.client_id==rig.client_id,
                    tasks.c.task_id==task['task_id']).values(scope_snapshot=snapshot))
            elif revoke=='credential_revision':
                await conn.execute(update(sealed).where(sealed.c.client_id==rig.client_id,
                    sealed.c.ref=='database').values(revision=sealed.c.revision+1))
            elif revoke=='payload_pin':
                await conn.execute(update(quality_tables.source_captures).where(
                    quality_tables.source_captures.c.capture_id==capture['capture_id']).values(
                        payload={**capture['payload'],'rows':[{'total':666}]}))
            elif revoke in {'foreign_tenant','foreign_client'}:
                foreign={'tenant_id':'foreign'} if revoke=='foreign_tenant' else {'client_id':'foreign'}
                await conn.execute(insert(quality_tables.workspaces).values(**{
                    'client_id':rig.client_id,'tenant_id':'t1',**foreign},workspace_id=rig.workspace_id,
                    owner_subject_id='u1',revision=0,state='active'))
                await conn.execute(update(quality_tables.source_captures).where(
                    quality_tables.source_captures.c.capture_id==capture['capture_id']).values(**foreign))
    runtime_db.run(revoke_row)
    if revoke=='source_permission':
        authority.scopes=rig.scopes-{'tools.read'}
    elif revoke=='scope_approver':
        authority.roles=frozenset()
    if revoke=='source_permission':
        # The existing runtime handles PolicyRefusal internally. Inspect its
        # durable unknown outcome and absent draft rather than inventing a new
        # exception contract for this source reader.
        mutate(rig,'propose_cases',proposal(rig,source))
    else:
        with pytest.raises(GuardViolation):
            mutate(rig,'propose_cases',proposal(rig,source))
    assert draft_rows(runtime_db,rig)==[] and len(rig.sql_reads)==1
    [operation]=runtime_db.rows('operations',"client_id=:c AND tool='propose_cases'",{'c':rig.client_id})
    assert operation['status']=='unknown','source refusal changed ordinary admitted-write reconciliation semantics'


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('custody',['locked','revision_after_observation','permission_at_cas'])
def test_quality_captured_sql_retains_custody_through_actual_draft_commit(runtime_db,sql_database,monkeypatch,tmp_path,custody):
    from agentogami.capabilities.quality.service import QualityService
    from agentogami.hosts.credential_schema import sealed
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.state.namespaces import _NamespaceTransaction
    rig,authority,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database)
    captured_run=bridge.sql_run(rig,task)
    [rpc]=rpc_rows(runtime_db,captured_run)
    observed=[]
    stage=QualityService.stage
    async def after_observation(service,action,**options):
        if action.prepared.tool=='propose_cases' and custody=='revision_after_observation':
            from agentogami.kernel.policy import scope_of
            async with service._store.namespace._units(scope_of(rig.principal())) as uow:
                await uow.session.execute(update(sealed).where(sealed.c.client_id==rig.client_id,
                    sealed.c.ref=='database').values(revision=sealed.c.revision+1))
            observed.append(custody)
        return await stage(service,action,**options)
    # Fault instrumentation around the real stage; publication still uses its
    # original native namespace, source guards and PostgreSQL transaction.
    monkeypatch.setattr(QualityService,'stage',after_observation)
    original_insert=_NamespaceTransaction.insert
    async def at_cas(tx,alias,value):
        if alias=='drafts' and value.get('draft_id')=='sample':
            if custody=='locked':
                for table,predicate in ((tasks,tasks.c.task_id==task['task_id']),(sealed,sealed.c.ref=='database')):
                    with pytest.raises(DBAPIError) as denied:
                        async with tx._unit.session.bind.connect() as conn:
                            await conn.execute(select(table).where(table.c.client_id==rig.client_id,predicate).with_for_update(nowait=True))
                    assert denied.value.orig.sqlstate=='55P03'
                observed.append(custody)
            elif custody=='permission_at_cas':
                authority.scopes=rig.scopes-{'tools.read'}
                observed.append(custody)
        return await original_insert(tx,alias,value)
    monkeypatch.setattr(_NamespaceTransaction,'insert',at_cas)
    if custody=='locked':
        run=mutate(rig,'propose_cases',proposal(rig,rpc['result']['quality_source']))
        assert runtime_db.rows('operations','run_id=:r',{'r':run})[0]['status']=='succeeded'
        assert len(draft_rows(runtime_db,rig))==1
    elif custody=='revision_after_observation':
        with pytest.raises(GuardViolation):
            mutate(rig,'propose_cases',proposal(rig,rpc['result']['quality_source']))
        assert draft_rows(runtime_db,rig)==[],'earlier observations published after current source revocation'
    else:
        run=mutate(rig,'propose_cases',proposal(rig,rpc['result']['quality_source']))
        assert draft_rows(runtime_db,rig)==[],'draft survived source permission revocation before COMMIT'
        assert runtime_db.rows('operations','run_id=:r',{'r':run})[0]['status']=='unknown'
    assert observed==[custody] and len(rig.sql_reads)==1


@pytest.mark.postgres
@pytest.mark.docker
def test_quality_source_capture_rolls_back_with_credential_custody(runtime_db,sql_database,monkeypatch,tmp_path):
    from agentogami.hosts.quality_source_captures import QualitySourceCaptures
    rig,_,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database)
    original=QualitySourceCaptures.record
    inserted=[]
    async def lose_before_commit(self,uow,*args,**options):
        ref=await original(self,uow,*args,**options)
        inserted.append(ref)
        async def fail():
            raise GuardViolation('injected before actual source capture COMMIT')
        uow.before_commit(fail)
        return ref
    monkeypatch.setattr(QualitySourceCaptures,'record',lose_before_commit)
    run=bridge.sql_run(rig,task)
    assert len(inserted)==1 and captures_for(runtime_db,rig.client_id)==[]
    [rpc]=rpc_rows(runtime_db,run)
    assert not rpc['result']['ok'] and 'quality_source' not in rpc['result']
    assert len(rig.sql_reads)==1 and "'total': 10" not in stdout(runtime_db,run)


@pytest.mark.postgres
@pytest.mark.docker
def test_quality_source_capture_payloads_are_physically_erased_with_replay_census(runtime_db,sql_database,monkeypatch,tmp_path):
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    rig,_,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database)
    bridge.sql_run(rig,task)
    [capture]=captures_for(runtime_db,rig.client_id)
    async def erase(engine):
        scope=QualityScope(client_id=rig.client_id,tenant_id='t1',subject_id='u1',workspace_id=rig.workspace_id)
        async def owner(conn,bound):
            rig.products.owned(rig.principal(),bound.workspace_id)
        store=QualityHostStore(engine,authorize=owner)
        other={**capture,'workspace_id':'foreign-workspace'}
        async with engine.begin() as conn:
            await conn.execute(insert(quality_tables.workspaces).values(client_id=rig.client_id,tenant_id='t1',
                workspace_id=other['workspace_id'],owner_subject_id='u1',revision=0,state='active'))
            other['capture_id']='foreign-capture'
            await conn.execute(insert(quality_tables.source_captures).values(**other))
        assert await store.begin_deletion(scope,expected_revision=0)==1
        assert await store.purge_payloads(scope,expected_revision=1)==2
        async with engine.connect() as conn:
            rows=(await conn.execute(select(quality_tables.source_captures).where(
                quality_tables.source_captures.c.client_id==rig.client_id))).mappings().all()
            assert [dict(row) for row in rows]==[other],'private source metadata/payload survived quality erasure'
        # Simulate a storage integrity fault: replay cannot acknowledge stale
        # purge success while any private source payload is still present.
        async with engine.begin() as conn:
            await conn.execute(insert(quality_tables.source_captures).values(**capture))
        assert await store.purge_payloads(scope,expected_revision=1) is None
        assert await store.purge_payloads(scope,expected_revision=2)==3
        assert await store.purge_payloads(scope,expected_revision=2)==3
    runtime_db.run(erase)


@pytest.mark.postgres
@pytest.mark.docker
def test_quality_actual_sql_exploration_capture_keeps_original_replay_and_request_pins(runtime_db,sql_database,monkeypatch,tmp_path):
    rig,_,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database,exploration=True)
    sql=f"SELECT total FROM {sql_database.binding.destination.schema}.orders WHERE tenant_id='t1' ORDER BY total"
    call="t.call('sql_explore',ref='database',sql="+repr(sql)+",parameters={})"
    run=bridge.sql_run(rig,task,"import agentogami_tools as t\nprint("+call+")\nt._seq=0\nprint("+call+")")
    output=stdout(runtime_db,run,rig.code_errors)
    assert output.count("'total': 10")==2,(output,rig.capture_errors)
    assert len(rig.sql_reads)==1
    [capture]=captures_for(runtime_db,rig.client_id)
    [rpc]=rpc_rows(runtime_db,run)
    assert capture['metadata']['prepared']['args']=={'ref':'database','sql':sql,'parameters':{}}
    assert capture['metadata']['row_cap']==100 and capture['payload']['capped'] is False
    proposed=mutate(rig,'propose_cases',proposal(rig,rpc['result']['quality_source']))
    assert runtime_db.rows('operations','run_id=:r',{'r':proposed})[0]['status']=='succeeded'
    [draft]=draft_rows(runtime_db,rig)
    [real]=[case for case in draft['payload']['cases'] if case['source']=='real_data']
    assert real['expected']=={'answer':'3'} and len(rig.sql_reads)==1


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('publication',['capture','draft'])
def test_quality_source_permission_is_current_after_last_owner_await(runtime_db,sql_database,monkeypatch,tmp_path,publication):
    from agentogami.hosts.quality_source_captures import QualitySourceCaptures
    from agentogami.kernel.state.namespaces import _NamespaceTransaction
    rig,authority,task,_=source_rig(runtime_db,monkeypatch,tmp_path,sql_database)
    armed,observed=[False],[]
    owned=rig.products.owned
    def owner(*args,**kwargs):
        value=owned(*args,**kwargs)
        if armed[0]:
            armed[0]=False
            authority.scopes=rig.scopes-{'tools.read'}
            observed.append(publication)
        return value
    monkeypatch.setattr(rig.products,'owned',owner)
    if publication=='capture':
        original=QualitySourceCaptures.record
        async def after_insert(self,*args,**options):
            ref=await original(self,*args,**options)
            armed[0]=True
            return ref
        monkeypatch.setattr(QualitySourceCaptures,'record',after_insert)
        run=bridge.sql_run(rig,task)
        [rpc]=rpc_rows(runtime_db,run)
        assert observed==['capture']
        assert captures_for(runtime_db,rig.client_id)==[],'capture COMMIT used source authority from before its last owner await'
        assert not rpc['result']['ok'] and 'quality_source' not in rpc['result']
    else:
        run=bridge.sql_run(rig,task)
        [rpc]=rpc_rows(runtime_db,run)
        original=_NamespaceTransaction.insert
        async def after_cas(tx,alias,value):
            result=await original(tx,alias,value)
            if alias=='drafts' and value.get('draft_id')=='sample':
                armed[0]=True
            return result
        monkeypatch.setattr(_NamespaceTransaction,'insert',after_cas)
        proposed=mutate(rig,'propose_cases',proposal(rig,rpc['result']['quality_source']))
        assert observed==['draft']
        assert draft_rows(runtime_db,rig)==[],'draft COMMIT used source authority from before its last owner await'
        assert runtime_db.rows('operations','run_id=:r',{'r':proposed})[0]['status']=='unknown'
