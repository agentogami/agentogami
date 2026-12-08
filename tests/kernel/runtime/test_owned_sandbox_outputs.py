"""item 10 slice S4c: sandbox, package and scaffold outputs on the owned write port.

`SandboxOutputs._put` (task stdout/stderr, scratch offers, pinned skill inputs, package wheels, scaffold
snapshots) used to hold the `_proof` unit (run fence, operation and task row locks) around the raw `put`. It now
follows S3/S4b's three steps: (1) a unit under the redeemed execution's real authority (`_proof`) commits the
pending `artifact_write_intents` row, (2) the host's port writes exactly that plan inside the origin's workspace
writer with NO unit open, (3) the intent is published in the unit that commits the caller's metadata: the `files`
insert of `_OutputTransaction` for the task outputs; for the callers with no metadata unit (scratch offers, skill
inputs, package/scaffold inputs) in the post-write `_proof` unit that replaces the old second `_proof`.
Real threads, real OS writer, synthetic payloads. Reuses S3's world and S4b's call helpers.
"""
import asyncio
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select, text, update

from agentogami.contracts import (
    AuthorizedAction, EffectClass, ExecFile, ExecLimits, ExecRequest, ExecResult, GuardViolation, PreparedAction,
    RunDeps, Scope, StateUnavailable,
)
from agentogami.hosts.package_install import PackageOutputs
from agentogami.hosts.sandbox_outputs import SandboxOutputs, _OutputArtifacts
from agentogami.hosts.scaffold_execution import ScaffoldOutputs
from agentogami.hosts.task_artifacts import OwnedArtifactWrites, task_artifact_names
from agentogami.hosts.task_schema import task_tables
from agentogami.kernel.dispatch.capability import _AUTHORIZED
from agentogami.kernel.dispatch.namespaces import namespace_authority, namespace_call
from agentogami.kernel.state import tables
from runtime_harness import ROOT_SCOPE
from test_owned_task_artifacts import _Stop, _store, _task_values, in_call
from test_owned_write_port import (
    NONCE, _Crash, _files, _intents, _LostAnswer, _principal_binding, _world,
)

IMAGE = 'sha256:' + 'a' * 64
STDOUT, STDERR = b'complete synthetic output\n', b'a warning\n'
SCRATCH = b'a scratch offer'


def execution_call(w, action, *, cancelled=lambda: False):
    """The redeemed EXECUTE call SandboxOutputs requires (dispatch opens the same around a runner)."""
    from contextlib import contextmanager

    @contextmanager
    def opened():
        reset = _AUTHORIZED.set(action)
        deps = RunDeps(identity=w.deps.identity, scope=ROOT_SCOPE, stop=_Stop())
        try:
            with namespace_authority(action.prepared.call_key, deps, 'exec', EffectClass.EXECUTE, cancelled):
                with namespace_call(action.prepared.call_key):
                    yield
        finally:
            _AUTHORIZED.reset(reset)
    return opened()


async def _admit(w, task, *, tool='run_in_sandbox', argv=('python', '-c', 'print(1)'), extra=None, args=None):
    """An admitted EXECUTE operation of the world's run, over `task`, and the action that redeems it."""
    args = {'task': task, 'argv': list(argv), 'timeout_s': None} if args is None else args
    op_id = 'op-' + w.run_id[:12] + '-' + tool
    row = dict(client_id=w.client, tenant_id=w.actor.tenant_id, op_id=op_id, run_id=w.run_id,
               tool_call_id='call-' + tool, tool=tool, tool_version='1', effect='execute', args=args,
               resource_key='exec:task:' + task, preconditions=extra or {}, description='synthetic execution',
               digest='0' * 64, idempotency_key=op_id, status='admitted', approval_id=None, grant_id=None,
               generation=w.deps.identity.generation, receipt=None, result_ref=None, reason=None, resolution=None,
               evidence=None, resolved_by=None, admitted_at=datetime.now(timezone.utc), completed_at=None,
               resolved_at=None)
    async with w.engine.begin() as conn:
        await conn.execute(insert(tables.operations).values(**row))
    prepared = PreparedAction(op_id=op_id, call_key=(w.run_id, 'call-' + tool), tool=tool, tool_version='1',
                              effect=EffectClass.EXECUTE, args=args, resource_key=row['resource_key'],
                              preconditions=row['preconditions'], description=row['description'],
                              digest=row['digest'])
    action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None, idempotency_key=op_id,
                              generation=w.deps.identity.generation)
    req = ExecRequest(op_id=op_id, image_digest=IMAGE, argv=tuple(argv), files=(), scratch_quota_bytes=5 * 1024 * 1024,
                      egress_hosts=())
    prefix = '.execution/' + hashlib.sha256(op_id.encode()).hexdigest()
    return action, req, {prefix + '/stdout.txt': STDOUT, prefix + '/stderr.txt': STDERR}


async def _task(w, name=''):
    task = 'task-' + w.run_id[:8] + name
    store = _store(w, w.runtime.fence)
    with in_call(w):
        async with store.transaction() as tx:
            await tx.insert('tasks', _task_values(w, task))
    return task


def _outputs(w, task, cls=SandboxOutputs, *, units=None, fence=None, writes=True, **kwargs):
    return cls(units=units or w.units, fence=fence or w.runtime.fence, artifacts=w.artifacts, task=task,
               image_digest=IMAGE, writes=w.writes if writes else None, **kwargs)


async def _files_rows(w):
    table = task_tables()['files'].table
    async with w.engine.connect() as conn:
        rows = await conn.execute(select(table).where(table.c.client_id == w.client).order_by(table.c.path))
        return [dict(r._mapping) for r in rows]


async def _run_row_is_free(engine, run_id):
    from test_owned_task_artifacts import _run_row_is_free as free
    return await free(engine, run_id)


def _principal(w):
    return w.deps.identity.principal


# ---------------------------------------------------------------------------------------------------------
# The split for the task outputs: intent first, bytes with no unit, publication with the files rows.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_sandbox_outputs_commit_intents_first_write_without_a_unit_and_publish_with_the_files_rows(
        runtime_db, tmp_path):
    seen = []

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, outs = await _admit(w, task)
        outputs = _outputs(w, task)
        real = w.writes.write

        async def observed(scope, workspace, intent, data):
            seen.append({'rows': await _intents(w), 'files': _files(w.root), 'workspace': workspace,
                         'run_free': await _run_row_is_free(engine, w.run_id), 'name': intent.blob_name})
            return await real(scope, workspace, intent, data)
        w.writes.write = observed
        with execution_call(w, action):
            refs = await outputs.promote(_principal(w), req, outs, {'offer.txt': SCRATCH})
        assert len(seen) == 3, 'an output or the scratch offer bypassed the owned port'
        for number, one in enumerate(seen):
            assert one['workspace'] == w.binding and one['run_free'], 'the run-fence unit was held around the bytes'
            assert len(one['rows']) == number + 1 and one['rows'][-1]['blob_name'] == one['name']
            assert one['rows'][-1]['state'] == 'pending' and one['rows'][-1]['published_at'] is None
            assert one['files'] == sorted(r['blob_name'] for r in one['rows'][:-1]), 'a byte existed before its intent'
        rows = await _intents(w)
        assert {r['state'] for r in rows} == {'published'} and len(rows) == 3
        assert {(r['run_id'], r['workspace_id'], r['workspace_owner_subject_id']) for r in rows} == {
            (w.run_id, w.wid, w.actor.subject_id)}
        file_rows = await _files_rows(w)
        assert sorted(f['path'] for f in file_rows) == sorted(outs)
        assert {f['blob_name'] for f in file_rows} <= {r['blob_name'] for r in rows}
        by_name = {r['blob_name']: r for r in rows}
        for f in file_rows:  # the metadata row names exactly the published intent's bytes
            assert (by_name[f['blob_name']]['sha256'], by_name[f['blob_name']]['size']) == (f['sha256'], f['size'])
        [offer] = [r for r in refs if r.path == 'offer.txt']
        assert await w.artifacts.open(offer.ref) == SCRATCH and offer.ref.name in by_name
        assert _files(w.root) == sorted(by_name), 'a temp name outlived its owned write'
        # The same operation again is the immutable receipt: no new intent, no new byte.
        with execution_call(w, action):
            again = await _outputs(w, task).promote(_principal(w), req, outs, {})
        assert len(await _intents(w)) == 3 and len(seen) == 3
        assert {r.path: r.ref for r in again} == {r.path: r.ref for r in refs if r.path in outs}
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_outputs_without_the_port_keep_the_legacy_bytes_first_path(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, outs = await _admit(w, task)
        with execution_call(w, action):
            await _outputs(w, task, writes=False).promote(_principal(w), req, outs, {'offer.txt': SCRATCH})
        assert await _intents(w) == [], 'a custom store has no port: its bytes stay unattributed'
        assert len(await _files_rows(w)) == 2
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Crash points.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_sandbox_put_crash_before_intent_commit_leaves_no_intent_and_no_bytes(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, _ = await _admit(w, task)
        real = w.runtime.fence

        async def crashing(uow, fence):
            await real(uow, fence)
            raise _Crash()
        outputs = _outputs(w, task, fence=crashing)
        with execution_call(w, action):
            with pytest.raises(_Crash):
                await outputs._put(outputs._live(), SCRATCH)
        assert await _intents(w) == []
        assert not w.root.exists(), 'planning or the failed unit created the artifact directory or a file'
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_put_intent_committed_crash_before_bytes_is_pending_and_census_keeps_the_names(
        runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, _, _ = await _admit(w, task)
        outputs = _outputs(w, task)
        real = w.writes.write

        async def crash(*args):
            raise _Crash()
        w.writes.write = crash
        with execution_call(w, action):
            with pytest.raises(_Crash):
                await outputs._put(outputs._live(), SCRATCH)
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == []
        names = [row['blob_name'], row['temporary_name']]
        assert await task_artifact_names(w.units, w.client)(names) == set(names), 'census dropped the intent'
        from test_owned_task_artifacts import _as_intent
        ref = await real(w.scope, w.binding, _as_intent(row), SCRATCH)  # recovery replays the SAME plan
        assert ref.name == row['blob_name'] and len(await _intents(w)) == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_put_lost_publication_answer_keeps_exactly_one_published_intent(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, _, _ = await _admit(w, task)
        lost = _LostAnswer(w.units, {2})  # 1 = the intent unit, 2 = the publication unit
        outputs = _outputs(w, task, units=lost)
        with execution_call(w, action):
            with pytest.raises(StateUnavailable):
                await outputs._put(outputs._live(), SCRATCH)
        [row] = await _intents(w)
        assert row['state'] == 'published' and lost.opened == 2
        assert _files(w.root) == [row['blob_name']] and (w.root / row['blob_name']).read_bytes() == SCRATCH
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_outputs_metadata_unit_rolled_back_leaves_the_intents_pending_with_exact_bytes(
        runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, outs = await _admit(w, task)
        outputs = _outputs(w, task)
        # Refuse exactly the files insert: the intents were committed and the bytes exist, nothing publishes.
        from agentogami.hosts.sandbox_outputs import _OutputTransaction
        real = _OutputTransaction.insert

        async def refusing(self, table, values):
            if table == 'files':
                raise GuardViolation('synthetic: the task changed before its files row')
            return await real(self, table, values)
        _OutputTransaction.insert = refusing
        try:
            with execution_call(w, action):
                with pytest.raises(GuardViolation, match='synthetic'):
                    await outputs.promote(_principal(w), req, outs, {})
        finally:
            _OutputTransaction.insert = real
        rows = await _intents(w)
        assert len(rows) == 2 and {r['state'] for r in rows} == {'pending'}
        assert _files(w.root) == sorted(r['blob_name'] for r in rows) and await _files_rows(w) == []
        names = [n for r in rows for n in (r['blob_name'], r['temporary_name'])]
        assert await task_artifact_names(w.units, w.client)(names) == set(names)
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Scope, origin, preparation.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_sandbox_output_artifact_for_a_foreign_scope_or_plan_is_refused_before_any_intent_or_byte(
        runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, _, _ = await _admit(w, task)
        outputs = _outputs(w, task)
        with execution_call(w, action):
            artifacts = _OutputArtifacts(outputs, outputs._live(), {'p': STDOUT})
            for scope in (Scope(client_id=w.client, tenant_id='another-tenant'),
                          Scope(client_id='another-client', tenant_id=w.actor.tenant_id)):
                with pytest.raises(GuardViolation):
                    await artifacts.put(scope, STDOUT, 'text/plain')
            with pytest.raises(GuardViolation):
                await artifacts.put(w.scope, b'not in the plan', 'text/plain')
        assert await _intents(w) == [] and not w.root.exists()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_put_for_another_principals_task_or_without_its_call_is_refused_before_any_intent(
        runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, _, _ = await _admit(w, task)
        outputs = _outputs(w, task)
        with execution_call(w, action):
            active = outputs._live()
        with pytest.raises(GuardViolation):  # the call has ended: no redeemed execution
            await outputs._put(active, SCRATCH)
        async with engine.begin() as conn:
            tasks = task_tables()['tasks'].table
            await conn.execute(update(tasks).where(tasks.c.task_id == task).values(owner_subject_id='someone-else',
                                                                                   members=[]))
        with execution_call(w, action):
            with pytest.raises(GuardViolation, match='task is unavailable'):
                await outputs._put(outputs._live(), SCRATCH)
        assert await _intents(w) == [] and not w.root.exists()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_publication_is_refused_for_a_changed_origin_and_leaves_the_intent_pending(
        runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, outs = await _admit(w, task)
        real = w.writes.write

        async def then_moves(*args):
            ref = await real(*args)
            async with engine.begin() as conn:
                await conn.execute(text('UPDATE runs SET workspace_id=NULL, workspace_owner_subject_id=NULL '
                                        'WHERE run_id=:r'), {'r': w.run_id})
            return ref
        w.writes.write = then_moves
        outputs = _outputs(w, task)
        with execution_call(w, action):
            with pytest.raises(GuardViolation, match='origin changed'):
                await outputs._put(outputs._live(), SCRATCH)
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == [row['blob_name']]
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_output_files_row_without_its_owned_write_is_refused(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, outs = await _admit(w, task)
        outputs = _outputs(w, task)

        class Bypass(_OutputArtifacts):  # bytes that never went through the port (the legacy raw put)
            async def put(self, scope, data, media_type):
                return await w.artifacts.put(scope, data, media_type)
        import agentogami.hosts.sandbox_outputs as module
        original = module._OutputArtifacts
        module._OutputArtifacts = Bypass
        try:
            with execution_call(w, action):
                with pytest.raises(GuardViolation, match='owned write'):
                    await outputs.promote(_principal(w), req, outs, {})
        finally:
            module._OutputArtifacts = original
        assert await _files_rows(w) == []
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_put_into_a_preparing_workspace_refuses_before_any_byte(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, outs = await _admit(w, task)
        outputs = _outputs(w, task)
        await asyncio.to_thread(w.store._prepare_retirement, w.wid, principal=_principal_binding(w),
                                retirement_id=NONCE)
        with execution_call(w, action):
            with pytest.raises(GuardViolation, match='preparing'):
                await outputs._put(outputs._live(), SCRATCH)
            with pytest.raises(GuardViolation, match='preparing'):
                await outputs.promote(_principal(w), req, outs, {})
        rows = await _intents(w)
        assert {r['state'] for r in rows} == {'pending'} and _files(w.root) == [], 'bytes reached a preparing workspace'
        assert await _files_rows(w) == []
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_sandbox_put_cancelled_after_the_write_keeps_the_intent_pending(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, _, _ = await _admit(w, task)
        stop = [False]
        real = w.writes.write

        async def then_cancel(*args):
            ref = await real(*args)
            stop[0] = True
            return ref
        w.writes.write = then_cancel
        outputs = _outputs(w, task)
        with execution_call(w, action, cancelled=lambda: stop[0]):
            with pytest.raises(GuardViolation):
                await outputs._put(outputs._live(), SCRATCH)
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == [row['blob_name']]
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Each caller reaches the REAL port callback (OwnedArtifactWrites.write), not a stand-in.
# ---------------------------------------------------------------------------------------------------------

def _count_port_writes(monkeypatch):
    calls = []
    real = OwnedArtifactWrites.write

    async def counted(self, scope, workspace, intent, data):
        calls.append((workspace, intent.blob_name, data))
        return await real(self, scope, workspace, intent, data)
    monkeypatch.setattr(OwnedArtifactWrites, 'write', counted)
    return calls


@pytest.mark.postgres
def test_d272_sandbox_package_and_scaffold_inputs_reach_the_real_port_and_publish(runtime_db, tmp_path, monkeypatch):
    calls = _count_port_writes(monkeypatch)

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w, '-skill')
        # 1. run_in_sandbox: the pinned skill inputs written by manifest().
        action, req, _ = await _admit(w, task)
        skills = _outputs(w, task, skill_files={'skill/a.txt': b'skill a', 'skill/b.txt': b'skill b'})
        with execution_call(w, action):
            files = await skills.manifest(_principal(w), req)
        assert len(files) == 2 and len(calls) == 2 and all(c[0] == w.binding for c in calls), \
            'a skill input blob bypassed the owned port'
        # 2. install_packages: the wheels and requirements PackageOutputs writes.
        task = await _task(w, '-package')
        action, req, _ = await _admit(w, task, tool='install_packages', argv=('python', '-c', 'pass'))
        package = _outputs(w, task, PackageOutputs, installer=object(),
                           data={'.install/requirements.txt': b'six==1.17.0\n', '.install/wheels/x.whl': b'wheel'})
        package._code_request = req
        with execution_call(w, action):
            files = await package.manifest(_principal(w), req)
        assert len(files) == 2 and len(calls) == 4 and all(c[0] == w.binding for c in calls), \
            'a package input blob bypassed the owned port'
        # 3. test_scaffold: the exact scaffold snapshot ScaffoldOutputs pins.
        task = await _task(w, '-scaffold')
        content = 'print("scaffold")\n'
        snapshot = {'files': {'main.py': {'content': content, 'sha256': hashlib.sha256(content.encode()).hexdigest(),
                                          'size': len(content.encode())}}}
        action, req, _ = await _admit(w, task, tool='test_scaffold', argv=('python', '-c', 'pass'),
                                      extra={'scaffold': snapshot})
        with execution_call(w, action):
            scaffold = _outputs(w, task, ScaffoldOutputs)
            scaffold._code_request = req
            files = await scaffold.manifest(_principal(w), req)
        assert [f.path for f in files] == ['.scaffold/main.py'] and len(calls) == 5
        assert calls[-1][2] == content.encode() and calls[-1][0] == w.binding
        rows = await _intents(w)
        assert len(rows) == 5 and {r['state'] for r in rows} == {'published'}
        assert {(r['run_id'], r['workspace_id']) for r in rows} == {(w.run_id, w.wid)}
        assert _files(w.root) == sorted(r['blob_name'] for r in rows)
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_sandbox_route_builds_its_outputs_on_the_hosts_port(runtime_db, tmp_path, monkeypatch):
    """The production binding (`TaskSandboxHost.bind`, what open_kernel calls) hands the port to the outputs it
    builds for a run, so promote reaches the real port from the route, not only from a hand-built object."""
    from agentogami.hosts import task_sandbox
    calls = _count_port_writes(monkeypatch)

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        action, req, outs = await _admit(w, task)
        host = task_sandbox.TaskSandboxHost(
            image_digest=IMAGE, image='python@' + IMAGE, staging_root=tmp_path, scratch_quota_bytes=5 * 1024 * 1024,
            limits=ExecLimits(cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=24, wall_time_s=10.0,
                              output_bytes=4096),
            manifest_limit_bytes=65536, sandbox_python='python')
        scope = SimpleNamespace(skill_files={}, registry=SimpleNamespace(resolve=lambda tool: tool),
                                check=lambda *a, **k: _done(), scaffold=None, image_digest=None, installer=None)

        async def _done():
            return None
        seen = {}

        class Backend:
            async def run(self, request, limits):
                outputs = seen['outputs']
                await outputs.promote(_principal(w), request, outs, {'offer.txt': SCRATCH})
                return ExecResult(op_id=request.op_id, exit_code=0, stdout_excerpt='', stderr_excerpt='',
                                  truncated=False, timed_out=False, scratch_files=(), journal_ref='test-transport')

            async def result(self, op_id):
                return None
        real_outputs = task_sandbox.SandboxOutputs

        def recording(**kwargs):
            seen['outputs'] = real_outputs(**kwargs)
            return seen['outputs']
        monkeypatch.setattr(task_sandbox, 'SandboxOutputs', recording)
        monkeypatch.setattr(task_sandbox.TaskSandboxHost, 'backend', lambda self, journal, **kw: Backend())
        monkeypatch.setattr(task_sandbox._TaskSandboxRoute, 'journal', lambda self: None)
        binding = host.bind(units=w.units, fence=w.runtime.fence, artifacts=w.artifacts, clock=None,
                            execution_scope=scope, environment='dev', writes=w.writes)
        limits = ExecLimits(cpus=1.0, memory_bytes=1024, max_processes=2, wall_time_s=10.0, output_bytes=4096)
        with execution_call(w, action):
            built = binding.requests['run_in_sandbox'](action)
            await binding.backend.run(built, limits)
        assert len(calls) == 3 and all(c[0] == w.binding for c in calls), 'the route bypassed the owned port'
        assert {r['state'] for r in await _intents(w)} == {'published'}
    runtime_db.run(scenario)


class _Built(Exception):
    pass


@pytest.mark.postgres
@pytest.mark.parametrize('tool', ['test_scaffold', 'run_code'])
def test_d272_task_sandbox_route_hands_the_port_to_scaffold_and_package_outputs(runtime_db, tmp_path, monkeypatch, tool):
    """ScaffoldOutputs (test_scaffold) and PackageOutputs (run_code with an installation, and install_packages,
    which shares the same options) inherit the write path: the route must construct each with the port."""
    from agentogami.hosts import package_install, scaffold_execution, task_sandbox
    built = {}

    def record(name, real=None):
        def make(**kwargs):
            built[name] = kwargs
            if real is not None:
                return real(**kwargs)
            raise _Built()
        return make
    monkeypatch.setattr(task_sandbox, 'SandboxOutputs', record('sandbox', task_sandbox.SandboxOutputs))
    monkeypatch.setattr(scaffold_execution, 'ScaffoldOutputs', record('scaffold'))
    monkeypatch.setattr(package_install, 'PackageOutputs', record('package'))

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        args = None if tool == 'test_scaffold' else {'task': task, 'code': 'pass', 'installation': {'files': []}}
        action, req, _ = await _admit(w, task, tool=tool, args=args, extra=(
            {'scaffold': {'files': {}}} if tool == 'test_scaffold' else {'installation': {'files': []}}))
        host = task_sandbox.TaskSandboxHost(
            image_digest=IMAGE, image='python@' + IMAGE, staging_root=tmp_path, scratch_quota_bytes=5 * 1024 * 1024,
            limits=ExecLimits(cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=24, wall_time_s=10.0,
                              output_bytes=4096),
            manifest_limit_bytes=65536, sandbox_python='python')
        scope = SimpleNamespace(skill_files={}, registry=None, scaffold=object(), image_digest=None, installer=None)
        binding = host.bind(units=w.units, fence=w.runtime.fence, artifacts=w.artifacts, clock=None,
                            execution_scope=scope, environment='dev', writes=w.writes)
        limits = ExecLimits(cpus=1.0, memory_bytes=1024, max_processes=2, wall_time_s=10.0, output_bytes=4096)
        with execution_call(w, action):
            with pytest.raises(_Built):
                await binding.backend.run(binding.requests[tool](action), limits)
    runtime_db.run(scenario)
    assert built['sandbox']['writes'] is not None
    derived = 'scaffold' if tool == 'test_scaffold' else 'package'
    assert built[derived]['writes'] is built['sandbox']['writes'], f'the route built {derived} outputs without the port'


@pytest.mark.docker
@pytest.mark.postgres
def test_d272_real_docker_run_writes_task_outputs_and_scratch_through_the_owned_port(runtime_db, tmp_path, monkeypatch):
    """The production runner (DockerSandboxRunner + TaskSandboxRunner) with the real isolated container: the
    authoritative input, the stdout/stderr outputs and the scratch offer all go through the owned port."""
    from agentogami.adapters.sandbox_runner import DockerSandboxRunner
    from agentogami.capabilities.exec.journal import ExecutionJournal
    from agentogami.capabilities.tasks.workspace import Workspace
    from agentogami.hosts.sandbox_runner import TaskSandboxRunner
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts
    from runtime_harness import NOW
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    calls = _count_port_writes(monkeypatch)

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = await _task(w)
        guard = GuardedTaskArtifacts(w.artifacts, units=w.units, fence=w.runtime.fence, writes=w.writes)
        store = _store(w, guard.publishing(w.runtime.fence))
        with in_call(w):
            await Workspace(store, artifacts=guard).write(task, 'input.txt', 'authoritative bytes', write_key='input')
        assert len(calls) == 1  # the S4b path for the input
        argv = ['python', '-c', "from pathlib import Path; print(Path('input.txt').read_text());"
                                "Path('offer.txt').write_text('scratch offer')"]
        action, _, _ = await _admit(w, task, argv=argv)
        outputs = _outputs(w, task)
        outputs.image_digest = digest
        journal = ExecutionJournal(w.units, principal=_principal(w), run_id=w.run_id,
                                   generation=w.deps.identity.generation, clock=lambda: NOW)
        adapter = DockerSandboxRunner(approved_images={digest: 'python@' + digest}, authorize=outputs.authorize,
                                      read_blob=outputs.read_blob, journal=journal, staging_root=tmp_path,
                                      manifest_limit_bytes=65536, promote=outputs.promote, sandbox_python='python')
        bound = TaskSandboxRunner(adapter, outputs=outputs, scratch_quota_bytes=5 * 1024 * 1024)
        with execution_call(w, action):
            result = await bound.run(bound.request(action), ExecLimits(
                cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=24, wall_time_s=10.0, output_bytes=4096))
        assert result.exit_code == 0 and result.stdout_excerpt == 'authoritative bytes\n'
        [offer] = [f for f in result.scratch_files if f.path == 'offer.txt']
        assert await w.artifacts.open(offer.ref) == b'scratch offer'
        assert len(calls) == 4, 'stdout, stderr or the scratch offer bypassed the owned port'
        rows = await _intents(w)
        assert len(rows) == 4 and {r['state'] for r in rows} == {'published'}
        assert {(r['run_id'], r['workspace_id']) for r in rows} == {(w.run_id, w.wid)}
        assert _files(w.root) == sorted(r['blob_name'] for r in rows)
        # The collector keeps every named blob: nothing the intents own is unreferenced.
        assert await w.artifacts.collect_unreferenced(datetime.now(timezone.utc).replace(year=2100)) == 0
    runtime_db.run(scenario)
