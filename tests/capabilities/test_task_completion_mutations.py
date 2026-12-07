"""04.92 F1: terminal completion and evidence-invalidating publication serialize."""
import asyncio
import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from agentogami.contracts import VerificationStatus
from agentogami.hosts.task_schema import workspaces
from agentogami.hosts.verification_evidence_reader import task_evidence
from agentogami.hosts.verification_schema import results
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.tables import messages, operations
from agentogami.testing import tasks
from test_task_completion import completion_harness, verifying_task
from test_task_completion_races import blocked_by_lock


def mutation(tool, task_id):
    if tool == 'ws_edit':
        return tool, {'task': task_id, 'path': 'report.txt', 'old': 'report', 'new': 'broken'}
    return tool, {'task': task_id, 'path': 'report.txt', 'content': 'broken\n',
                  'base_hash': hashlib.sha256(b'report\n').hexdigest()}


async def snapshot(kernel, harness, task_id):
    async with kernel.host.units(scope_of(harness.principal)) as uow:
        evidence = await task_evidence(kernel.composer._verification, uow, harness.principal,
                                       task_id, required_spec_ref=kernel.spec_ref)
        workspace = (await uow.session.execute(select(workspaces).where(
            workspaces.c.task_id == task_id))).mappings().one()
        verification = (await uow.session.execute(select(results).where(
            results.c.task_id == task_id))).mappings().one()
    return evidence, dict(workspace), dict(verification)


@pytest.mark.postgres
@pytest.mark.parametrize('tool', ['ws_write', 'ws_edit'])
def test_t0492_done_refuses_queued_workspace_publication(pg_schema, monkeypatch, tool):
    import agentogami.hosts.tasks as task_host
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        session, task_id = await verifying_task(harness, kernel)
        before = await snapshot(kernel, harness, task_id)
        ready, enter, owns_run, finished, reading, release = [asyncio.Event() for _ in range(6)]
        observed = {}
        original_revision = task_host.current_revision
        async def current(uow):
            action = authorized_action()
            if action is not None and action.prepared.tool == tool:
                observed['op_id'] = action.prepared.op_id
                observed['pid'] = (await uow.session.execute(text('SELECT pg_backend_pid()'))).scalar_one()
                ready.set()
                await enter.wait()
                owns_run.set()
            return await original_revision(uow)
        monkeypatch.setattr(task_host, 'current_revision', current)
        raw = kernel.composer._verification.artifacts
        original_open = raw.open
        async def open_blob(ref):
            value = await original_open(ref)
            if asyncio.current_task().get_name() == 'terminal-completion':
                reading.set()
                await release.wait()
            return value
        monkeypatch.setattr(raw, 'open', open_blob)
        run = await tasks.admit(harness, kernel, (
            ('ws_read', {'task': task_id, 'path': 'report.txt'}), mutation(tool, task_id)),
            session=session, key=uuid4().hex)
        async def writer():
            try:
                return await tasks.execute(harness, kernel, run)
            finally:
                finished.set()
        worker = asyncio.create_task(writer())
        await asyncio.wait_for(ready.wait(), 15)
        completion = asyncio.create_task(kernel.runtime._task_starts.complete(
            harness.principal, task_id, 2), name='terminal-completion')
        try:
            await asyncio.wait_for(reading.wait(), 15)
            enter.set()
            await asyncio.wait_for(owns_run.wait(), 10)
            assert await blocked_by_lock(kernel.host.engine, observed['pid'], finished)
        finally:
            enter.set()
            release.set()
            complete, _ = await asyncio.wait_for(asyncio.gather(completion, worker), 20)
        assert complete['state'] == 'done'
        after = await snapshot(kernel, harness, task_id)
        async with kernel.host.engine.connect() as conn:
            operation = (await conn.execute(select(operations).where(
                operations.c.op_id == observed['op_id']))).mappings().one()
        assert operation['status'] == 'failed', operation
        assert after == before, 'done must retain current passing evidence and exact immutable rows'
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'done'
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('complete_at', ['before-execution', 'before-promotion'])
def test_t0492_done_refuses_native_sandbox_outputs_without_claiming_no_effect(
        pg_schema, tmp_path, monkeypatch, complete_at):
    from dataclasses import replace
    from datetime import timedelta
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.exec.journal import journal
    from agentogami.contracts import AgentSpec, ExecLimits, GuardViolation
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.reference.harness import ReferenceKernel
    from test_verification_native import client
    from test_verification_sandbox import DIGEST
    import agentogami.testing.reference.harness as reference_host
    original = client()
    spec = original.spec.model_dump(mode='json')
    spec['audience'] = 'internal'
    spec['capabilities']['exec'] = {'timeout_s': 60.0}
    spec['policy']['approvals']['create_task'] = {'reviewers': {'role': 'supervisor'}}
    spec['policy']['approvals']['run_in_sandbox'] = {'reviewers': {'role': 'supervisor'}}
    deploy = original.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'].append('tools.execute')
    for token in deploy['identity']['tokens']:
        if token['user'] == 'reviewer-1':
            token['client_staff'] = True
    current = replace(original, spec=AgentSpec.model_validate(spec), deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema, client=current, catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={
        'scopes': frozenset({'tasks.read', 'tasks.write', 'tools.execute'})})
    monkeypatch.setattr(tasks, 'CREATE', {**tasks.CREATE,
        'scope': ['read_task', 'ws_read', 'ws_write', 'verify_task', 'run_in_sandbox'],
        'execution_scope': {'goal': tasks.OBJECTIVE, 'image_digest': DIGEST, 'egress_hosts': [],
            'credential_refs': [], 'package_index': None,
            'expires_at': (harness.clock()+timedelta(hours=1)).isoformat()}})
    active = {'executed': False, 'backend_calls': 0}
    class CompletionSandbox(TaskSandboxHost):
        def backend(self, ledger, *, outputs=None):
            backend = super().backend(ledger, outputs=outputs)
            if outputs is None:
                return backend
            active['backend_calls'] += 1
            original_promote = backend._promote
            async def promote(principal, req, data, scratch):
                assert any(b'command really executed' in value for value in data.values())
                active['executed'] = True
                if complete_at == 'before-promotion':
                    await active['kernel'].runtime._task_starts.complete(harness.principal, active['task'], 2)
                return await original_promote(principal, req, data, scratch)
            backend._promote = promote
            return backend
    sandbox = CompletionSandbox(image_digest=DIGEST, image='python@'+DIGEST, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=60.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    original_open = reference_host.open_kernel
    monkeypatch.setattr(reference_host, 'open_kernel',
        lambda *a, **kw: original_open(*a, **kw, _task_sandbox=sandbox))
    async def scenario(kernel):
        active['kernel'] = kernel
        session, task_id = await verifying_task(harness, kernel)
        active['task'] = task_id
        before = await snapshot(kernel, harness, task_id)
        if complete_at == 'before-execution':
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        run = await tasks.admit(harness, kernel, (('run_in_sandbox', {'task': task_id,
            'argv': ['python', '-c', 'print("command really executed")']}),), session=session, key=uuid4().hex)
        if complete_at == 'before-execution':
            await tasks.execute(harness, kernel, run)
            assert active['backend_calls'] == 0 and active['executed'] is False
        else:
            with pytest.raises(GuardViolation, match='execution task is unavailable'):
                await tasks.execute(harness, kernel, run)
            assert active['backend_calls'] == 1 and active['executed'] is True
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'done'
        assert await snapshot(kernel, harness, task_id) == before
        async with kernel.host.engine.connect() as conn:
            admitted = (await conn.execute(select(operations).where(operations.c.run_id == run))).mappings().all()
            if complete_at == 'before-execution':
                assert admitted == [], 'done scope is refused before operation admission'
                assert (await conn.execute(select(journal).where(journal.c.run_id == run))).mappings().all() == []
                return
            [operation] = admitted
            observed = (await conn.execute(select(journal).where(journal.c.op_id == operation['op_id']))).mappings().one()
        assert operation['status'] == 'unknown'
        assert operation['receipt'] == {'version': 1, 'destination': None,
            'model_result': 'Tool outcome unavailable', 'omitted': {}}
        assert observed['state'] == 'begun', 'execution happened; do not invent a no-effect or finished receipt'
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('tool', ['ws_write', 'ws_edit', 'revise_task', 'revise_scope'])
def test_t0492_done_refuses_new_evidence_mutations_and_preserves_reads(pg_schema, tool):
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        session, task_id = await verifying_task(harness, kernel)
        await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        before = await snapshot(kernel, harness, task_id)
        task = (await tasks.rows(kernel, harness))['tasks'][0]
        change = mutation(tool, task_id) if tool not in {'revise_task', 'revise_scope'} else ('revise_task', {
            'task': task_id, 'expected_revision': 3, 'done_criteria': ['changed acceptance'],
            'reason': 'clarify acceptance', 'source_message': task['source_message']})
        if tool == 'revise_scope':
            from datetime import timedelta
            change[1].pop('done_criteria')
            change[1]['execution_scope'] = {'goal': task['objective'], 'image_digest': 'sha256:'+'a'*64,
                'egress_hosts': [], 'credential_refs': [], 'package_index': None,
                'expires_at': (harness.clock()+timedelta(hours=1)).isoformat()}
        run = await tasks.admit(harness, kernel, (
            ('read_task', {'task': task_id}),
            ('ws_read', {'task': task_id, 'path': 'report.txt'}), change),
            session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, run)
        rows = await tasks.rows(kernel, harness)
        assert rows['tasks'][0] == task
        after = await snapshot(kernel, harness, task_id)
        assert after == before
        assert after[0].status is VerificationStatus.PASSED
        async with kernel.host.engine.connect() as conn:
            history = (await conn.execute(select(messages.c.payload).where(
                messages.c.run_id == run))).scalars().all()
        reads = {part['tool_name']: part['content'] for message in history
            for part in message.get('parts', []) if part.get('part_kind') == 'tool-return'
            and part.get('tool_name') in {'read_task', 'ws_read'}}
        assert reads['read_task']['state'] == 'done'
        assert reads['ws_read']['content'] == 'report\n'
    harness._drive(scenario)
