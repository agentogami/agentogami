"""04.24: verified retained script bytes enter the real existing sandbox only."""
from dataclasses import replace
from datetime import timedelta
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec, ExecLimits
from agentogami.hosts.task_sandbox import TaskSandboxHost
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.compose.skill_pins import skill_tree_pin
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel

DIGEST = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('case',['execute','verification','snapshot'])
def test_pinned_skill_script_materializes_exact_bytes_in_native_sandbox(pg_schema, tmp_path, monkeypatch, case):
    client = tasks.fixture_client()
    source = tmp_path/'skills/report'
    (source/'scripts').mkdir(parents=True)
    (source/'SKILL.md').write_bytes(b'---\nname: report\ndescription: A report\n---\nUse the sandbox script.\n')
    (source/'scripts/report.py').write_bytes(b'print("SKILL_SCRIPT_IN_SANDBOX")\n')
    pin = skill_tree_pin(source)
    raw = client.spec.model_dump(mode='json')
    raw.update(audience='internal', skills=[{'path':'skills/report','hash':pin,'listed':True}])
    raw['capabilities']['exec'] = {'timeout_s':60.0}
    if case == 'verification':
        raw['capabilities']['ver'] = {'idempotency_window_s':600.0}
    raw['policy']['approvals'].update({name:{'reviewers':{'role':'supervisor'}}
        for name in ('create_task','run_in_sandbox')})
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'].append('tools.execute')
    for token in deploy['identity']['tokens']:
        if token['user'] == 'reviewer-1':
            token['client_staff'] = True
    client = replace(client, root=tmp_path, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema, client=client)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write','tools.execute'})})
    class CheckedSandbox(TaskSandboxHost):
        def backend(self,journal,*,outputs=None,rpc=None):
            if case == 'snapshot' and outputs is not None:
                (source/'scripts/report.py').write_bytes(b'print("CHANGED_HOST_FILE")\n')
            return super().backend(journal,outputs=outputs,rpc=rpc)
    sandbox = CheckedSandbox(image_digest=DIGEST, image='python@'+DIGEST, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0,memory_bytes=64*1024*1024,max_processes=24,
            wall_time_s=60.0,output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    import agentogami.testing.reference.harness as reference
    original = reference.open_kernel
    monkeypatch.setattr(reference, 'open_kernel',lambda *a,**kw:original(*a,**kw,_task_sandbox=sandbox))
    async def scenario(kernel):
        session = 'skill-exec-'+uuid4().hex
        argv = ['python','skills/'+pin[7:]+'/scripts/report.py']
        criteria = [json.dumps({'gate':'sandbox','argv':argv},sort_keys=True,separators=(',',':'))]
        created = await tasks.admit(harness,kernel,(('create_task',{**tasks.CREATE,
            'done_criteria':criteria if case == 'verification' else tasks.CREATE['done_criteria'],
            'scope':['read_task','run_in_sandbox']+(['verify_task'] if case == 'verification' else []),
            'execution_scope':{'goal':tasks.OBJECTIVE,'image_digest':DIGEST,'egress_hosts':[],
                'credential_refs':[],'package_index':None,
                'expires_at':(harness.clock()+timedelta(hours=1)).isoformat()}}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,created)
        [task] = (await tasks.rows(kernel,harness))['tasks']
        executed = await tasks.admit(harness,kernel,(('run_in_sandbox',{'task':task['task_id'],
            'argv':argv}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,executed)
        async with kernel.host.engine.connect() as conn:
            operation = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==executed))).mappings().one()
        assert operation['status'] == 'succeeded', dict(operation)
        receipt = operation['receipt']['destination']
        assert receipt['exit_code'] == 0 and receipt['stdout_excerpt'] == 'SKILL_SCRIPT_IN_SANDBOX\n', receipt
        assert 'CHANGED_HOST_FILE' not in receipt['stdout_excerpt']
        if case == 'verification':
            from agentogami.contracts import VerificationStatus
            checked = await tasks.admit(harness,kernel,(('verify_task',{'task':task['task_id']}),),
                session=session+'-verify',key=uuid4().hex)
            await tasks.execute(harness,kernel,checked)
            assert (await kernel.runtime.result(checked,harness.principal)).verification_status is VerificationStatus.PASSED
    harness._drive(scenario)
