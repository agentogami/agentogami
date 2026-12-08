"""04.90 actual sandbox journal/output producer through native dispatch.

Only host construction inputs and model HTTP transport are substituted. The
approved existing Docker image runs the command, namespace output publication
and ExecutionJournal commit the evidence, and the real operation succeeds.
"""
from dataclasses import replace
from datetime import timedelta
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec, ExecLimits, VerificationStatus
from agentogami.hosts.task_sandbox import TaskSandboxHost
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel
from test_verification_native import client, independent_run

DIGEST = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('case',['success','nonzero','wrong-argv','later-edit','later-same-bytes','midrun-edit'])
def test_verification_consumes_native_sandbox_provenance(pg_schema,tmp_path,monkeypatch,case):
    import agentogami.testing.reference.harness as reference_host
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.exec.journal import journal
    original = client()
    spec = original.spec.model_dump(mode='json')
    spec['audience'] = 'internal'  # Actual EXECUTE fixtures must opt in explicitly.
    spec['capabilities']['exec'] = {'timeout_s':60.0}
    spec['policy']['approvals']['create_task'] = {'reviewers':{'role':'supervisor'}}
    spec['policy']['approvals']['run_in_sandbox'] = {'reviewers':{'role':'supervisor'}}
    deploy = original.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'].append('tools.execute')
    for token in deploy['identity']['tokens']:
        if token['user'] == 'reviewer-1':
            token['client_staff'] = True
    current = replace(original,spec=AgentSpec.model_validate(spec),deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema,client=current,catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write','tools.execute'})})
    active = {}
    class ProvenanceSandbox(TaskSandboxHost):
        def backend(self, ledger, *, outputs=None):
            backend = super().backend(ledger, outputs=outputs)
            if outputs is None:
                return backend
            kernel = active['kernel']
            action = authorized_action()
            run_id = action.prepared.call_key[0]
            from agentogami.kernel.dispatch.namespaces import namespace_context
            authority,call = namespace_context()
            assert authority is not None and call is not None
            assert authority.key[0]!=run_id, 'native SDK and durable run identities must remain distinct'
            assert authority.deps.identity.run_id==run_id and authority.key[1]==action.prepared.call_key[1]
            assert ledger.run_id == run_id
            original_promote = backend._promote
            async def promote(principal,request,outputs_bytes,scratch):
                if case=='midrun-edit':
                    await independent_run(harness,kernel,(('ws_write',{'task':active['task'],
                        'path':'unrelated.txt','content':'concurrent edit'}),),active['session']+'-writer')
                    assert any(f['path']=='unrelated.txt' for f in (await tasks.rows(kernel,harness))['files'])
                return await original_promote(principal,request,outputs_bytes,scratch)
            backend._promote = promote
            return backend
    sandbox = ProvenanceSandbox(image_digest=DIGEST, image='python@'+DIGEST, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0,memory_bytes=64*1024*1024,max_processes=24,
            wall_time_s=60.0,output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    original_open = reference_host.open_kernel
    monkeypatch.setattr(reference_host,'open_kernel',
        lambda *a,**kw:original_open(*a,**kw,_task_sandbox=sandbox))
    async def scenario(kernel):
        active['kernel'] = kernel
        active['session'] = session = 'sandbox-ver-'+uuid4().hex
        argv = ['python','-c','raise SystemExit(3)' if case=='nonzero' else 'print("verified command")']
        expected_argv = ['python','-c','print("another command")'] if case=='wrong-argv' else argv
        criterion = json.dumps({'gate':'sandbox','argv':expected_argv},sort_keys=True,separators=(',',':'))
        created = await tasks.admit(harness,kernel,(('create_task',{**tasks.CREATE,'done_criteria':[criterion],
            'scope':['read_task','ws_read','ws_write','verify_task','run_in_sandbox'],
            # The task approves a different image, so this real pinned backend
            # still needs its exact per-call staff approval, as the original
            # provenance test requires. Task scope never grants a wider image.
            'execution_scope': {'goal':tasks.OBJECTIVE,'image_digest':'sha256:'+'a'*64,
                'egress_hosts':[],'credential_refs':[],'package_index':None,
                'expires_at':(harness.clock()+timedelta(hours=1)).isoformat()}}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,created)
        inspected = await kernel.runtime.inspect(created,harness.operator)
        assert (await tasks.rows(kernel,harness))['tasks'], [(e.type,dict(e.payload)) for e in inspected.events]
        active['task'] = task_id = (await tasks.rows(kernel,harness))['tasks'][0]['task_id']
        executed = await tasks.admit(harness,kernel,(('run_in_sandbox',{'task':task_id,'argv':argv}),),session=session,key=uuid4().hex)
        if case=='midrun-edit':
            from agentogami.contracts import GuardViolation
            with pytest.raises(GuardViolation,match='input manifest'):
                await tasks.execute(harness,kernel,executed)
        else:
            await tasks.execute(harness,kernel,executed)
        async with kernel.host.engine.connect() as conn:
            operation = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==executed))).mappings().one()
            observed = (await conn.execute(select(journal).where(journal.c.op_id==operation['op_id']))).mappings().one()
        assert operation['approval_id'] is not None, 'producer must have actual approval evidence'
        assert operation['status']==('unknown' if case=='midrun-edit' else 'succeeded')
        assert observed['state']==('begun' if case=='midrun-edit' else 'finished')
        if case=='success':
            task = (await tasks.rows(kernel,harness))['tasks'][0]
            output = next(f for f in (await tasks.rows(kernel,harness))['files'] if f['path'].endswith('/stdout.txt'))
            artifact_gate = json.dumps({'gate':'artifact','path':output['path'],'sha256':output['sha256']},
                                      sort_keys=True,separators=(',',':'))
            revised = await tasks.admit(harness,kernel,(('revise_task',{'task':task_id,'expected_revision':0,
                'done_criteria':[criterion,artifact_gate],'reason':'retain checked command output',
                'source_message':task['source_message']}),),session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,revised)
        if case=='later-edit':
            changed = await tasks.admit(harness,kernel,(('ws_write',{'task':task_id,'path':'later.txt','content':'edit'}),),session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,changed)
        elif case=='later-same-bytes':
            output = next(f for f in (await tasks.rows(kernel,harness))['files'] if f['path'].endswith('/stdout.txt'))
            changed = await tasks.admit(harness,kernel,(('ws_read',{'task':task_id,'path':output['path']}),
                ('ws_write',{'task':task_id,'path':output['path'],'content':'verified command\n','base_hash':output['sha256']})),
                session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,changed)
        checked = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session+'-verify',key=uuid4().hex)
        await tasks.execute(harness,kernel,checked)
        expected = VerificationStatus.PASSED if case=='success' else VerificationStatus.FAILED if case=='nonzero' else VerificationStatus.UNVERIFIED
        assert (await kernel.runtime.result(checked,harness.principal)).verification_status is expected
        if case=='success':
            for revision,state in ((1,'active'),(2,'verifying')):
                await kernel.runtime._task_starts.control(harness.principal,task_id,revision,state,'review')
            completed = await kernel.runtime._task_starts.complete(harness.principal,task_id,3)
            assert completed=={'task_id':task_id,'state':'done','revision':4,'passed':2,'total':2}
    harness._drive(scenario)
