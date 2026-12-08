"""04.53 narrow execution-output promotion, using real namespace/Postgres fences."""
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import importlib.util

import pytest
from sqlalchemy import select

from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
from agentogami.contracts import AuthorizedAction, EffectClass, ExecRequest, PreparedAction
from agentogami.kernel.dispatch.capability import _AUTHORIZED
from agentogami.kernel.dispatch.namespaces import namespace_authority, namespace_call
from agentogami.kernel.state import SqlUnitOfWorkFactory, namespaces as ns, tables
from test_capability_namespaces import call, deps_for, runtime
from test_task_schema import running, store_for, task_values

pytestmark = pytest.mark.postgres
DIGEST = 'sha256:' + 'a' * 64


@contextmanager
def execution_call(deps, action, *, cancelled=lambda: False):
    reset = _AUTHORIZED.set(action)
    try:
        with namespace_authority(action.prepared.call_key, deps, 'exec', EffectClass.EXECUTE, cancelled):
            with namespace_call(action.prepared.call_key):
                yield
    finally:
        _AUTHORIZED.reset(reset)


def admitted_output(db, owner, *, task=None, argv=None):
    task = db.new_id('sandbox-task') if task is None else task
    args = {'task': task, 'argv': ['python', '-c', 'print(1)'] if argv is None else argv, 'timeout_s': None}
    operation = db.operation_row(run_id=owner['run_id'], tool_call_id='call', tool='run_in_sandbox',
        effect='execute', args=args, resource_key='exec:task:' + task, generation=owner['generation'])
    db.insert(tables.operations, operation)
    prepared = PreparedAction(op_id=operation['op_id'], call_key=(owner['run_id'], 'call'),
        tool=operation['tool'], tool_version='1', effect=EffectClass.EXECUTE, args=args,
        resource_key=operation['resource_key'], preconditions={}, description=operation['description'], digest=operation['digest'])
    action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
        idempotency_key=operation['op_id'], generation=owner['generation'])
    req = ExecRequest(op_id=operation['op_id'], image_digest=DIGEST, argv=tuple(args['argv']),
        files=(), scratch_quota_bytes=5*1024*1024, egress_hosts=())
    prefix = '.execution/' + hashlib.sha256(req.op_id.encode()).hexdigest()
    return action, req, {prefix + '/stdout.txt': b'complete output', prefix + '/stderr.txt': b''}


def test_sandbox_outputs_commit_fixed_workspace_paths_and_keep_scratch_offered(state_db, tmp_path):
    assert importlib.util.find_spec('agentogami.hosts.sandbox_outputs') is not None, '04.53 needs a narrow fenced workspace output promoter'
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    from agentogami.hosts.task_artifacts import task_artifact_names
    from agentogami.capabilities.tasks.workspace import Workspace
    owner = running(state_db)
    action, req, outputs = admitted_output(state_db, owner)
    task = action.prepared.args['task']
    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units, owner['deadline']-timedelta(days=1)).fence
        store = store_for(engine, owner)
        raw = FilesystemArtifactStore(tmp_path/'blobs', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx:
                await tx.insert('tasks', task_values(task, creation=task))
        promoter = SandboxOutputs(units=units, fence=fence, artifacts=raw, task=task, image_digest=DIGEST)
        with execution_call(deps_for(owner), action):
            refs = await promoter.promote(deps_for(owner).identity.principal, req, outputs, {'offer.txt': b'not applied'})
            original = await promoter.promote(deps_for(owner).identity.principal, req, outputs, {})
            assert {r.path: r.ref for r in refs if r.path in outputs} == {r.path: r.ref for r in original}
        with call(ns, deps_for(owner), effect=EffectClass.READ):
            workspace = Workspace(store, artifacts=raw)
            assert {r['path'] for r in await workspace.list(task)} == set(outputs)
            for path, data in outputs.items():
                assert (await workspace.read(task, path))['content'].encode() == data
            assert await workspace.list(task) and 'offer.txt' not in {r['path'] for r in await workspace.list(task)}
        async with engine.connect() as conn:
            from agentogami.hosts.task_schema import files
            assert len((await conn.execute(select(files).where(files.c.task_id == task))).all()) == 2, 'same-op replay must not create a second revision'
        [stdout] = [ref for ref in original if ref.path.endswith('/stdout.txt')]
        with call(ns, deps_for(owner)):
            await workspace.write(task, stdout.path, 'later approved edit', base_hash=stdout.ref.sha256, write_key='later-edit')
        with execution_call(deps_for(owner), action):
            replay = await promoter.promote(deps_for(owner).identity.principal, req, outputs, {})
        assert {ref.path: ref.ref for ref in replay} == {ref.path: ref.ref for ref in original}, 'output replay must use its immutable receipt, not current edited paths'
        with call(ns, deps_for(owner), effect=EffectClass.READ):
            assert (await workspace.read(task, stdout.path))['content'] == 'later approved edit'
    state_db.run(go)


@pytest.mark.docker
def test_sandbox_governed_task_runner_real_docker_promotes_workspace_and_offers_scratch(state_db, tmp_path):
    from agentogami.adapters.sandbox_runner import DockerSandboxRunner
    from agentogami.hosts.sandbox_runner import TaskSandboxRunner
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    from agentogami.hosts.task_artifacts import task_artifact_names
    from agentogami.capabilities.exec.journal import ExecutionJournal
    from agentogami.capabilities.tasks.workspace import Workspace
    from agentogami.contracts import ExecLimits
    assert hasattr(SandboxOutputs, 'authorize') and hasattr(SandboxOutputs, 'read_blob'), '04.53 production runner requires scoped manifest/artifact authority'
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    owner = running(state_db)
    action, _, _ = admitted_output(state_db, owner, argv=['python', '-c',
        "from pathlib import Path; print(Path('input.txt').read_text()); Path('offer.txt').write_text('scratch offer')"])
    task = action.prepared.args['task']
    admitted_at = state_db.operation_row()['admitted_at']
    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        clock = lambda: admitted_at
        fence = runtime(units, clock()).fence
        raw = FilesystemArtifactStore(tmp_path/'real', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        store = store_for(engine, owner)
        workspace = Workspace(store, artifacts=raw)
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx: await tx.insert('tasks', task_values(task, creation=task))
            await workspace.write(task, 'input.txt', 'authoritative bytes', write_key='input')
        outputs = SandboxOutputs(units=units, fence=fence, artifacts=raw, task=task, image_digest=digest)
        journal = ExecutionJournal(units, principal=deps_for(owner).identity.principal,
            run_id=owner['run_id'], generation=owner['generation'], clock=clock)
        adapter = DockerSandboxRunner(approved_images={digest: 'python@'+digest}, authorize=outputs.authorize,
            read_blob=outputs.read_blob, journal=journal, staging_root=tmp_path, manifest_limit_bytes=65536,
            promote=outputs.promote, sandbox_python='python')
        bound = TaskSandboxRunner(adapter, outputs=outputs, scratch_quota_bytes=5*1024*1024)
        with execution_call(deps_for(owner), action):
            result = await bound.run(bound.request(action), ExecLimits(cpus=1.0, memory_bytes=64*1024*1024,
                max_processes=24, wall_time_s=10.0, output_bytes=4096))
        assert result.exit_code == 0 and result.stdout_excerpt == 'authoritative bytes\n'
        assert await bound.result(result.op_id) == result
        [offer] = [file for file in result.scratch_files if file.path == 'offer.txt']
        assert await raw.open(offer.ref) == b'scratch offer'
        with call(ns, deps_for(owner), effect=EffectClass.READ):
            paths = {row['path'] for row in await workspace.list(task)}
            assert 'offer.txt' not in paths and len(paths) == 3
        from datetime import datetime, timezone
        assert await raw.collect_unreferenced(datetime.now(timezone.utc)+timedelta(days=1)) == 0
    state_db.run(go)


def test_sandbox_host_binding_reads_authoritative_files_and_clamps_admitted_timeout(state_db, tmp_path):
    assert importlib.util.find_spec('agentogami.hosts.sandbox_runner') is not None, '04.53 needs task-bound authoritative request construction'
    from agentogami.hosts.sandbox_runner import TaskSandboxRunner
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    from agentogami.hosts.task_artifacts import task_artifact_names
    from agentogami.capabilities.tasks.workspace import Workspace
    from agentogami.contracts import ExecLimits, ExecResult
    from sqlalchemy import update
    owner = running(state_db)
    action, req, _ = admitted_output(state_db, owner)
    task = action.prepared.args['task']
    # The optional timeout is part of the exact admitted arguments.
    args = {**dict(action.prepared.args), 'timeout_s': 2.0}
    action = action.model_copy(update={'prepared': action.prepared.model_copy(update={'args': args})})
    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units, owner['deadline']-timedelta(days=1)).fence
        store = store_for(engine, owner)
        raw = FilesystemArtifactStore(tmp_path/'manifest', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        workspace = Workspace(store, artifacts=raw)
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx: await tx.insert('tasks', task_values(task, creation=task))
            first = await workspace.write(task, 'input.txt', 'authoritative one', write_key='first')
        async with engine.begin() as conn:
            await conn.execute(update(tables.operations).where(tables.operations.c.op_id == req.op_id).values(args=args))
        class Backend:
            """Explicit execution transport; no process or durable outcome claim."""
            calls = []
            async def run(self, request, limits):
                self.calls.append((request, limits))
                return ExecResult(op_id=request.op_id, exit_code=0, stdout_excerpt='', stderr_excerpt='',
                    truncated=False, timed_out=False, scratch_files=(), journal_ref='test-transport')
            async def result(self, op_id):
                return None
        backend = Backend()
        outputs = SandboxOutputs(units=units, fence=fence, artifacts=raw, task=task, image_digest=DIGEST)
        binding = TaskSandboxRunner(backend, outputs=outputs, scratch_quota_bytes=req.scratch_quota_bytes)
        limits = ExecLimits(cpus=1.0, memory_bytes=1024, max_processes=2, wall_time_s=10.0, output_bytes=4096)
        with execution_call(deps_for(owner), action):
            built = binding.request(action)
            await binding.run(built, limits)
        assert backend.calls[-1][0].files[0].ref.sha256 == first['sha256']
        assert backend.calls[-1][1].wall_time_s == 2.0
        with call(ns, deps_for(owner)):
            second = await workspace.write(task, 'input.txt', 'authoritative two', base_hash=first['sha256'], write_key='second')
        with execution_call(deps_for(owner), action):
            await binding.run(built, limits)
        assert backend.calls[-1][0].files[0].ref.sha256 == second['sha256']
        assert backend.calls[0][0].files != backend.calls[1][0].files
    state_db.run(go)


@pytest.mark.parametrize('attack', ['paths', 'bytes', 'task', 'principal', 'durable-run', 'cancelled', 'stale', 'receipt-conflict', 'credential', 'encoding', 'read'])
def test_sandbox_outputs_refuse_widening_stale_and_changed_receipts(state_db, tmp_path, attack):
    from agentogami.contracts import GuardViolation, StaleGeneration
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    from agentogami.hosts.task_artifacts import task_artifact_names
    owner = running(state_db)
    action, req, outputs = admitted_output(state_db, owner)
    task = action.prepared.args['task']
    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units, owner['deadline']-timedelta(days=1)).fence
        store = store_for(engine, owner)
        raw = FilesystemArtifactStore(tmp_path/'denied', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx: await tx.insert('tasks', task_values(task, creation=task))
        target = 'other' if attack == 'task' else task
        promoter = SandboxOutputs(units=units, fence=fence, artifacts=raw, task=target, image_digest=DIGEST)
        deps = deps_for(owner, generation=2 if attack == 'stale' else None)
        proposed = action.model_copy(update={'generation': 2}) if attack == 'stale' else action
        if attack == 'durable-run':
            proposed = action.model_copy(update={'prepared':action.prepared.model_copy(
                update={'call_key':('another-durable-run',action.prepared.call_key[1])})})
        principal = deps.identity.principal
        if attack == 'principal': principal = principal.model_copy(update={'subject_id': 'stranger'})
        if attack == 'paths': outputs['arbitrary.txt'] = outputs.pop(next(iter(outputs)))
        if attack == 'bytes': outputs[next(iter(outputs))] = b'x' * 5_000_001
        if attack == 'credential': outputs[next(iter(outputs))] = b'API_KEY=synthetic-test-value'
        if attack == 'encoding': outputs[next(iter(outputs))] = b'\xff'
        if attack == 'receipt-conflict':
            with execution_call(deps, proposed): await promoter.promote(principal, req, outputs, {})
            outputs[next(iter(outputs))] = b'changed after committed output'
        before = sorted(raw.root.glob('*'))
        if attack == 'read':
            with call(ns, deps, effect=EffectClass.READ):
                with pytest.raises(GuardViolation): await promoter.promote(principal, req, outputs, {})
        else:
            with execution_call(deps, proposed, cancelled=lambda: attack == 'cancelled'):
                with pytest.raises((GuardViolation, StaleGeneration, ValueError)):
                    await promoter.promote(principal, req, outputs, {})
        assert sorted(raw.root.glob('*')) == before, 'refusal must precede any new byte write'
    state_db.run(go)
