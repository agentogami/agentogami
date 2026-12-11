"""04.95 native proof driver, adapted from testing.skills' real owner journey."""
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4
from agentogami.testing.fixture_harness import fixture_setup


# A question case the designer writes says whether its material answers it (`grounded`, required where cases are written)
CASE = {'kind':'question','input':'What is the status?', 'expected':{'answer':'Ready'},
    'difficulty':'easy','source':'client','provenance':'offline upload','tile':'status','privacy':'normal','grounded':True}
# Self-test bug 2026-12-02: a world the test world can make (one schema, one table); `schemas: []` could never be provisioned, so the
# staging now refuses it (adapters/test_world/postgres.world_problem)
FIXTURE = {'schema':{'engine':'postgresql','schemas':[{'name':'demo','tables':[{'name':'orders',
    'columns':[{'name':'id','type':'integer','nullable':False}],'primary_keys':['id'],'foreign_keys':[],'row_count':0}]}]},
    'provenance':'offline synthetic fixture',
    'sample_rows':{},'synthetic_rows':{},'recorded_responses':[],'knowledge_refs':[],
    'privacy':'normal','allowed_judge_providers':[]}


def native_quality_case(schema, directory, patch, *, case='composition', composition=None,
                        fixture=None, redemptions=(), cancel=False, _conformance=False, feedback=None):
    import httpx
    from sqlalchemy import select
    from agentogami.contracts import AgentSpec, GuardViolation, RunStatus
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.api import create_app
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.quality_schema import quality_tables
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.compose import DeploySpec
    from agentogami.kernel.dispatch.namespaces import namespace_context
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.namespaces import NamespaceStore
    from agentogami.capabilities.quality.service import QualityService
    from agentogami.testing.reference.harness import ReferenceKernel
    from agentogami.testing.tasks import fixture_client
    from agentogami.testing.quality_fixture import QualityLostResponseFixture

    client = fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(audience='internal')
    if case=='candidate':
        raw['audience']='customer'
    raw['capabilities']['quality'] = {'idempotency_window_s':600.0}
    # Every quality tool that asks has a reviewer rule; a customer audience's excludes the requester.
    # The set and fixture publications ask nothing; the client's build approval authorizes them.
    raw['policy']['approvals'].update({name:{'reviewers':{'role':'supervisor',**({'not_requester':True} if case=='candidate' else {})}}
        for name in ('transition_quality_case','publish_quality_change')})
    deployment = client.deploy.model_dump(mode='json')
    deployment['identity']['tokens'][0].update(roles=['supervisor'])
    deployment['identity']['tokens'][0]['scopes'].append('workspace.propose')
    client = replace(client,spec=AgentSpec.model_validate(raw),deploy=DeploySpec.model_validate(deployment))
    if composition is not None:
        selected = composition.client
        identity = client.deploy.identity
        if 'client' in selected.spec.policy.roles:
            # The shipped client-role ceiling (the brain): the fixed offline actor is also its client reviewer.
            token = identity.tokens[0].model_copy(update={'roles':('client','supervisor')})
            identity = identity.model_copy(update={'tokens':(token,*identity.tokens[1:])})
        client = replace(selected,deploy=selected.deploy.model_copy(update={'identity':identity}))
    products = ProductServices(directory/'products')
    # Wrap the harness's CURRENT opener: a catalogue run installs its own (memory/exec hosts see
    # the opened kernel through it), and replacing it with the bare open_kernel would hide that.
    from agentogami.testing.reference import harness as reference_harness
    # A repeated case in one patch context must not stack our own wrappers (each would force its own products).
    opener = getattr(reference_harness.open_kernel, '_wraps_opener', reference_harness.open_kernel)
    @asynccontextmanager
    async def wired(*args,**kwargs):
        async with opener(*args,**{**kwargs, 'products': products}) as kernel:
            yield kernel
    wired._wraps_opener = opener
    patch.setattr('agentogami.testing.reference.harness.open_kernel',wired)
    harness = ReferenceKernel(schema,client=client,
        **({} if composition is None else {'catalog':composition.composer._catalog}))
    harness.principal = harness.principal.model_copy(update={
        'scopes':frozenset({'tasks.read','tasks.write','workspace.propose'})})
    active,calls,actions,witnesses = {},[],[],[]
    if case=='policy':
        original_publish = QualityService.publish
        async def revoke_policy(service,action,**kwargs):
            from agentogami.contracts import PolicyApprovalSpec, ReviewersSpec
            from agentogami.kernel.policy import scope_of
            from agentogami.kernel.policy.revisions import record_revision
            revised=client.spec.policy.model_copy(update={'approvals':{**client.spec.policy.approvals,
                'approve_quality_set':PolicyApprovalSpec(reviewers=ReviewersSpec(role='revoked-reviewer'))}})
            async with active['kernel'].host.units(scope_of(harness.principal)) as uow:
                await record_revision(uow,harness.client_id,revised,author='offline-policy-owner',
                    effective_at=harness.clock())
            return await original_publish(service,action,**kwargs)
        patch.setattr(QualityService,'publish',revoke_policy)
    if case=='rollback':
        from agentogami.kernel.state.namespaces import _NamespaceTransaction
        original_insert = _NamespaceTransaction.insert
        async def fail_manifest(transaction,table,values):
            if transaction._store._capability=='quality' and table=='versions' and values.get('kind')=='set':
                raise RuntimeError('injected failure after case insert before manifest')
            return await original_insert(transaction,table,values)
        patch.setattr(_NamespaceTransaction,'insert',fail_manifest)
    async def snapshot(kernel,wid):
        result = {}
        async with kernel.host.engine.connect() as conn:
            for name,item in quality_tables().items():
                result[name] = [dict(row) for row in (await conn.execute(select(item.table).where(
                    item.table.c.client_id==harness.client_id,item.table.c.workspace_id==wid))).mappings()]
        return result
    if case=='lost':
        method = ('transition_case' if fixture.spec.name=='transition_quality_case' else
            'publish' if fixture.spec.name.startswith('approve_') or fixture.spec.name=='publish_quality_change'
            else 'stage')
        original = getattr(QualityService,method)
        async def observe(service,action,**kwargs):
            if action.prepared.tool!=fixture.spec.name:
                return await original(service,action,**kwargs)
            calls.append('send')
            actions.append(action)
            assert any(r[4].prepared==action.prepared and r[4].idempotency_key==action.idempotency_key
                for r in redemptions), 'quality effect lacks its exact redeemed token'
            result = await original(service,action,**kwargs)
            rows = await snapshot(active['kernel'],active['wid'])
            if not witnesses:
                witnesses.append(rows)
                if cancel:
                    kernel=active['kernel']
                    async with open_kernel(kernel.host,kernel.client,http_client=kernel.http_client,
                            clock=harness.clock,products=products) as remote:
                        await remote.runtime.cancel(action.prepared.call_key[0],harness.principal)
                from agentogami.testing.fakes.connector import ResponseLost
                raise ResponseLost('quality reply lost after independently witnessed COMMIT')
            assert rows==witnesses[0]
            return result
        patch.setattr(QualityService,method,observe)

    async def drive(kernel):
        active['kernel']=kernel
        built = await kernel.composer.assemble(kernel.spec_ref)
        tools,_ = kernel.composer._assembled_tools(kernel.spec_ref,engine=built.engine)
        if case in {'composition','candidate'}:
            return SimpleNamespace(client=client,composer=kernel.composer,spec_ref=kernel.spec_ref,
                bindings=tools,engine=built.engine)
        wid = active['wid'] = products.create(harness.principal)
        token = (await kernel.host.secrets.resolve(client.deploy.identity.tokens[0].token)).reveal()
        app = create_app(kernel,await authenticator_for(kernel),products=products)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://quality.test',
                headers={'Authorization':'Bearer '+token}) as api:
            async def start(tool,args,*,session=None):
                if session is None:
                    response = await api.post('/api/sessions/brain:'+wid+'/runs',
                        json={'input':'Prepare the evaluation','request_key':uuid4().hex,'mode':'work'})
                    assert response.status_code==202,response.text
                    run = response.json()['run_id']
                else:
                    from agentogami.hosts.workspace_sessions import owned_workspace
                    workspace=await owned_workspace(products,kernel.host.units,harness.principal,'brain:'+wid)
                    runtime=getattr(kernel.runtime,'default',kernel.runtime)
                    run=await runtime._start_authenticated(harness.principal,session,'Prepare the evaluation',
                        uuid4().hex,mode='work',_workspace=workspace)
                harness._scripts[run]=((tool,args),)
                [lease] = await kernel.runtime.claim('quality-proof',1)
                assert lease.run_id==run
                try:
                    await kernel.runtime.execute(lease)
                except GuardViolation as error:
                    if case not in {'stale','foreign','policy','feedback'}:
                        raise
                    active['refusal']=str(error)
                return run
            async def approve(run):
                pending = (await api.get('/api/approvals')).json()
                matching = [a for a in pending if a['run_id']==run]
                assert matching, f"no pending approval for {name}: the spec lists no reviewer rule"
                [approval] = matching
                response = await api.post('/api/approvals/'+approval['approval_id'],
                    json={'decision':'approve','revision':approval['revision']})
                assert response.status_code==200,response.text
                [lease]=await kernel.runtime.claim('quality-approved-proof',1)
                try:
                    await kernel.runtime.execute(lease)
                except GuardViolation as error:
                    if case not in {'stale','foreign','policy'}:
                        raise
                    active['refusal']=str(error)
            name = fixture.spec.name if fixture is not None else 'approve_quality_set'
            kind = name.rsplit('_',1)[1]
            args = {'workspace_id':wid,'draft_id':'proof','expected_revision':None,
                'payload':{'cases':[CASE],'settings':{}} if kind=='set' else FIXTURE}
            if name=='propose_cases':
                args = {'workspace_id':wid,'draft_id':'proof','expected_revision':None,
                    'sources':[],'tiles':['status']}
            setup = []
            async def built(run_id):
                # A set or fixture is published under the client's approval of the committed build.
                from agentogami.testing.quality_build import commit_build
                await commit_build(kernel,products,harness.principal,wid,run_id,profile='act',register=False)
                async with kernel.host.engine.connect() as conn:
                    return (await conn.execute(select(tables.operations.c.approval_id).where(
                        tables.operations.c.client_id==harness.client_id,
                        tables.operations.c.tool=='brain.build_agent'))).scalar_one()
            if name=='publish_quality_change':
                # option T: the build's first set is published under the build approval; the change is the next.
                publication = {'workspace_id':wid,'draft_id':'proof','expected_revision':None,
                    'payload':{'cases':[CASE],'settings':{}}}
                setup.append(await start('stage_quality_set',publication))
                active['build_approval'] = await built(setup[0])
                setup.append(await start('approve_quality_set',{**publication,'expected_revision':0}))
                # review 1 of fix/live-round1b: a change keeps every published case it does not name, so the edit names CASE
                from agentogami.capabilities.quality.models import digest, normalize_case
                changed = {'cases':[{**CASE,'expected':{'answer':'Changed'}}],'settings':{},
                           'removes':[digest(normalize_case(CASE))]}
                setup.append(await start('stage_quality_set',{**publication,'payload':changed,'expected_revision':1}))
                args = {'workspace_id':wid,'draft_id':'proof','expected_revision':2,'payload':changed,'kind':'set'}
            if name=='transition_quality_case':
                from agentogami.capabilities.quality.tables import versions
                publication = {'workspace_id':wid,'draft_id':'proof','expected_revision':None,
                    'payload':{'cases':[CASE],'settings':{}}}
                setup.append(await start('stage_quality_set',publication))
                active['build_approval'] = await built(setup[0])
                published = await start('approve_quality_set',{**publication,'expected_revision':0})
                setup.append(published)
                async with kernel.host.engine.connect() as conn:
                    original_case = dict((await conn.execute(select(versions).where(
                        versions.c.client_id==harness.client_id,versions.c.workspace_id==wid,
                        versions.c.kind=='case'))).mappings().one())
                args = {'workspace_id':wid,'version_id':original_case['version_id'],
                    'sha256':original_case['sha256'],'expected_revision':0,'state':'quarantined'}
            if case=='feedback' and getattr(feedback,'review',False):
                # 05.55: the READ tool `review_feedback` through the real fence, and what the model was given back.
                await feedback.seed(kernel,harness,wid)
                other = products.create(harness.principal) if getattr(feedback,'review_other',False) else wid
                reviewed = await start('review_feedback',{'workspace_id':other,'limit':50})
                await feedback.reviewed(kernel,harness,wid,reviewed,harness._transports.get(reviewed),
                    await kernel.runtime.result(reviewed,harness.principal))
                return None
            if case=='feedback':
                # 05.55: the probe seeds feedback rows and returns the set payload that cites them, then observes the
                # review set after the staging and after the approval (or the refusal that rolled either back).
                args['payload'] = await feedback.seed(kernel,harness,wid)
            if name.startswith('approve_'):
                staged = await start('stage_quality_'+kind,args)
                setup.append(staged)
                active['build_approval'] = await built(staged)
                args['expected_revision']=0
                if case=='feedback':
                    await feedback.staged(kernel,harness,wid,active.get('refusal'))
                    if 'refusal' in active:
                        return active['refusal']
            # The routed host registers the root during the first admission; do it before
            # the control census so the checker stays strict (a foreign lifecycle row is still flagged).
            from agentogami.testing.workspace_registration import register_fixture_workspace
            await register_fixture_workspace(kernel.host.units,harness.principal,wid)
            from agentogami.testing.conformance.capabilities import schema_rows
            before = await schema_rows(kernel.host.engine)
            if case=='foreign':
                args={**args,'workspace_id':products.create(harness.principal)}
            if case=='stale':
                # The publication asks nothing, so the client's edit lands before it runs.
                edited={**args,'payload':{'cases':[{**CASE,'expected':{'answer':'Changed'}}],'settings':{}}}
                await start('stage_quality_set',edited,session='agent:'+wid)
            run = await start(name,args)
            if name in {'transition_quality_case','publish_quality_change'}:
                await approve(run)
            if case=='feedback':
                await feedback.approved(kernel,harness,wid,active.get('refusal'),run)
                return active.get('refusal')
            if case in {'stale','rollback','foreign','policy'}:
                rows=await snapshot(kernel,wid)
                assert not rows['versions'], 'unapproved/stale/partial quality version escaped'
                assert rows['drafts'][0]['state']=='draft'
                assert rows['drafts'][0]['revision']==(1 if case=='stale' else 0)
                async with kernel.host.engine.connect() as conn:
                    ops=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                if case=='foreign':
                    # Another workspace's id is refused by name when the call is prepared: no operation is admitted,
                    # and the model reads the refusal (before, the body's check raised and the operation failed)
                    from agentogami.capabilities.quality.workspace_arg import OTHER_WORKSPACE
                    transport=harness._transports.get(run)
                    shown='' if transport is None or not transport.requests else transport.requests[-1].body.decode('utf-8')
                    assert not ops and OTHER_WORKSPACE in shown, (ops, shown[-2000:])
                    return rows
                [op]=ops
                assert op['status'] in {'failed','unknown'}, op['status']
                if case=='stale':
                    # P8: the stale draft is the call meeting the current state: a no-effect named refusal the model read
                    transport=harness._transports.get(run)
                    shown=active.get('refusal') or ('' if transport is None or not transport.requests
                                                    else transport.requests[-1].body.decode('utf-8'))
                    assert 'quality approval differs from current draft: draft' in shown, shown
                    assert op['status']=='failed', op['status']
                if case=='policy':
                    # A policy that asks for a card on a set publication contradicts the build approval's authority.
                    assert active['refusal']=='quality publication policy refused'
                return rows
            assert len(witnesses)==1 and await snapshot(kernel,wid)==witnesses[0]
            assert calls==(['send'] if cancel else ['send','send'])
            assert all(a.prepared==actions[0].prepared and a.idempotency_key==actions[0].idempotency_key for a in actions)
            async with kernel.host.engine.connect() as conn:
                op=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one()
                approvals=(await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id==run))).mappings().all()
                attempts=(await conn.execute(select(tables.outbox_events).where(tables.outbox_events.c.run_id==run,
                    tables.outbox_events.c.type=='operation.attempt'))).mappings().all()
            ids=tuple(row['attempt_id'] for row in attempts)
            assert len(set(ids))==len(calls)
            assert op['status']==('unknown' if cancel else 'succeeded')
            if fixture.spec.name=='publish_quality_change':
                # option T: the change has the client's own exact card; its new set version names that card, and the
                # build's first version keeps the build approval.
                assert len(approvals)==1 and approvals[0]['status']=='consumed' and approvals[0]['decided_by']=='u1'
                sets = {row['approval_id'] for row in witnesses[0]['versions'] if row['kind']=='set'}
                assert sets=={active['build_approval'],approvals[0]['approval_id']}, sets
            elif fixture.spec.name.startswith('approve_'):
                # No card of its own; every published version names the client's build approval.
                assert not approvals and witnesses[0]['versions']
                assert all(row['approval_id']==active['build_approval'] for row in witnesses[0]['versions'])
            elif fixture.spec.name=='transition_quality_case':
                assert len(approvals)==1 and approvals[0]['status']=='consumed' and approvals[0]['decided_by']=='u1'
                [changed] = [row for row in witnesses[0]['versions'] if row['kind']=='case']
                assert changed=={**original_case,'state':'quarantined','revision':1}
                from agentogami.capabilities.quality.service import draft_key
                [receipt] = [row for row in witnesses[0]['drafts'] if row['draft_key']==
                    draft_key(wid,'case_transition',actions[0].prepared.op_id)]
                assert receipt['payload']=={'args':args,'op_id':actions[0].prepared.op_id,
                    'idempotency_key':actions[0].idempotency_key,'approval_id':approvals[0]['approval_id']}
            else:
                assert not approvals and not witnesses[0]['versions']
            after=await schema_rows(kernel.host.engine)
            # Compare every other row/table. Only exact independently witnessed
            # owned quality rows and this operation/approval are accounted for.
            for name in quality_tables():
                table='cap_quality.'+name
                for census in (before,after):
                    census[table]={k:v for k,v in census[table].items() if not (
                        v['client_id']==harness.client_id and v['workspace_id']==wid)}
            for name,expected in (('operations',[dict(op)]),('approvals',[dict(a) for a in approvals])):
                delta=set(after[name])-set(before[name])
                assert len(delta)==len(expected) and all(after[name][k] in expected for k in delta)
                after[name]={k:v for k,v in after[name].items() if k not in delta}
            inspected=await kernel.runtime.inspect(run,harness.operator)
            budget_keys=frozenset((key.kind.value,key.key,key.period,
                '*' if key.kind.value=='deployment' else harness.principal.tenant_id)
                for key in kernel.budget.scope_keys(inspected.run))
            from agentogami.testing.conformance.tasks import _check_fixture_control
            _check_fixture_control(before,after,runs=(*setup,run),client_id=harness.client_id,
                tenant_id=harness.principal.tenant_id,budget_keys=budget_keys)
            result=await kernel.runtime.result(run,harness.principal)
            assert result.status is (RunStatus.NEEDS_RECONCILIATION if cancel else RunStatus.COMPLETED)
            from agentogami.testing.lost_response import ToolLostResponseEvidence,_PROOF_AUTHORITY,_proof_facts
            proof=ToolLostResponseEvidence(fixture.spec.effect.name,op['status'],tuple(calls),1,ids,run,
                result.status.value,cancel,composition,fixture)
            proof = replace(proof,_seal=(_PROOF_AUTHORITY,_proof_facts(proof)))
            if _conformance:
                from agentogami.kernel.policy import scope_of
                from agentogami.testing.census.models import model_census
                requests = 0
                for run_id, transport in harness._transports.items():
                    census = await model_census(kernel.host.units, scope_of(harness.principal), run_id, transport)
                    assert census.mismatches() == [], "quality fixture model/admission census differs"
                    requests += len(census.http_requests)
                return SimpleNamespace(proof=proof, requests=requests)
            return proof
    async def scenario(kernel):
        if fixture is None:
            return await drive(kernel)
        surface=kernel.composer._assembled_surface(kernel.spec_ref)
        assert surface.callbacks[fixture.spec.name] is fixture.callback
        binding=kernel.composer._quality.bind(surface.registry,kernel.spec_ref)
        store=binding.store(NamespaceStore('quality',quality_tables(),units=kernel.host.units,
            fence=binding.mutation_fence(),authority=namespace_context,_fence_reads=True))
        with ExitStack() as stack:
            for item in surface.fixtures:
                if type(item) is QualityLostResponseFixture:
                    stack.enter_context(fixture_setup(item, store=store))
            return await drive(kernel)
    return harness._drive(scenario)


def quality_lost_response(composition,schema,fixture,*,cancel,_conformance=False):
    if fixture.spec.name=='edit_candidate':
        from agentogami.testing.quality_candidates import candidate_lost_response
        return candidate_lost_response(composition,schema,fixture,cancel=cancel)
    if fixture.spec.name=='approve_scaffold_tool':
        from agentogami.testing.scaffold_registration import scaffold_registration_lost_response
        return scaffold_registration_lost_response(composition,schema,fixture,cancel=cancel)
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import pytest
    from agentogami.testing.lost_response import _checked_contributions
    with TemporaryDirectory(prefix='b0495-') as directory, pytest.MonkeyPatch.context() as patch:
        with _checked_contributions(composition) as redemptions:
            return native_quality_case(schema,Path(directory),patch,case='lost',composition=composition,
                fixture=fixture,redemptions=redemptions,cancel=cancel,_conformance=_conformance)
