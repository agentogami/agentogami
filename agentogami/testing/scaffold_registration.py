"""04.95 offline proof driver; real native admission and exact execution journal."""
from types import SimpleNamespace
from agentogami.testing.fixture_harness import fixture_setup


def native_registration(schema, directory, patch, *, attack='success',composition=None,fixture=None,redemptions=(),entry='native'):
    """Reuse native task/scaffold/quality journeys; fake only the isolated transport."""
    from contextlib import asynccontextmanager
    from dataclasses import replace
    from datetime import timedelta
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.contracts import AgentSpec, ExecLimits, ExecResult, GuardViolation, RunStatus
    from brain.ext.scaffold import approval_hash, scaffold_tool
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.hosts.wiring import open_kernel
    from agentogami.hosts.workspace_sessions import owned_workspace
    from agentogami.kernel.compose import DeploySpec
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.reference.harness import ReferenceKernel

    client = tasks.fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(audience='internal')
    raw['capabilities'].update(quality={'idempotency_window_s':600.0},exec={'timeout_s':20.0})
    raw['policy']['approvals'].update({name:{'reviewers':{'role':'supervisor'}} for name in
        ('create_task','test_scaffold','approve_scaffold_tool','propose_skill',
         'transition_quality_case','publish_quality_change')})
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0].update(roles=['supervisor'],client_staff=True,
        scopes=['tasks.read','tasks.write','workspace.propose','tools.execute'])
    client=replace(client,spec=AgentSpec.model_validate(raw),deploy=DeploySpec.model_validate(deploy))
    if composition is not None:
        client=replace(composition.client,deploy=composition.client.deploy.model_copy(update={'identity':client.deploy.identity}))
    harness=ReferenceKernel(schema,client=client,**({} if composition is None else {'catalog':composition.composer._catalog}))
    harness.principal=harness.principal.model_copy(update={'scopes':frozenset(deploy['identity']['tokens'][0]['scopes'])})
    products=ProductServices(directory/'products')
    wid=products.create(harness.principal)
    store=products.owned(harness.principal,wid)
    manifest=dict(name='example',version=1,purpose='double',side_effects=False,secret_refs=[],
        egress=[],dependencies=[],reads=[],writes=[],traces_to=[])
    code='def double(value): return value * 2\n'
    tests='def test_happy(): assert double(2) == 4\ndef test_reject_bad(): assert double(0) == 0\n'
    scaffold_tool(store,wid,'example',code,tests,manifest)
    image='sha256:'+'a'*64
    sandbox=TaskSandboxHost(image_digest=image,image='python@'+image,staging_root=directory,
        limits=ExecLimits(cpus=1.0,memory_bytes=64*1024*1024,max_processes=24,wall_time_s=20.0,output_bytes=4096),
        scratch_quota_bytes=5*1024*1024,manifest_limit_bytes=65536,sandbox_python='python')
    transport=[]
    def backend(self,journal,*,outputs=None,rpc=None):
        async def run(request,limits):
            principal=await outputs.authorize(request)
            ref=await journal.begin(principal,request,limits,'agentogami-exec-'+uuid4().hex,network_mode='none')
            # what the trusted driver prints for this request's nonce (B3-01), after calling its two tests
            result=ExecResult(op_id=request.op_id,exit_code=0,stdout_excerpt='SANDBOX_TESTS_OK '+request.argv[3]+' 2',
                stderr_excerpt='',truncated=False,timed_out=False,scratch_files=(),journal_ref=ref)
            await journal.finish(principal,result)
            transport.append(request)
            return result
        return SimpleNamespace(run=run)
    patch.setattr(TaskSandboxHost,'backend',backend)
    @asynccontextmanager
    async def wired(*args,**kwargs):
        # W7b: compositions no longer offer approve_scaffold_tool (a passing test registers the tool); these 04.95 proofs
        # opt in to keep proving the platform mechanism
        async with open_kernel(*args,**{**kwargs, 'products': products},_task_sandbox=sandbox,
                               _scaffold_registration=True) as kernel:
            yield kernel
    patch.setattr('agentogami.testing.reference.harness.open_kernel',wired)
    from agentogami.hosts.scaffold_registration import ScaffoldRegistrationHost
    failures=[]
    active,calls,actions,witnesses={ },[],[],[]
    publish=ScaffoldRegistrationHost._publish
    def observe(self,*args):
        try:
            if attack=='cancel-worker':
                principal,action,check=args
                def blocking(*values):
                    active['loop'].call_soon_threadsafe(active['entered'].set)
                    assert active['release'].wait(15), 'registration worker was not released'
                    return check(*values)
                try:
                    return publish(self,principal,action,blocking)
                finally:
                    active['loop'].call_soon_threadsafe(active['done'].set)
            return publish(self,*args)
        except Exception as error:
            failures.append(repr(error))
            raise
    patch.setattr(ScaffoldRegistrationHost,'_publish',observe)
    original_publish=ScaffoldRegistrationHost.publish
    async def before_publish(self,binding,action):
        if attack=='cancel-worker':
            import asyncio
            from agentogami.kernel.dispatch.cancellation import _COMPLETIONS
            # This proof has one sequential admitted tool on its own loop.
            # The SDK callback task is not the retained SQL outcome task.
            active['completion_tasks']=tuple(task for task in _COMPLETIONS
                if task.get_loop() is asyncio.get_running_loop() and not task.done())
            assert len(active['completion_tasks'])==1
        if attack=='staff-after-evidence':
            evidence=self._evidence
            count=[]
            async def change_after_evidence(*args):
                result=await evidence(*args)
                count.append(1)
                if len(count)==3:
                    current=binding.host.authority.current
                    async def nonstaff(*keys):
                        identity=await current(*keys)
                        return replace(identity,client_staff=False) if identity is not None else None
                    patch.setattr(binding.host.authority,'current',nonstaff)
                return result
            patch.setattr(self,'_evidence',change_after_evidence)
        if attack in {'lost','lost-cancel'}:
            calls.append('send')
            actions.append(action)
            if fixture is not None:
                assert any(row[4].prepared==action.prepared and row[4].idempotency_key==action.idempotency_key
                    for row in redemptions), 'registration lacks its exact redeemed native token'
        if attack in {'nonstaff','revoked','policy'}:
            if attack=='policy':
                from agentogami.contracts import PolicyApprovalSpec, ReviewersSpec
                from agentogami.kernel.policy import scope_of
                from agentogami.kernel.policy.revisions import record_revision
                policy=client.spec.policy.model_copy(update={'approvals':{**client.spec.policy.approvals,
                    'approve_scaffold_tool':PolicyApprovalSpec(reviewers=ReviewersSpec(role='revoked'))}})
                async with self.units(scope_of(harness.principal)) as uow:
                    await record_revision(uow,harness.client_id,policy,author='offline-owner',effective_at=harness.clock())
            else:
                current=binding.host.authority.current
                async def revoked(*args):
                    identity=await current(*args)
                    if identity is not None and identity.principal.subject_id==harness.principal.subject_id:
                        return None if attack=='revoked' else replace(identity,client_staff=False)
                    return identity
                patch.setattr(binding.host.authority,'current',revoked)
        result=await original_publish(self,binding,action)
        if attack in {'lost','lost-cancel'}:
            current=store.status(wid)
            pointer={key:current[key] for key in ('scaffold_registry','scaffold_receipts')}
            if not witnesses:
                witnesses.append(pointer)
                if attack=='lost-cancel':
                    kernel=active['kernel']
                    async with open_kernel(kernel.host,kernel.client,http_client=kernel.http_client,
                            clock=harness.clock,products=products,_task_sandbox=sandbox,_scaffold_registration=True) as remote:
                        await remote.runtime.cancel(action.prepared.call_key[0],harness.principal)
                from agentogami.testing.fakes.connector import ResponseLost
                raise ResponseLost('registration reply lost after independently witnessed pointer publication')
            assert pointer==witnesses[0]
        return result
    patch.setattr(ScaffoldRegistrationHost,'publish',before_publish)
    async def drive(kernel):
        active['kernel']=kernel
        built=await kernel.composer.assemble(kernel.spec_ref)
        if attack=='composition':
            tools,_=kernel.composer._assembled_tools(kernel.spec_ref,engine=built.engine)
            return SimpleNamespace(client=client,composer=kernel.composer,spec_ref=kernel.spec_ref,bindings=tools,engine=built.engine)
        workspace=await owned_workspace(products,kernel.host.units,harness.principal,'brain:'+wid)
        # Base admission skips the routed host's trusted registration (0027); register the same
        # root before any run and before the control census so the guard and checker stay strict.
        from agentogami.testing.workspace_registration import register_fixture_workspace
        await register_fixture_workspace(kernel.host.units,harness.principal,wid,workspace=workspace)
        async def start(tool,args,*,session=None):
            runtime=getattr(kernel.runtime,'default',kernel.runtime)
            rid=await runtime._start_authenticated(harness.principal,session or 'brain:'+wid,tasks.OBJECTIVE,
                uuid4().hex,mode='work',_workspace=workspace)
            harness._scripts[rid]=((tool,args),)
            [lease]=await kernel.runtime.claim('registration-test',1)
            assert lease.run_id==rid
            await kernel.runtime.execute(lease)
            return rid
        async def pending(rid):
            async with kernel.host.engine.connect() as conn:
                return (await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id==rid,
                    tables.approvals.c.status=='pending'))).mappings().one()
        async def approve(rid):
            row=await pending(rid)
            owner=await kernel.composer._authority.current(harness.client_id,'t1',harness.principal.subject_id)
            tools,_=kernel.composer._assembled_tools(kernel.spec_ref)
            decisions=ApprovalDecisions(kernel.host.units,kernel.composer._authority,tools=tools,
                clock=harness.clock,approvals_decided=kernel.runtime.approvals_decided)
            if entry=='api':
                import httpx
                from agentogami.hosts.api import create_app
                from agentogami.hosts.auth import authenticator_for
                token=(await kernel.host.secrets.resolve(client.deploy.identity.tokens[0].token)).reveal()
                app=create_app(kernel,await authenticator_for(kernel),products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://registration.test',
                        headers={'Authorization':'Bearer '+token}) as api:
                    response=await api.post('/api/approvals/'+row['approval_id'],
                        json={'decision':'approve','revision':row['revision']})
                    assert response.status_code==200,response.text
            else:
                await decisions.decide(row['approval_id'],owner.principal,'approve',row['revision'])
            [lease]=await kernel.runtime.claim('registration-approved',1)
            assert lease.run_id==rid
            if attack=='cancel-worker' and rid==active.get('registration_run'):
                import asyncio
                import threading
                from sqlalchemy.exc import DBAPIError
                from agentogami.kernel.dispatch.cancellation import CallCancellation
                active.update(loop=asyncio.get_running_loop(),entered=asyncio.Event(),release=threading.Event(),done=asyncio.Event())
                requested=asyncio.Event()
                request=CallCancellation.request
                def cancellation(signal):
                    request(signal)
                    requested.set()
                patch.setattr(CallCancellation,'request',cancellation)
                running=asyncio.create_task(kernel.runtime.execute(lease))
                try:
                    await asyncio.wait_for(active['entered'].wait(),15)
                    running.cancel()
                    await asyncio.wait_for(requested.wait(),15)
                    assert not active['done'].is_set(), 'cancellation released a live filesystem writer'
                    try:
                        async with kernel.host.engine.begin() as conn:
                            await conn.execute(select(tables.runs.c.run_id).where(tables.runs.c.run_id==rid).with_for_update(nowait=True))
                    except DBAPIError as error:
                        assert getattr(error.orig,'sqlstate',None)=='55P03'
                    else:
                        raise AssertionError('cancellation released the SQL run fence before the worker finished')
                finally:
                    active['release'].set()
                await asyncio.gather(running,return_exceptions=True)
                await asyncio.wait_for(active['done'].wait(),15)
                # The filesystem event precedes the dispatch completion's SQL
                # outcome. Await its actual retained task, never poll or infer
                # that a finished worker already settled the operation.
                await asyncio.gather(*active['completion_tasks'],return_exceptions=True)
                with store.writer(wid):
                    assert not store._tool_registry(wid)
                return row
            await kernel.runtime.execute(lease)
            return row
        created=await start('create_task',{**tasks.CREATE,'scope':['read_task','test_scaffold'],
            'execution_scope':{'goal':tasks.OBJECTIVE,'image_digest':image,'egress_hosts':[],
                'credential_refs':[],'package_index':None,'expires_at':(harness.clock()+timedelta(hours=1)).isoformat()}})
        await approve(created)
        [task]=(await tasks.rows(kernel,harness))['tasks']
        tested=await start('test_scaffold',{'task':task['task_id'],'name':'example','version':1})
        await approve(tested)
        async with kernel.host.engine.connect() as conn:
            test_op=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==tested))).mappings().one()
        assert test_op['status']=='succeeded' and len(transport)==1
        assert store.sandbox_report(wid,'example',1)['ok']
        args={'workspace_id':wid,'name':'example','version':1,'approval_hash':approval_hash(store,wid,'example',1),
            'test_op_id':test_op['op_id']}
        if attack=='hash':
            args['approval_hash']='sha256:'+'0'*64
        if attack=='foreign':
            foreign=harness.principal.model_copy(update={'subject_id':'foreign'})
            args['workspace_id']=products.create(foreign)
        if attack=='wrong-test':
            args['test_op_id']='missing-native-test'
        from agentogami.testing.conformance.capabilities import schema_rows
        before=await schema_rows(kernel.host.engine) if fixture is not None else None
        rid=await start('approve_scaffold_tool',args)
        active['registration_run']=rid
        assert not store._tool_registry(wid), 'pending native approval must publish nothing'
        if attack=='bytes':
            (store._find(wid)/'tools/example/v1/tool.py').write_bytes(b'def double(value): return value * 3\n')
        if attack=='version':
            scaffold_tool(store,wid,'example',code,tests,{**manifest,'version':2})
        if attack in {'new-start','new-failed','legacy'}:
            event={'new-start':'sandbox_tests_started','new-failed':'sandbox_tests_failed','legacy':'sandbox_tests_passed'}[attack]
            store.record_event(wid,event,{'tool':'example','version':1,**({} if attack=='legacy' else {'op_id':'new-test'})})
            store.record_user_confirmation(wid,subject='tool',subject_ref=args['approval_hash'],
                decision='confirm',request_id='old-confirmation')
        if attack=='older-completion':
            completed=next(event['payload'] for event in reversed(store._events(wid)) if event['type']=='sandbox_tests_passed')
            store.record_event(wid,'sandbox_tests_started',{'tool':'example','version':1,'op_id':'newer-test'})
            store.record_event(wid,'sandbox_tests_failed',{'tool':'example','version':1,'op_id':'newer-test'})
            store.record_event(wid,'sandbox_tests_passed',completed)
        if attack in {'journal','digest','snapshot'}:
            from sqlalchemy import update
            from agentogami.capabilities.exec.journal import journal
            async with kernel.host.engine.begin() as conn:
                if attack=='journal':
                    await conn.execute(update(journal).where(journal.c.op_id==test_op['op_id']).values(result_hash='0'*64))
                elif attack=='digest':
                    await conn.execute(update(tables.operations).where(tables.operations.c.op_id==test_op['op_id']).values(digest='0'*64))
                else:
                    changed={**test_op['preconditions'],'scaffold':{**test_op['preconditions']['scaffold'],'owner':{'subject_id':'wrong'}}}
                    await conn.execute(update(tables.operations).where(tables.operations.c.op_id==test_op['op_id']).values(preconditions=changed))
        if attack not in {'success','lost','lost-cancel'}:
            try:
                await approve(rid)
            except GuardViolation:
                pass
            assert not store._tool_registry(wid), 'stale/foreign/revoked/unproven registration escaped'
            async with kernel.host.engine.connect() as conn:
                operation=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==rid))).mappings().one()
            assert operation['status'] in {'failed','unknown'}, operation
            assert not store.status(wid).get('scaffold_receipts'), 'refusal cannot mint a publication receipt'
            return
        approved=await approve(rid)
        record=store._tool_registry(wid).get('example')
        assert record is not None, ('consumed exact native approval must atomically register source metadata',failures)
        assert record['version']==1 and record['approval_hash']==args['approval_hash']
        assert record['approval_id']==approved['approval_id'] and record['test_op_id']==test_op['op_id']
        assert record['revoked'] is False
        from brain.ext.scaffold import _registry, list_scaffolded
        assert _registry(store,wid)==store._tool_registry(wid)
        [card]=list_scaffolded(store,wid)
        assert card['registered'] and card['approved']
        assert not any(event['type']=='user_confirmed' for event in store._events(wid))
        assert products.owned(harness.principal,wid).status(wid)['scaffold_receipts']
        if attack in {'lost','lost-cancel'}:
            assert len(witnesses)==1 and calls==(['send'] if attack=='lost-cancel' else ['send','send'])
            assert len(witnesses[0]['scaffold_receipts'])==1
            assert all(action.prepared==actions[0].prepared and action.idempotency_key==actions[0].idempotency_key
                for action in actions)
            async with kernel.host.engine.connect() as conn:
                operation=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==rid))).mappings().one()
                approval=(await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id==rid))).mappings().one()
                attempts=(await conn.execute(select(tables.outbox_events).where(tables.outbox_events.c.run_id==rid,
                    tables.outbox_events.c.type=='operation.attempt'))).mappings().all()
            assert approval['status']=='consumed' and approval['decided_by']==harness.principal.subject_id
            assert operation['status']==('unknown' if attack=='lost-cancel' else 'succeeded')
            ids=tuple(row['attempt_id'] for row in attempts)
            assert len(set(ids))==len(calls)
            result=await kernel.runtime.result(rid,harness.principal)
            assert result.status is (RunStatus.NEEDS_RECONCILIATION if attack=='lost-cancel' else RunStatus.COMPLETED)
            if fixture is not None:
                after=await schema_rows(kernel.host.engine)
                for name,rows in (('operations',[dict(operation)]),('approvals',[dict(approval)])):
                    delta=set(after[name])-set(before[name])
                    assert len(delta)==1 and all(after[name][key] in rows for key in delta)
                    after[name]={key:value for key,value in after[name].items() if key not in delta}
                inspected=await kernel.runtime.inspect(rid,harness.operator)
                keys=frozenset((key.kind.value,key.key,key.period,
                    '*' if key.kind.value=='deployment' else harness.principal.tenant_id)
                    for key in kernel.budget.scope_keys(inspected.run))
                from agentogami.testing.conformance.tasks import _check_fixture_control
                _check_fixture_control(before,after,runs=(created,tested,rid),client_id=harness.client_id,
                    tenant_id=harness.principal.tenant_id,budget_keys=keys)
                from agentogami.testing.lost_response import ToolLostResponseEvidence,_PROOF_AUTHORITY,_proof_facts
                proof=ToolLostResponseEvidence(fixture.spec.effect.name,operation['status'],tuple(calls),1,ids,rid,
                    result.status.value,attack=='lost-cancel',composition,fixture)
                return replace(proof,_seal=(_PROOF_AUTHORITY,_proof_facts(proof)))
        return record
    async def scenario(kernel):
        if fixture is None:
            return await drive(kernel)
        surface=kernel.composer._assembled_surface(kernel.spec_ref)
        assert surface.callbacks[fixture.spec.name] is fixture.callback
        binding=kernel.composer._quality.bind(surface.registry,kernel.spec_ref)
        from contextlib import ExitStack
        from agentogami.testing.task_fixture import TaskLostResponseFixture
        with ExitStack() as stack:
            stack.enter_context(fixture_setup(fixture, binding=binding))
            for item in surface.fixtures:
                if type(item) is TaskLostResponseFixture and item.spec.name=='create_task':
                    fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
                    stack.enter_context(fixture_setup(item, units=kernel.host.units,fence=fence))
            return await drive(kernel)
    return harness._drive(scenario)


def scaffold_registration_lost_response(composition,schema,fixture,*,cancel):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import pytest
    from agentogami.testing.lost_response import _checked_contributions
    with TemporaryDirectory(prefix='b0495-registration-') as directory, pytest.MonkeyPatch.context() as patch:
        with _checked_contributions(composition) as redemptions:
            return native_registration(schema,Path(directory),patch,attack='lost-cancel' if cancel else 'lost',
                composition=composition,fixture=fixture,redemptions=redemptions)
