"""05.20: one declared scaffold EXECUTE and exact prepared source snapshot."""
from types import SimpleNamespace
import pytest
from test_api import api_db

from agentogami.capabilities.exec.descriptor import ExecDescriptor
from agentogami.contracts import EffectClass


def test_0520_scaffold_declares_execute_only_with_trusted_host_binding():
    descriptor = ExecDescriptor()
    context = SimpleNamespace(config=SimpleNamespace(timeout_s=20.0), _pr=None,
        _skills=None, _installer=False, _scaffold=True)
    tools = {binding.spec.name: binding for binding in descriptor.build(context).tools}
    assert 'test_scaffold' in tools, 'trusted scaffold binding must contribute governed EXECUTE'
    tool = tools['test_scaffold'].spec
    assert tool.effect is EffectClass.EXECUTE
    assert tool.scopes == frozenset({'tools.execute'})
    assert tool.input_model.model_validate({'task':'task-1','name':'example','version':1}).version == 1
    context._scaffold = False
    assert 'test_scaffold' not in {binding.spec.name for binding in descriptor.build(context).tools}


def test_0520_scaffold_capture_binds_raw_files_owner_and_current_version(tmp_path):
    from brain.ext.scaffold import scaffold_tool
    from brain.ext.workspace import WorkspaceStore
    from agentogami.hosts.product import ProductServices
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts import scaffold_execution
    import hashlib
    import pytest
    from agentogami.contracts import GuardViolation

    capture = getattr(scaffold_execution, 'capture', None)
    assert callable(capture), 'scaffold preparation must capture exact owned source bytes'
    principal = Principal(client_id='c', tenant_id='t', subject_id='owner', kind=PrincipalKind.USER,
        scopes=frozenset({'tools.execute'}))
    products = ProductServices(tmp_path, workspaces=WorkspaceStore(tmp_path))
    wid = products.create(principal)
    store = products.owned(principal, wid)
    manifest = dict(name='example', version=1, purpose='test', side_effects=False,
        secret_refs=[], egress=[], dependencies=[], reads=[], writes=[], traces_to=[])
    scaffold_tool(store, wid, 'example', 'def double(value): return value * 2\n',
        'def test_happy(): assert double(2) == 4\ndef test_reject_bad(): assert double(0) == 0\n', manifest)
    first = capture(products, principal, wid, 'example', 1)
    assert first['workspace_id'] == wid
    assert first['owner'] == {'client_id':'c','tenant_id':'t','subject_id':'owner'}
    for name in ('manifest.json','tool.py','test_tool.py'):
        raw = (store._find(wid)/'tools/example/v1'/name).read_bytes()
        assert first['files'][name]['sha256'] == hashlib.sha256(raw).hexdigest()
        assert first['files'][name]['content'].encode('utf-8') == raw
    assert first['egress_hosts'] == []
    (store._find(wid)/'tools/example/v1/tool.py').write_bytes(b'def double(value): return value * 3\n')
    assert capture(products, principal, wid, 'example', 1) != first
    foreign = principal.model_copy(update={'subject_id':'other'})
    with pytest.raises(Exception):
        capture(products, foreign, wid, 'example', 1)
    scaffold_tool(store, wid, 'example', 'def double(value): return value * 2\n',
        'def test_happy(): assert double(2) == 4\ndef test_reject_bad(): assert double(0) == 0\n',
        {**manifest,'version':2})
    with pytest.raises(GuardViolation, match='version'):
        capture(products, principal, wid, 'example', 1)


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('entry,attack',[('brain','success'),('studio','success'),('brain','nonzero'),
    ('brain','timeout'),('brain','bytes'),('brain','version'),('brain','task'),('brain','owner'),
    ('brain','scope'),('brain','nonstaff'),('brain','owner-publication'),('brain','witness'),
    ('brain','cancel-publication'),('brain','crash'),('brain','async-success'),('brain','async-nonzero'),
    ('brain','expiry-publication'),('brain','generator'),('brain','async-generator'),
    ('brain','returned-generator'),('brain','returned-async-generator'),
    ('brain','wrapped-generator'),('brain','wrapped-async-generator')])
def test_0520_scaffold_native_entry_is_governed_and_publishes_only_backend_truth(pg_schema, tmp_path, monkeypatch,entry,attack):
    from dataclasses import replace
    from datetime import timedelta
    from uuid import uuid4
    import pytest
    from sqlalchemy import select, update
    from agentogami.contracts import ExecLimits, GuardViolation
    from agentogami.kernel.compose import DeploySpec
    from agentogami.kernel.state import tables
    from brain.ext.scaffold import scaffold_tool
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.hosts.workspace_sessions import owned_workspace
    from agentogami.testing import tasks
    from agentogami.testing.reference.harness import ReferenceKernel
    import agentogami.testing.reference.harness as reference

    from pathlib import Path
    from agentogami.hosts.client import load_client
    client = load_client(Path(__file__).resolve().parents[2]/'clients/brain','dev')
    deploy = client.deploy.model_dump(mode='json')
    # Existing offline fake-model test budget only. Production deployment
    # budget provisioning remains explicit and is not changed by this fixture.
    deploy['budget'] = tasks.fixture_client().deploy.budget.model_dump(mode='json')
    deploy['identity'] = tasks.fixture_client().deploy.identity.model_dump(mode='json')
    for token in deploy['identity']['tokens']:
        token.update(scopes=list(client.spec.policy.roles['client']),roles=['client'],client_staff=True)
    client = replace(client, deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema, client=client)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset(client.spec.policy.roles['client'])})
    products = ProductServices(tmp_path/'workspaces')
    wid = products.create(harness.principal)
    store = products.owned(harness.principal, wid)
    manifest = dict(name='example', version=1, purpose='double values', side_effects=False,
        secret_refs=[], egress=[], dependencies=[], reads=[], writes=[], traces_to=[])
    code = 'def double(value): return value * 2\n'
    tests = 'def test_happy(): assert double(2) == 4\ndef test_reject_bad(): assert double(0) == 0\n'
    if attack == 'nonzero':
        tests = tests.replace('== 4','== 5')
    if attack.startswith('async-'):
        tests = tests.replace('def test_', 'async def test_')
        if attack == 'async-nonzero':
            tests = tests.replace('== 4','== 5')
    if attack in {'generator','async-generator'}:
        tests = tests.replace('\n','; yield 1\n')
    returned_generators = {'returned-generator','returned-async-generator',
        'wrapped-generator','wrapped-async-generator'}
    if attack in returned_generators:
        prefix = 'async ' if 'async-generator' in attack else ''
        failing_body = '\n    assert False, "deferred assertion must never silently pass"\n    yield 1\n'
        if attack.startswith('returned-'):
            tests = (prefix+'def deferred():'+failing_body+
                'def test_happy(): return deferred()\ndef test_reject_bad(): return deferred()\n')
        else:
            tests = ('def wrap(fn):\n    def wrapped(): return fn()\n    return wrapped\n'+
                '@wrap\n'+prefix+'def test_happy():'+failing_body+
                '@wrap\n'+prefix+'def test_reject_bad():'+failing_body)
    if attack == 'timeout':
        code = 'def double(value):\n    while True: pass\n'
    scaffold_tool(store,wid,'example',code,tests,manifest)
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    sandbox = TaskSandboxHost(image_digest=digest, image='python@'+digest, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0,memory_bytes=64*1024*1024,max_processes=24,
            wall_time_s=1.0 if attack == 'timeout' else 20.0,output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    original_open = reference.open_kernel
    monkeypatch.setattr(reference, 'open_kernel', lambda *a,**kw:original_open(*a,**{**kw,
        '_task_sandbox': sandbox, 'products': products}))
    from agentogami.hosts.scaffold_execution import ScaffoldExecution
    publish = ScaffoldExecution._publish
    publication = {}
    def duplicate(self,principal,action,result,check):
        saved = []
        def checked(witness):
            saved.append(witness)
            if result is not None and attack == 'cancel-publication':
                publication['loop'].call_soon_threadsafe(publication['entered'].set)
                assert publication['release'].wait(15), 'cancelled publication was not released'
            if result is not None and attack == 'owner-publication':
                import json
                path = store._find(wid)/'status.json'
                document = json.loads(path.read_bytes())
                document['principal']['subject_id']='new-owner'
                path.write_bytes(json.dumps(document).encode())
            if attack == 'witness':
                from dataclasses import replace
                for substituted in (witness.snapshot, replace(witness,seal=object()),
                        replace(witness,action=object()), replace(witness,active=False)):
                    with pytest.raises(GuardViolation):
                        check(substituted)
            publication['checking'] = result is not None
            try:
                check(witness)
            finally:
                publication['checking'] = False
        try:
            first = publish(self,principal,action,result,checked)
        finally:
            if result is not None and attack == 'cancel-publication':
                publication['loop'].call_soon_threadsafe(publication['done'].set)
        if attack == 'witness':
            assert saved and not saved[-1].active
            with pytest.raises(GuardViolation):
                check(saved[-1])
        if result is not None:
            assert publish(self,principal,action,result,check) == first
        return first
    monkeypatch.setattr(ScaffoldExecution,'_publish',duplicate)

    async def scenario(kernel):
        import asyncio
        registry = kernel.composer._entry((await kernel.composer.assemble(kernel.spec_ref)).engine).kernel.registry
        assert registry.resolve('test_scaffold') is not None, 'native composition must expose its governed scaffold action'
        session = 'brain:'+wid
        # create_app injects the product services into the routed selector (api.py:316);
        # this entry drives the selector directly, so inject the same object.
        kernel.runtime._products = products
        workspace = await owned_workspace(products, kernel.host.units, harness.principal, session)
        async def admit(script):
            rid = await kernel.runtime._start_authenticated(harness.principal, session,
                tasks.OBJECTIVE, uuid4().hex, _workspace=workspace)
            harness._scripts[rid] = script
            return rid
        created = await admit((('create_task',{**tasks.CREATE, 'scope':['read_task','test_scaffold'],
            'execution_scope':{'goal':tasks.OBJECTIVE,'image_digest':digest,'egress_hosts':[],
                'credential_refs':[],'package_index':None,
                'expires_at':(harness.clock()+(timedelta(seconds=5) if attack == 'expiry-publication'
                    else timedelta(hours=1))).isoformat()}}),))
        await tasks.execute(harness,kernel,created)
        [task] = (await tasks.rows(kernel,harness))['tasks']
        script = (('test_scaffold',{'task':task['task_id'],'name':'example','version':1}),)
        if attack == 'nonstaff':
            from dataclasses import replace as change
            current = kernel.composer._authority.current
            async def revoked(*args):
                identity = await current(*args)
                return change(identity,client_staff=False) if identity and identity.principal.subject_id==harness.principal.subject_id else identity
            monkeypatch.setattr(kernel.composer._authority,'current',revoked)
        if entry == 'studio':
            import httpx
            from agentogami.hosts.api import create_app
            from agentogami.hosts.auth import Authenticator
            import hashlib
            auth = Authenticator([(hashlib.sha256(b'offline-scaffold-user').digest(),harness.principal)],
                identities=tuple(kernel.composer._authority._identities.values()))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel,auth)),base_url='http://test') as browser:
                body = {'task':task['task_id'],'version':1,'request_key':uuid4().hex}
                path = f'/api/workspaces/{wid}/tools/example/sandbox-test'
                response = await browser.post(path,json=body,headers={'Authorization':'Bearer offline-scaffold-user'})
                assert response.status_code==202,response.text
                rid=response.json()['run_id']
                assert (await browser.post(path,json=body,headers={'Authorization':'Bearer offline-scaffold-user'})).json()['run_id']==rid
            harness._scripts[rid]=script
        else:
            rid = await admit(script)
        [lease] = await kernel.runtime.claim('scaffold-tests',1)
        await kernel.runtime.execute(lease)
        from agentogami.capabilities.exec.journal import journal
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(journal).where(journal.c.run_id==rid))).first(), 'pending approval must launch nothing'
            approvals = (await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id==rid))).mappings().all()
        if attack == 'nonstaff':
            assert not approvals and store.sandbox_report(wid,'example',1) is None
            return
        [pending] = approvals
        assert pending['status'] == 'pending'
        assert store.sandbox_report(wid,'example',1) is None
        if attack == 'bytes':
            (store._find(wid)/'tools/example/v1/tool.py').write_bytes(b'def double(value): return value * 3\n')
        if attack == 'version':
            scaffold_tool(store,wid,'example',code,tests,{**manifest,'version':2})
        if attack == 'owner':
            import json
            path = store._find(wid)/'status.json'
            document = json.loads(path.read_bytes())
            document['principal']['subject_id']='new-owner'
            path.write_bytes(json.dumps(document).encode())
        if attack in {'task','scope'}:
            from agentogami.hosts.task_schema import tasks as task_rows
            async with kernel.host.engine.begin() as conn:
                changes = {'revision':task_rows.c.revision+1} if attack=='task' else {'execution_scope_operation':None}
                await conn.execute(update(task_rows).where(task_rows.c.client_id==harness.client_id,
                    task_rows.c.task_id==task['task_id']).values(**changes))
        from agentogami.kernel.policy.decisions import ApprovalDecisions
        reviewer = await kernel.composer._authority.current(harness.client_id,'t1','reviewer-1')
        declarations,_ = kernel.composer._assembled_tools(kernel.spec_ref)
        service = ApprovalDecisions(kernel.host.units,kernel.composer._authority,tools=declarations,
            clock=harness.clock,approvals_decided=kernel.runtime.approvals_decided)
        await service.decide(pending['approval_id'],reviewer.principal,'approve',pending['revision'])
        if attack == 'expiry-publication':
            current = kernel.composer._authority.current
            reviewers = []
            async def crossing_expiry(*args):
                identity = await current(*args)
                if publication.get('checking') and args[-1] == 'reviewer-1':
                    reviewers.append(args[-1])
                    if len(reviewers) == 2:
                        # The task's scope approval is checked first. The
                        # final call approval lookup crosses only task expiry.
                        harness.clock.advance(5)
                return identity
            monkeypatch.setattr(kernel.composer._authority,'current',crossing_expiry)
        [lease] = await kernel.runtime.claim('scaffold-tests',1)
        if attack == 'crash':
            import json, subprocess, sys
            from agentogami.contracts import StateUnavailable
            original_backend = sandbox.backend
            launches = []
            checkpoints = []
            def backend(journal,**options):
                real = original_backend(journal,**options)
                async def crash(request,limits):
                    launches.append(request.op_id)
                    payload = dict(url=kernel.host.engine.url.render_as_string(hide_password=False),
                        principal=harness.principal.model_dump(mode='json'),run_id=rid,
                        generation=lease.generation,now=harness.clock().isoformat(),
                        request=request.model_dump(mode='json'),limits=limits.model_dump(mode='json'),
                        container='agentogami-exec-'+uuid4().hex,checkpoint='after')
                    worker = Path(__file__).resolve().parents[1]/'kernel/runtime/execution_journal_worker.py'
                    crashed = await asyncio.to_thread(subprocess.run,[sys.executable,'-B',str(worker)],
                        input=json.dumps(payload),text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                        timeout=45,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    assert crashed.returncode == 86, crashed.stderr
                    evidence = json.loads(crashed.stdout)
                    assert Path(evidence['origin']).resolve().is_relative_to(worker.parents[3]/'agentogami')
                    checkpoints.append(evidence['checkpoint'])
                    raise StateUnavailable(commit_unknown=True)
                real.run = crash
                return real
            monkeypatch.setattr(sandbox,'backend',backend)
            try:
                await kernel.runtime.execute(lease)
            except StateUnavailable:
                pass
            assert len(launches) == 1, 'the original admitted launch must reach its worker checkpoint'
            assert checkpoints == ['after'], 'a setup/import failure is not an abrupt committed-intent crash'
            harness.clock.advance(31)
            await kernel.runtime.recover(rid)
            assert await kernel.recovery.reconcile_admitted(rid)
            assert await kernel.recovery.reconcile_admitted(rid)
            async with kernel.host.engine.connect() as conn:
                [op] = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==rid))).mappings().all()
                [intent] = (await conn.execute(select(journal).where(journal.c.run_id==rid))).mappings().all()
            assert op['status']=='unknown' and intent['state']=='begun'
            assert launches == [op['op_id']] and not await kernel.runtime.claim('no-replay',1)
            assert store.sandbox_report(wid,'example',1) is None
            assert store.status(wid)['gates'].get('tools_tested',{}).get('state') != 'passed'
            assert not [e for e in store._events(wid) if e['type']=='sandbox_tests_passed']
            return
        if attack == 'cancel-publication':
            import threading
            from agentogami.kernel.dispatch.cancellation import CallCancellation
            publication.update(loop=asyncio.get_running_loop(),entered=asyncio.Event(),
                release=threading.Event(),done=asyncio.Event())
            requested = asyncio.Event()
            request = CallCancellation.request
            def observe(signal):
                request(signal)
                requested.set()
            monkeypatch.setattr(CallCancellation,'request',observe)
            running = asyncio.create_task(kernel.runtime.execute(lease))
            try:
                await asyncio.wait_for(publication['entered'].wait(),15)
                running.cancel()
                await asyncio.wait_for(requested.wait(),15)
            finally:
                publication['release'].set()
            await asyncio.gather(running,return_exceptions=True)
            await asyncio.wait_for(publication['done'].wait(),15)
            assert store.sandbox_report(wid,'example',1) is None
            assert not [e for e in store._events(wid) if e['type']=='sandbox_tests_passed']
            # Writer release is part of completion, including cancelled calls.
            with store.writer(wid):
                assert store.status(wid)['gates'].get('tools_tested',{}).get('state') != 'passed'
            return
        try:
            await kernel.runtime.execute(lease)
        except GuardViolation:
            if attack not in {'bytes','version','owner','task','scope','owner-publication','expiry-publication'}:
                raise
        except Exception as error:
            from starlette.exceptions import HTTPException
            if not (attack in {'owner','owner-publication'} and isinstance(error,HTTPException) and error.status_code == 404):
                raise
        async with kernel.host.engine.connect() as conn:
            operations = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==rid))).mappings().all()
            observed = (await conn.execute(select(journal).where(journal.c.run_id==rid))).mappings().all()
        if attack in {'bytes','version','owner','task','scope'}:
            assert not observed and store.sandbox_report(wid,'example',1) is None
            assert not [e for e in store._events(wid) if e['type']=='sandbox_tests_passed']
            return
        if attack == 'owner-publication':
            assert len(observed) == 1 and observed[0]['state'] == 'finished'
            assert store.sandbox_report(wid,'example',1) is None, 'ownership changed during final authority await'
            assert not [e for e in store._events(wid) if e['type']=='sandbox_tests_passed']
            return
        if attack == 'expiry-publication':
            assert len(reviewers) == 2, 'regression must reach the final awaited reviewer lookup'
            assert len(observed) == 1 and observed[0]['state'] == 'finished'
            assert store.sandbox_report(wid,'example',1) is None, 'task expired during final approval await'
            assert not [e for e in store._events(wid) if e['type']=='sandbox_tests_passed']
            return
        assert len(observed) == 1, [(op['status'],op['reason']) for op in operations]
        [op],[finished] = operations,observed
        assert op['status'] == 'succeeded', dict(op)
        assert op['approval_id'] == pending['approval_id']
        assert finished['state'] == 'finished'
        report = store.sandbox_report(wid,'example',1)
        assert report['ok'] is (attack in {'success','witness','async-success'}), report
        if attack in {'generator','async-generator'} | returned_generators:
            assert 'generator scaffold tests are unsupported' in report['stderr']
        assert report['timed_out'] is (attack == 'timeout')
        if attack in {'success','witness','async-success'}:
            assert report['exit_code'] == 0 and 'SANDBOX_TESTS_OK' in report['stdout']
        passed = [e for e in store._events(wid) if e['type']=='sandbox_tests_passed']
        assert len(passed) == (1 if attack in {'success','witness','async-success'} else 0)
        if passed:
            assert passed[0]['payload']['op_id'] == op['op_id']
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio on a client that is not the brain
def test_0520_studio_scaffold_route_authenticates_and_refuses_missing_backend(api_db, tmp_path):
    import pytest
    from test_api import ALICE, BOB, api_client, serving, on_the_host
    from wiring_harness import settings_for
    root = api_client(tmp_path)
    async def scenario():
        async with serving(settings_for(api_db,tmp_path,root),root) as api:
            wid = (await api.client.post('/api/workspaces',json={},headers=ALICE)).json()['workspace_id']
            path = f'/api/workspaces/{wid}/tools/example/sandbox-test'
            assert (await api.client.post(path,content=b'invalid')).status_code == 401
            body = {'task':'t1','version':1,'request_key':'scaffold-click-1'}
            assert (await api.client.post(path,json=body,headers=BOB)).status_code == 404
            response = await api.client.post(path,json=body,headers=ALICE)
            assert response.status_code == 503, response.text
            assert response.json()['detail'] == 'Scaffold testing is not configured on this host'
    on_the_host(root,scenario())


def test_0520_packaged_brain_uses_operator_without_ambient_execution_or_delegation():
    from brain.kernel import brain_agentspec
    from agentogami.contracts import Profile
    spec = brain_agentspec()
    assert spec.profile is Profile.OPERATOR, 'packaged brain must use the accepted operator stack'
    assert spec.audience == 'internal'
    assert {'tasks','exec'} <= set(spec.capabilities)
    assert 'delegation' not in spec.capabilities and 'deep_search' not in spec.capabilities
    assert spec.limits.max_depth == 0
    assert set(spec.policy.roles['client']) == {'tools.read','workspace.propose','workspace.build',
        'tasks.read','tasks.write','tools.execute','workspace.notes','credentials.write',
        'workspace.evaluate','woocommerce.read','woocommerce.write','visitor.read',
        'schedules.read','schedules.write','connectors.write','handoff.ask'}  # the shipped brain policy fix (lane-1 645787cb); visitor.read connectors.write WR1; schedules W11b; handoff.ask 
    # No explicit test_scaffold rule (it would ask on every run and close the pure-tool workbench path); a run that
    # asks is decided by the task card's reviewers, which the host derives from create_task's rule
    from agentogami.hosts.wiring import scaffold_test_reviewers
    assert 'test_scaffold' not in spec.policy.approvals
    assert scaffold_test_reviewers(spec)['test_scaffold'] == spec.policy.approvals['create_task']


def test_0520_task_sandbox_startup_requires_explicit_trusted_pinned_configuration(tmp_path, monkeypatch):
    import json
    from agentogami.hosts import task_sandbox
    from agentogami.hosts.settings import SettingsError
    configured = getattr(task_sandbox,'configured_task_sandbox',None)
    assert callable(configured), 'host startup needs an explicit sandbox configuration port'
    assert configured({}) is None
    path = tmp_path/'sandbox.json'
    path.write_text(json.dumps({'image':'python:latest'}),encoding='utf-8')
    with pytest.raises(SettingsError):
        configured({'AGENTOGAMI_TASK_SANDBOX_CONFIG':str(path)})
    import subprocess
    def forbid(*args,**kwargs):
        raise AssertionError('configuration must never start a process')
    monkeypatch.setattr(subprocess,'Popen',forbid)
    digest = 'sha256:'+'a'*64
    path.write_text(json.dumps({'image_digest':digest,'image':'python@'+digest,'staging_root':str(tmp_path),
        'limits':{'cpus':1.0,'memory_bytes':64*1024*1024,'max_processes':24,'wall_time_s':20.0,'output_bytes':4096},
        'scratch_quota_bytes':5*1024*1024,'manifest_limit_bytes':65536,'sandbox_python':'python'}),encoding='utf-8')
    before = set(tmp_path.iterdir())
    host = configured({'AGENTOGAMI_TASK_SANDBOX_CONFIG':str(path)})
    assert host.image_digest == digest
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize('attack',['bytes','failed','unknown'])
def test_0520_governed_scaffold_pass_requires_current_bytes_and_latest_trusted_outcome(tmp_path,attack):
    import hashlib
    from brain.ext.scaffold import scaffold_tool, _sandbox_tests_passed_for
    from brain.ext.workspace import WorkspaceStore
    store = WorkspaceStore(tmp_path)
    wid = store.create()
    manifest = dict(name='example',version=1,purpose='test',side_effects=False,
        secret_refs=[],egress=[],dependencies=[],reads=[],writes=[],traces_to=[])
    scaffold_tool(store,wid,'example','def double(value): return value * 2\n',
        'def test_happy(): assert double(2)==4\ndef test_reject_bad(): assert double(0)==0\n',manifest)
    base = store._find(wid)/'tools/example/v1'
    hashes = {name:hashlib.sha256((base/name).read_bytes()).hexdigest()
        for name in ('manifest.json','tool.py','test_tool.py')}
    store.record_event(wid,'sandbox_tests_passed',{'tool':'example','version':1,'op_id':'first','snapshot':hashes})
    assert _sandbox_tests_passed_for(store,wid,'example',1)
    if attack == 'bytes':
        (base/'tool.py').write_bytes(b'def double(value): return value * 3\n')
    else:
        store.record_event(wid,'sandbox_tests_failed' if attack == 'failed' else 'sandbox_tests_started',
            {'tool':'example','version':1,'op_id':'second','snapshot':hashes})
    assert not _sandbox_tests_passed_for(store,wid,'example',1), 'historical pass must not survive changed bytes or a later failed/unknown execution'
    assert store.status(wid)['gates'].get('tools_tested',{}).get('state') != 'passed'
    assert store.status_projection(wid)['gates'].get('tools_tested',{}).get('state') != 'passed'
