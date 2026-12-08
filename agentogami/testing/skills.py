"""04.24: actual host/provenance/owner approval and immutable publication driver."""
from types import SimpleNamespace
from agentogami.testing.fixture_harness import fixture_setup

PROSE = '''---\nname: report\ndescription: Produce a report\n---\nRun the report in the sandbox.\n'''

def native_skill_case(pg_schema, tmp_path, monkeypatch, *, case='owner', composition=None, fixture=None, redemptions=None, cancel=False):
    from contextlib import asynccontextmanager
    from dataclasses import replace
    import json
    from uuid import uuid4
    import httpx
    from sqlalchemy import select
    from agentogami.contracts import AgentSpec, ExecLimits
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.api import create_app
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.skill_packages import SkillPackageStore
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.compose import DeploySpec
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    from agentogami.kernel.state import tables
    from agentogami.testing.reference.harness import ReferenceKernel
    from agentogami.testing.tasks import fixture_client

    shared = case.startswith('shared')
    client = fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(audience='internal')
    raw['capabilities']['exec'] = {'timeout_s': 20.0}
    raw['policy']['approvals']['propose_skill'] = {'reviewers': {'role': 'supervisor'}}
    if shared:
        raw['capabilities']['ver'] = {'idempotency_window_s':600.0}
        raw['policy']['approvals']['create_task'] = {'reviewers':{'role':'supervisor'}}
        raw['policy']['approvals']['open_pr'] = {'reviewers':{'role':'supervisor'}}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0].update(roles=['supervisor'], client_staff=True)
    if case=='other-reviewer':
        for token in deploy['identity']['tokens']:
            if token['user']=='reviewer-1':
                token['client_staff']=True
    if shared:
        deploy['identity']['tokens'][0]['scopes'].append('code.publish')
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    if composition is not None:
        client = replace(composition.client, deploy=composition.client.deploy.model_copy(update={'identity':client.deploy.identity}))
    products = ProductServices(tmp_path / 'products')
    digest = 'sha256:'+'a'*64
    sandbox = TaskSandboxHost(image_digest=digest, image='python@'+digest, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=20.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    @asynccontextmanager
    async def wired(*args, **kwargs):
        async with open_kernel(*args, **{**kwargs, 'products': products}, _task_sandbox=sandbox,
                **({} if not shared else {'_pr_provision':provision})) as kernel:
            yield kernel
    monkeypatch.setattr('agentogami.testing.reference.harness.open_kernel', wired)
    harness = ReferenceKernel(pg_schema, client=client,
        **({} if composition is None else {'catalog':composition.composer._catalog}))
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    if shared:
        import hashlib
        from agentogami.contracts import Scope
        from agentogami.hosts.pr_provision import ProvisionSource
        harness.principal = harness.principal.model_copy(update={'scopes':harness.principal.scopes|{'code.publish'}})
        policy = {'id':7,'target':'branch','source_type':'Repository','source':'owner/playbooks',
            'enforcement':'active','conditions':{'ref_name':{'include':['refs/heads/main'],'exclude':[]}},
            'rules':[{'type':'update','parameters':{'update_allows_fetch_and_merge':False}}],'bypass_actors':[]}
        record = {'version':1,'client_id':harness.client_id,'tenant_id':'t1','repository':'owner/playbooks',
            'repository_id':17,'actor_id':42,'credential':{'secret':'offline/skill-publisher'},
            'credential_version':'v1','credential_sha256':hashlib.sha256(b'offline-credential').hexdigest(),
            'selected_repository_ids':[17],'grants':{'metadata':'read','contents':'write','pull_requests':'write'},
            'verified_at':int(harness.clock().timestamp())-1,'valid_until':int(harness.clock().timestamp())+600,
            'credential_expires_at':int(harness.clock().timestamp())+3600,'operator_subject':'offline-operator',
            'evidence_ref':'offline-fixture','author_name':'Owner','author_email':'owner@example.test',
            'main_policy':policy,'bypass_exclusions':[]}
        path = tmp_path/'operator.json'
        path.write_text(json.dumps(record),encoding='utf-8')
        provision = ProvisionSource.configured(path,scope=Scope(client_id=harness.client_id,tenant_id='t1'),
            clock=lambda:harness.clock().timestamp())
    from agentogami.hosts.skills import _BoundSkills
    original_publish = _BoundSkills.publish
    publication_errors = []
    active, calls, actions, keys = {}, [], [], set()
    async def observe(self, action):
        try:
            if case == 'lost':
                kernel = active['kernel']
                async with kernel.host.engine.connect() as conn:
                    operation = (await conn.execute(select(tables.operations).where(
                        tables.operations.c.op_id == action.prepared.op_id))).mappings().one()
                    attempts = (await conn.execute(select(tables.outbox_events).where(
                        tables.outbox_events.c.run_id == action.prepared.call_key[0],
                        tables.outbox_events.c.type == 'operation.attempt'))).mappings().all()
                calls.append('send')
                assert operation['status'] == 'admitted' and len(attempts) == len(calls)
                assert operation['digest'] == action.prepared.digest
                assert any(r[4].prepared == action.prepared and r[4].idempotency_key == action.idempotency_key
                           for r in redemptions), 'skill effect lacks its exact redeemed token'
                actions.append(action)
            result = await original_publish(self, action)
            if case == 'lost':
                keys.add(action.idempotency_key)
                # Independent file-store read after the authoritative pointer
                # replacement, while the core operation is still admitted.
                store = SkillPackageStore(products.owned(harness.principal, active['wid']))
                [published] = store.skill_packages(active['wid'])
                assert published['approval_id'] == action.approval_id
                assert published['files'] == dict(action.prepared.args['files'])
                if len(calls) == 1:
                    if cancel:
                        kernel = active['kernel']
                        async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                                clock=harness.clock, products=products, _task_sandbox=sandbox) as remote:
                            await remote.runtime.cancel(action.prepared.call_key[0], harness.principal)
                    from agentogami.testing.fakes.connector import ResponseLost
                    raise ResponseLost('skill reply lost after independently witnessed pointer publication')
            return result
        except Exception as error:
            publication_errors.append((type(error).__name__, str(error)))
            raise
    monkeypatch.setattr(_BoundSkills, 'publish', observe)

    async def drive(kernel):
        active['kernel'] = kernel
        tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        if case == 'composition':
            built = await kernel.composer.assemble(kernel.spec_ref)
            tools, _ = kernel.composer._assembled_tools(kernel.spec_ref, engine=built.engine)
            return SimpleNamespace(client=client, composer=kernel.composer, spec_ref=kernel.spec_ref,
                bindings=tools, engine=built.engine)
        assert 'propose_skill' in {t.name for t in tools}, 'native approved skill proposal tool is missing'
        wid = products.create(harness.principal)
        active['wid'] = wid
        if case == 'lost':
            from agentogami.testing.conformance.capabilities import schema_rows
            # The routed host registers the root at first admission; do it before the census (0027).
            from agentogami.testing.workspace_registration import register_fixture_workspace
            await register_fixture_workspace(kernel.host.units,harness.principal,wid)
            before = await schema_rows(kernel.host.engine)
        owner = (await kernel.host.secrets.resolve(client.deploy.identity.tokens[0].token)).reveal()
        app = create_app(kernel, await authenticator_for(kernel), products=products)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://skill.test',
                headers={'Authorization':'Bearer '+owner}) as api:
            response = await api.post('/api/sessions/brain:'+wid+'/runs', json={
                'input':'Prepare the requested quarterly report.' if shared else 'Keep this workflow',
                'request_key':uuid4().hex, 'mode':'work'})
            assert response.status_code == 202, response.text
            run = response.json()['run_id']
            files = {'SKILL.md':PROSE, 'scripts/report.py':"print('report')\n"}
            if case=='dangerous':
                files['scripts/report.py']='rm -rf /'
            if case=='scanner-failure':
                def unavailable(*args,**kwargs):
                    raise OSError('offline scanner unavailable')
                monkeypatch.setattr('agentogami.hosts.skills.scan_skill',unavailable)
            if shared:
                from agentogami.capabilities.skills import scan_skill
                from agentogami.contracts import Scope, VerificationStatus
                from agentogami.hosts.pr_snapshot import verified_snapshot
                from agentogami.testing import tasks
                package = scan_skill('report',files)
                prefix = 'skills/proposals/report/'+package['pin'][7:]
                pin_path = prefix+'.json'
                pin_text = json.dumps({'path':prefix,'hash':package['pin'],'listed':True},sort_keys=True,separators=(',',':'))
                expected = {prefix+'/'+p:t for p,t in files.items()}
                expected[pin_path] = pin_text
                criterion = json.dumps({'gate':'artifact','path':pin_path,
                    'sha256':hashlib.sha256(pin_text.encode()).hexdigest()},sort_keys=True,separators=(',',':'))
                harness._scripts[run] = (('create_task',{**tasks.CREATE,'repository':'owner/playbooks',
                    'base_revision':'a'*40,'scope':['read_task','propose_skill','verify_task','open_pr'],
                    'done_criteria':[criterion]}),)
                async def execute(run_id):
                    [lease] = await kernel.runtime.claim('shared-skill-proof',1)
                    assert lease.run_id == run_id
                    await kernel.runtime.execute(lease)
                async def approve(run_id):
                    pending = (await api.get('/api/approvals?status=pending')).json()
                    selected = [p for p in pending if p['run_id']==run_id]
                    assert len(selected)==1, 'task-bound skill proposal did not stage for owner approval'
                    [approval] = selected
                    response = await api.post('/api/approvals/'+approval['approval_id'],json={
                        'decision':'approve','revision':approval['revision']})
                    assert response.status_code==200,response.text
                    await execute(run_id)
                await execute(run)
                await approve(run)
                [task] = (await tasks.rows(kernel,harness))['tasks']
                claim = await kernel.runtime._task_starts.claim(harness.principal,task['task_id'])
                child = await kernel.runtime._start_task(claim)
                harness._scripts[child] = (('propose_skill',{'name':'report','files':files}),)
                await execute(child)
                assert (await tasks.rows(kernel,harness))['files']==[]
                if case in {'shared-expire','shared-staff-revoked'}:
                    from agentogami.kernel.dispatch.capability import authorized_action
                    from agentogami.hosts.task_schema import files as task_files
                    from dataclasses import replace as replaced
                    original_units = kernel.composer._skills.units
                    original_authority = kernel.composer._skills.authority
                    injected = {'done':False}
                    class CurrentAuthority:
                        async def current(self,*args):
                            current=await original_authority.current(*args)
                            if current is not None and injected['done'] and case=='shared-staff-revoked':
                                return replaced(current,client_staff=False)
                            return current
                    @asynccontextmanager
                    async def changed_before_commit(scope):
                        async with original_units(scope) as uow:
                            async def change():
                                action=authorized_action()
                                if (injected['done'] or action is None or action.prepared.tool!='propose_skill'
                                        or action.prepared.call_key[0]!=child):
                                    return
                                saved=(await uow.session.execute(select(task_files.c.file_id).where(
                                    task_files.c.client_id==scope.client_id,task_files.c.tenant_id==scope.tenant_id,
                                    task_files.c.write_key=='skill:'+action.idempotency_key))).first()
                                if saved is None:
                                    return
                                injected['done']=True
                                if case=='shared-expire':
                                    actual=await uow.runs.get(child)
                                    harness.clock.advance((actual.lease_expires_at-harness.clock()).total_seconds()+1)
                            uow.before_commit(change)
                            yield uow
                    kernel.composer._skills.units=changed_before_commit
                    kernel.composer._skills.authority=CurrentAuthority()
                    try:
                        await approve(child)
                    except Exception:
                        assert injected['done'], 'failure happened before the tested commit barrier'
                    assert injected['done'], 'the real file transaction never reached the tested barrier'
                    assert (await tasks.rows(kernel,harness))['files']==[], 'late skill publication crossed the current authority barrier'
                    return
                if case=='shared-busy':
                    # reference run 9's bound: the task-bound publication's first unit (`_SkillTaskStore._fence`,
                    # exclusive policy lock) meets a holder before any intent, blob or files row: a no-effect failure.
                    import agentogami.hosts.skill_task as skill_task_host
                    from agentogami.testing.lock_busy import contended
                    seen=[]
                    monkeypatch.setattr(skill_task_host,'lock_exclusive',
                        contended(skill_task_host.lock_exclusive,harness.client_id,seen=seen))
                    await approve(child)
                    async with kernel.host.engine.connect() as conn:
                        op=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==child,
                            tables.operations.c.tool=='propose_skill'))).mappings().one()
                    assert len(seen)==1 and seen[0] is not None, 'the task publication never met the held lock'
                    assert op['status']=='failed', (op['status'],publication_errors)
                    assert 'busy' in op['receipt']['model_result']
                    assert (await tasks.rows(kernel,harness))['files']==[]
                    ended=await kernel.runtime.result(child,harness.principal)
                    # The task's small budget may end the child after the refusal; it never waits on reconciliation.
                    assert ended.status.value!='needs_reconciliation' and ended.unresolved_operations==(), ended
                    return
                await approve(child)
                current = (await tasks.rows(kernel,harness))['files']
                assert {f['path'] for f in current}==set(expected)
                assert len({f['files_revision'] for f in current})==1
                assert SkillPackageStore(products.owned(harness.principal,wid)).skill_packages(wid)==()
                checked = await tasks.admit(harness,kernel,(('verify_task',{'task':task['task_id']}),),
                    session='skill-verify-'+uuid4().hex,key=uuid4().hex)
                await tasks.execute(harness,kernel,checked)
                assert (await kernel.runtime.result(checked,harness.principal)).verification_status is VerificationStatus.PASSED
                async with kernel.host.units(Scope(client_id=harness.client_id,tenant_id='t1')) as uow:
                    snapshot = await verified_snapshot(kernel.composer._verification,uow,harness.principal,
                        task['task_id'],spec_ref=kernel.spec_ref)
                assert dict(snapshot.files)=={p:t.encode() for p,t in expected.items()}
                assert snapshot.proof['repository']=='owner/playbooks' and snapshot.proof['base_revision']=='a'*40
                assert snapshot.proof['owner_subject_id']=='u1'
                assert 'open_pr' in {t.name for t in tools} and kernel.composer._pr.source is provision
                return
            harness._scripts[run] = (('propose_skill', {'name':'report','files':files}),)
            [lease] = await kernel.runtime.claim('skill-stage', 1)
            await kernel.runtime.execute(lease)
            store = SkillPackageStore(products.owned(harness.principal, wid))
            assert store.skill_packages(wid) == (), 'unapproved proposal became visible'
            if case in {'dangerous','scanner-failure'}:
                pending=(await api.get('/api/approvals?status=pending')).json()
                assert not [a for a in pending if a['run_id']==run]
                async with kernel.host.engine.connect() as conn:
                    rows=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                    messages=(await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id==run))).scalars().all()
                assert rows==[] and publication_errors==[]
                assert any(p.get('part_kind')=='tool-return' and p.get('tool_name')=='propose_skill'
                    for message in messages for p in message.get('parts',[])), 'scanner refusal was not retained'
                return
            async with kernel.host.engine.connect() as conn:
                operation = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run))).mappings().one()
            assert operation['status'] == 'awaiting_approval'
            assert operation['args'] == {'name':'report','files':files}
            assert operation['resource_key'] == 'skill:workspace:'+wid+':report'
            pending = (await api.get('/api/approvals?status=pending')).json()
            [approval] = [a for a in pending if a['run_id'] == run]
            options={}
            if case=='other-reviewer':
                [reviewer_ref]=[t.token for t in client.deploy.identity.tokens if t.user=='reviewer-1']
                reviewer_token=(await kernel.host.secrets.resolve(reviewer_ref)).reveal()
                options={'headers':{'Authorization':'Bearer '+reviewer_token}}
            response = await api.post('/api/approvals/'+approval['approval_id'], json={
                'decision':'approve','revision':approval['revision']},**options)
            assert response.status_code == 200, response.text
            [lease] = await kernel.runtime.claim('skill-approved', 1)
            if case=='busy':
                # reference run 9's bound: the publication's exclusive policy lock meets a holder; the refusal
                # comes before any package byte, so a retryable no-effect failure, never an UNKNOWN operation.
                import agentogami.hosts.skills as skills_host
                from agentogami.testing.lock_busy import contended
                seen=[]
                monkeypatch.setattr(skills_host,'lock_exclusive',
                    contended(skills_host.lock_exclusive,harness.client_id,seen=seen))
                await kernel.runtime.execute(lease)
                async with kernel.host.engine.connect() as conn:
                    op=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one()
                assert len(seen)==1 and seen[0] is not None, 'the publication never met the held lock'
                assert op['status']=='failed', (op['status'],publication_errors)
                assert 'busy' in op['receipt']['model_result']
                assert store.skill_packages(wid)==()
                assert (await kernel.runtime.result(run,harness.principal)).status.value=='completed'
                return
            if case=='other-reviewer':
                from agentogami.contracts import GuardViolation
                try:
                    await kernel.runtime.execute(lease)
                except GuardViolation as refused:
                    assert 'staff owner' in str(refused)
            else:
                await kernel.runtime.execute(lease)
            packages = store.skill_packages(wid)
            if case=='other-reviewer':
                assert packages==() and publication_errors
                assert all('staff owner' in error for _,error in publication_errors)
                return
            assert len(packages) == 1, publication_errors
            [package] = packages
            assert package['name'] == 'report' and package['files'] == files
            assert skill_tree_pin(store.skill_package_root(wid, 'report')) == package['pin']
            assert package['approval_id'] == approval['approval_id']
            # Only explicit reviewed configuration opts a composed agent into
            # this package. Publication does not mutate a running AgentSpec.
            assert client.spec.skills == ()
            assert 'unit-only' not in json.dumps(package)
            if case == 'lost':
                from agentogami.testing.conformance.tasks import _check_fixture_control
                from agentogami.testing.lost_response import ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts
                async with kernel.host.engine.connect() as conn:
                    op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one()
                    approved = (await conn.execute(select(tables.approvals).where(tables.approvals.c.approval_id==op['approval_id']))).mappings().one()
                    attempts = (await conn.execute(select(tables.outbox_events).where(
                        tables.outbox_events.c.run_id==run,tables.outbox_events.c.type=='operation.attempt')
                        .order_by(tables.outbox_events.c.seq))).mappings().all()
                # Reuse canonical B3's class rule: cancellation forbids an
                # idempotent mutation resend. It remains UNKNOWN and blocks
                # the resource, even when its file-store receipt is observable.
                expected_calls=['send'] if cancel else ['send','send']
                assert op['status'] == ('unknown' if cancel else 'succeeded'), publication_errors
                assert calls == expected_calls and len(keys) == 1 and len(actions) == len(expected_calls)
                assert all(a.prepared==actions[0].prepared for a in actions)
                assert approved['status'] == 'consumed' and approved['decided_by'] == 'u1'
                assert len(list(store.skill_package_root(wid,'report').parent.glob('*.json'))) == 1
                ids = tuple(a['attempt_id'] for a in attempts)
                assert len(set(ids)) == len(expected_calls)
                after = await schema_rows(kernel.host.engine)
                for name, expected in (('operations',[dict(op)]),('approvals',[dict(approved)])):
                    delta = set(after[name])-set(before[name])
                    assert len(delta)==1 and all(after[name][k] in expected for k in delta)
                    after[name] = {k:v for k,v in after[name].items() if k not in delta}
                inspected = await kernel.runtime.inspect(run,harness.operator)
                budget_keys=frozenset((k.kind.value,k.key,k.period,
                    '*' if k.kind.value=='deployment' else harness.principal.tenant_id)
                    for k in kernel.budget.scope_keys(inspected.run))
                _check_fixture_control(before,after,runs=(run,),client_id=harness.client_id,
                    tenant_id=harness.principal.tenant_id,budget_keys=budget_keys)
                result = await kernel.runtime.result(run,harness.principal)
                from agentogami.contracts import RunStatus
                assert result.status is (RunStatus.NEEDS_RECONCILIATION if cancel else RunStatus.COMPLETED)
                if cancel:
                    assert op['op_id'] in result.unresolved_operations and inspected.run.cancel_requested
                    # The fixture host chooses the original registered runtime
                    # and owner-checks the same workspace for a distinct session.
                    # This isolates the kernel resource block from designed-agent
                    # routing; no state rows or recovery outcomes are patched.
                    from agentogami.hosts.workspace_sessions import owned_workspace
                    workspace=await owned_workspace(products,kernel.host.units,harness.principal,'brain:'+wid)
                    original_runtime=getattr(kernel.runtime,'default',kernel.runtime)
                    blocked=await original_runtime._start_authenticated(harness.principal,
                        'agent:'+wid,'Keep this workflow',uuid4().hex,mode='work',_workspace=workspace)
                    harness._scripts[blocked]=( ('propose_skill',{'name':'report','files':files}), )
                    [lease]=await kernel.runtime.claim('skill-blocked-resource',1)
                    await kernel.runtime.execute(lease)
                    pending=(await api.get('/api/approvals?status=pending')).json()
                    for asking in [a for a in pending if a['run_id']==blocked]:
                        approved_response=await api.post('/api/approvals/'+asking['approval_id'],json={
                            'decision':'approve','revision':asking['revision']})
                        assert approved_response.status_code==200,approved_response.text
                        [lease]=await kernel.runtime.claim('skill-blocked-approved',1)
                        await kernel.runtime.execute(lease)
                    async with kernel.host.engine.connect() as conn:
                        sent=(await conn.execute(select(tables.outbox_events.c.event_id).where(
                            tables.outbox_events.c.run_id==blocked,tables.outbox_events.c.type=='operation.attempt'))).all()
                        messages=(await conn.execute(select(tables.messages.c.payload).where(
                            tables.messages.c.run_id==blocked))).scalars().all()
                    assert not sent and calls==expected_calls
                    assert 'resource is blocked pending reconciliation' in str(messages)
                    assert len(store.skill_packages(wid))==1
                proof=ToolLostResponseEvidence(fixture.spec.effect.name,op['status'],tuple(calls),1,ids,run,
                    result.status.value,cancel,composition,fixture)
                return replace(proof,_seal=(_PROOF_AUTHORITY,_proof_facts(proof)))
    async def scenario(kernel):
        if fixture is None:
            return await drive(kernel)
        surface = kernel.composer._assembled_surface(kernel.spec_ref)
        assert surface.callbacks['propose_skill'] is fixture.callback
        assert any(f is fixture for f in surface.fixtures)
        with fixture_setup(fixture, binding=kernel.composer._skills.bind(surface.registry,kernel.spec_ref,
                idempotency_window_s=client.spec.capabilities['tasks']['idempotency_window_s'])):
            return await drive(kernel)
    return harness._drive(scenario)


def skill_lost_response(composition, schema, fixture, *, cancel):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import pytest
    from agentogami.testing.lost_response import _checked_contributions
    with TemporaryDirectory(prefix='b0424-') as directory, pytest.MonkeyPatch.context() as patch:
        with _checked_contributions(composition) as redemptions:
            return native_skill_case(schema,Path(directory),patch,case='lost',composition=composition,
                fixture=fixture,redemptions=redemptions,cancel=cancel)
