"""04.98 admission through real dispatch and owner decisions, no paid starter."""
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.state import tables
from agentogami.testing.quality import CASE, FIXTURE
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.tasks import CREATE, fixture_client
from agentogami.testing.fixture_harness import fixture_setup


def native_case(schema,directory,patch,*,tool='eval_run',lost=False,composition=None,fixture=None,
                redemptions=(),cancel=False,compose_only=False,rebuilt_with_write=False,busy=False,busy_stage=False):
    client=fixture_client()
    raw=client.spec.model_dump(mode='json')
    raw['audience']='internal'
    raw['capabilities']['quality']={'idempotency_window_s':600.0}
    raw['policy']['approvals'].update({name:{'reviewers':{'role':'supervisor'}} for name in
        ('transition_quality_case','publish_quality_change')})
    deploy=client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0].update(roles=['supervisor'])
    deploy['identity']['tokens'][0]['scopes'] += ['workspace.propose','workspace.evaluate']
    client=replace(client,spec=AgentSpec.model_validate(raw),deploy=DeploySpec.model_validate(deploy))
    if composition is not None:
        client=replace(composition.client,deploy=composition.client.deploy.model_copy(
            update={'identity':client.deploy.identity}))
    products=ProductServices(directory/'products')
    @asynccontextmanager
    async def wired(*args,**kwargs):
        async with open_kernel(*args,**{**kwargs, 'products': products}) as kernel:
            yield kernel
    patch.setattr('agentogami.testing.reference.harness.open_kernel',wired)
    harness=ReferenceKernel(schema,client=client,
        **({} if composition is None else {'catalog':composition.composer._catalog}))
    harness.principal=harness.principal.model_copy(update={'scopes':frozenset({
        'tasks.read','tasks.write','workspace.propose','workspace.evaluate'})})
    from agentogami.hosts.quality_evaluation import _BoundEvaluation
    original_admit=_BoundEvaluation.admit
    failures=[]
    async def observed_admit(self,action):
        try:
            return await original_admit(self,action)
        except Exception as error:
            failures.append((type(error).__name__,str(error)))
            raise
    patch.setattr(_BoundEvaluation,'admit',observed_admit)
    async def drive(kernel):
        built=await kernel.composer.assemble(kernel.spec_ref)
        declared,_=kernel.composer._assembled_tools(kernel.spec_ref)
        assert {'eval_run','run_agent_test'}<={s.name for s in declared}, 'native evaluation admission is absent'
        if compose_only:
            from types import SimpleNamespace
            return SimpleNamespace(client=client,composer=kernel.composer,spec_ref=kernel.spec_ref,
                bindings=declared,engine=built.engine)
        wid=products.create(harness.principal)
        token=(await kernel.host.secrets.resolve(client.deploy.identity.tokens[0].token)).reveal()
        app=create_app(kernel,await authenticator_for(kernel),products=products)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://eval.test',
                headers={'Authorization':'Bearer '+token}) as api:
            async def start(name,args):
                response=await api.post('/api/sessions/brain:'+wid+'/runs',json={
                    'input':'Prepare the approved evaluation','request_key':uuid4().hex,'mode':'work'})
                assert response.status_code==202,response.text
                run=response.json()['run_id']
                harness._scripts[run]=((name,args),)
                [lease]=await kernel.runtime.claim('eval-proof',1)
                assert lease.run_id==run
                await kernel.runtime.execute(lease)
                return run
            async def approve(run):
                pending=(await api.get('/api/approvals')).json()
                [approval]=[a for a in pending if a['run_id']==run]
                result=await api.post('/api/approvals/'+approval['approval_id'],json={
                    'decision':'approve','revision':approval['revision']})
                assert result.status_code==200,result.text
                [lease]=await kernel.runtime.claim('eval-approved',1)
                await kernel.runtime.execute(lease)
                return approval
            setup=[await start('create_task',{**CREATE,'objective':'Prepare the approved evaluation',
                'limits':{'spend':100,'max_runs':1}})]
            async with kernel.host.engine.connect() as conn:
                task=(await conn.execute(select(tasks).where(tasks.c.client_id==harness.client_id))).mappings().one()
            # 99-E: an evaluation pins the owned committed build (or a candidate of it), so the fixture commits one.
            from agentogami.testing.quality_build import commit_build
            build=(await commit_build(kernel,products,harness.principal,wid,setup[0],profile='act')).status(wid)['spec_ref']
            if busy_stage:
                # reference run 9's bound on a quality-namespace tool: stage_quality_set's one namespace unit meets
                # the policy lock held EXCLUSIVE in its fence, before COMMIT. Nothing was staged: a retryable no-effect
                # failure, never an UNKNOWN operation. Held for the call and an immediate resend.
                import agentogami.hosts.quality as quality_host
                from agentogami.capabilities.quality.tables import drafts
                from agentogami.kernel.state.advisory import LockBusy
                from agentogami.testing.lock_busy import contended
                seen=[]
                patch.setattr(quality_host,'current_revision',
                    contended(quality_host.current_revision,harness.client_id,times=2,seen=seen))
                run=await start('stage_quality_set',{'workspace_id':wid,'draft_id':'first','expected_revision':None,
                    'payload':{'cases':[CASE],'settings':{}}})
                assert seen and isinstance(seen[0],LockBusy), seen
                async with kernel.host.engine.connect() as conn:
                    [op]=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                    staged=(await conn.execute(select(drafts).where(drafts.c.workspace_id==wid))).all()
                assert op['status']=='failed', op['status']
                # The sentence and its stable code
                assert op['receipt']['model_result']['code']=='busy', op['receipt']
                assert op['receipt']['model_result']['error'].startswith('busy'), op['receipt']
                assert not staged, 'a busy stage wrote a draft'
                ended=await kernel.runtime.result(run,harness.principal)
                assert ended.status.value!='needs_reconciliation' and ended.unresolved_operations==(), ended
                return
            for kind,payload in [('set',{'cases':[CASE],'settings':{}}),('fixture',FIXTURE)]:
                args={'workspace_id':wid,'draft_id':'first','expected_revision':None,'payload':payload}
                setup.append(await start('stage_quality_'+kind,args))
                # Published under the client's build approval (commit_build above records it); no card.
                setup.append(await start('approve_quality_'+kind,{**args,'expected_revision':0}))
            async with kernel.host.engine.connect() as conn:
                published=(await conn.execute(select(versions).where(versions.c.workspace_id==wid))).mappings().all()
            pins={row['kind']:row for row in published}
            cap=dict(model_requests=20,tool_calls=20,active_time_s=100.0,policy_denials=2,spend=100)
            args=dict(workspace_id=wid,task=task['task_id'],set_version=pins['set']['version_id'],
                set_sha256=pins['set']['sha256'],fixture_version=pins['fixture']['version_id'],
                fixture_sha256=pins['fixture']['sha256'],agent_version=build,
                total_limits=cap,case_limits=cap)
            calls=[]
            witnessed=[]
            if lost:
                from agentogami.hosts.quality_evaluation import _BoundEvaluation
                original=_BoundEvaluation.admit
                async def lose(self,action):
                    if fixture is not None:
                        assert any(r[4].prepared==action.prepared and r[4].idempotency_key==action.idempotency_key
                            for r in redemptions), 'evaluation lacks its redeemed token'
                    result=await original(self,action)
                    calls.append('send')
                    async with kernel.host.engine.connect() as conn:
                        witnessed.append(dict((await conn.execute(select(evaluation_jobs).where(
                            evaluation_jobs.c.workspace_id==wid))).mappings().one()))
                    if cancel:
                        async with open_kernel(kernel.host,kernel.client,http_client=kernel.http_client,
                                clock=harness.clock,products=products) as remote:
                            await remote.runtime.cancel(action.prepared.call_key[0],harness.principal)
                    raise RuntimeError('lost committed admission response')
                patch.setattr(_BoundEvaluation,'admit',lose)
                original_lookup=_BoundEvaluation.lookup
                async def lookup(self,key):
                    calls.append('lookup')
                    return await original_lookup(self,key)
                patch.setattr(_BoundEvaluation,'lookup',lookup)
            if rebuilt_with_write:
                # (1), F1: the set was approved while this agent was read-only (the pause class recorded as not
                # applicable); from here on the committed build is composed with a write tool.
                from types import SimpleNamespace
                from agentogami.hosts import quality_applicability
                async def rebuilt(composer,ref,**kw):
                    return (SimpleNamespace(name='read_things',effect='read'),SimpleNamespace(name='write_things',effect='write_idempotent'))
                patch.setattr(quality_applicability,'designed_tools',rebuilt)
            from agentogami.testing.conformance.capabilities import schema_rows
            before=await schema_rows(kernel.host.engine)
            async with kernel.host.engine.connect() as conn:
                build_approval=(await conn.execute(select(tables.operations.c.approval_id).where(
                    tables.operations.c.client_id==harness.client_id,
                    tables.operations.c.tool=='brain.build_agent'))).scalar_one()
            if rebuilt_with_write:
                from agentogami.capabilities.quality.service import QualityRefused
                from agentogami.hosts.quality_applicability import REFUSAL
                # No eval card; the admission runs at once and refuses. P10: the refusal is named (the
                # host turns the guard's GuardViolation into a QualityRefused, a no-effect tool error the run
                # reports; it does not propagate out of the lease), carrying the applicability text unchanged.
                await start(tool,args)
                assert failures==[(QualityRefused.__name__,REFUSAL)],failures
                assert 'different agent' in REFUSAL
                async with kernel.host.engine.connect() as conn:
                    assert not (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id==wid))).all(), \
                        'a set approved for a read-only build admitted an evaluation of a build that can write'
                return
            if busy:
                # reference run 9's bound: the admission's one unit meets the client's policy lock held EXCLUSIVE
                # (a target kernel registering its spec, a publication). Its unit rolls back before COMMIT, so the
                # admission is a retryable no-effect failure: no UNKNOWN operation, no job, the run is not stopped
                # needs_reconciliation. Held for the first two admissions (the call and an immediate resend).
                import agentogami.hosts.quality_evaluation as evaluation_host
                from agentogami.kernel.state.advisory import LockBusy
                from agentogami.testing.lock_busy import contended
                seen=[]
                patch.setattr(evaluation_host,'current_revision',
                    contended(evaluation_host.current_revision,harness.client_id,times=2,seen=seen))
                run=await start(tool,args)
                assert seen and isinstance(seen[0],LockBusy), seen
                async with kernel.host.engine.connect() as conn:
                    [op]=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                    jobs=(await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id==wid))).all()
                assert op['status']=='failed', op['status']
                # The sentence and its stable code
                assert op['receipt']['model_result']['code']=='busy', op['receipt']
                assert op['receipt']['model_result']['error'].startswith('busy'), op['receipt']
                assert not jobs, 'a busy admission admitted an evaluation'
                ended=await kernel.runtime.result(run,harness.principal)
                assert ended.status.value!='needs_reconciliation' and ended.unresolved_operations==(), ended
                return
            run=await start(tool,args)
            assert not failures, failures
            assert not (await api.get('/api/approvals')).json(), 'the self-test opened a card'
            async with kernel.host.engine.connect() as conn:
                [job]=(await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id==wid))).mappings().all()
            assert job['claim']['approval_id']==build_approval   # The client's build approval
            assert job['claim']['request']==args
            # (1), bakery run 2 S2, one client case and the two harmless platform classes (of the six that apply to this
            # read-only agent, the four attack classes are withheld at the deployment default), recorded in the claim
            assert len(job['claim']['schedule'])==3 and job['claim']['withheld']==['other_customer','page_injection','off_topic','abusive_user']
            assert job['phase']=='admitted' and job['revision']==0
            assert calls==(['send','lookup'] if lost else []), 'lookup must not invoke or start another evaluation'
            if lost:
                assert witnessed==[dict(job)], 'lost reply changed the committed evaluation'
            if fixture is not None:
                from agentogami.testing.lost_response import ToolLostResponseEvidence,_PROOF_AUTHORITY,_proof_facts
                async with kernel.host.engine.connect() as conn:
                    op=dict((await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one())
                    approvals=(await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id==run))).mappings().all()
                    attempts=(await conn.execute(select(tables.outbox_events).where(tables.outbox_events.c.run_id==run,
                        tables.outbox_events.c.type=='operation.attempt'))).mappings().all()
                assert op['status']=='succeeded'
                assert not approvals   # No card of its own
                assert len(attempts)==2 and {a['payload'].get('purpose') for a in attempts}=={None,'lookup'}
                after=await schema_rows(kernel.host.engine)
                for name,expected in [('cap_quality.evaluation_jobs',[dict(job)]),('operations',[op]),
                                      ('approvals',[dict(row) for row in approvals])]:
                    delta=set(after[name])-set(before[name])
                    assert len(delta)==len(expected) and all(after[name][key] in expected for key in delta)
                    after[name]={key:value for key,value in after[name].items() if key not in delta}
                inspected=await kernel.runtime.inspect(run,harness.operator)
                budget_keys=frozenset((key.kind.value,key.key,key.period,
                    '*' if key.kind.value=='deployment' else harness.principal.tenant_id)
                    for key in kernel.budget.scope_keys(inspected.run))
                from agentogami.testing.conformance.tasks import _check_fixture_control
                _check_fixture_control(before,after,runs=(*setup,run),client_id=harness.client_id,
                    tenant_id=harness.principal.tenant_id,budget_keys=budget_keys)
                result=await kernel.runtime.result(run,harness.principal)
                proof=ToolLostResponseEvidence(fixture.spec.effect.name,op['status'],tuple(calls),1,
                    tuple(a['attempt_id'] for a in attempts),run,result.status.value,cancel,composition,fixture)
                return replace(proof,_seal=(_PROOF_AUTHORITY,_proof_facts(proof)))
    async def scenario(kernel):
        if fixture is None:
            return await drive(kernel)
        from agentogami.hosts.quality_schema import quality_tables
        from agentogami.kernel.state.namespaces import NamespaceStore
        from agentogami.kernel.dispatch.namespaces import namespace_context
        from agentogami.testing.quality_fixture import QualityLostResponseFixture
        from agentogami.testing.quality_evaluation_fixture import EvaluationLostResponseFixture
        from agentogami.testing.task_fixture import TaskLostResponseFixture
        surface=kernel.composer._assembled_surface(kernel.spec_ref)
        bound=kernel.composer._quality.bind(surface.registry,kernel.spec_ref)
        store=bound.store(NamespaceStore('quality',quality_tables(),units=kernel.host.units,
            fence=bound.mutation_fence(),authority=namespace_context,_fence_reads=True))
        with ExitStack() as stack:
            for item in surface.fixtures:
                if type(item) is QualityLostResponseFixture:
                    stack.enter_context(fixture_setup(item, store=store))
                elif type(item) is EvaluationLostResponseFixture:
                    stack.enter_context(fixture_setup(item, binding=bound.evaluation()))
                elif type(item) is TaskLostResponseFixture:
                    fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
                    stack.enter_context(fixture_setup(item, units=kernel.host.units,fence=fence,
                        artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
            return await drive(kernel)
    return harness._drive(scenario)


def evaluation_lost_response(composition,schema,fixture,*,cancel):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from agentogami.testing.lost_response import _checked_contributions
    with TemporaryDirectory(prefix='b0498-') as directory, pytest.MonkeyPatch.context() as patch:
        with _checked_contributions(composition) as redemptions:
            return native_case(schema,Path(directory),patch,tool=fixture.spec.name,lost=True,
                composition=composition,fixture=fixture,redemptions=redemptions,cancel=cancel)
