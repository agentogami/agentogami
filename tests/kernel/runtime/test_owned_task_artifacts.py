"""item 10 slice S4b: task artifacts and skill-task artifacts on the owned write port.

`GuardedTaskArtifacts.put` (ws_write / ws_edit file bytes) and `_SkillTaskArtifacts.put` (an approved skill
package's files) used to hold the run-fence unit around the raw `put`, so the bytes were written under a
database lock and before any ownership record. They now follow S3's three steps: (1) a unit with the caller's
real authority commits the pending `artifact_write_intents` row, (2) the host's port writes exactly that plan
inside the workspace writer with NO unit open, (3) the caller's metadata unit (the task-files fence for
ws_write, the `files` insert for a skill task) publishes that same intent next to the metadata row.
Real threads, real OS writer, synthetic payloads. Reuses S3's world (`test_owned_write_port`).
"""
import asyncio
import hashlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from agentogami.capabilities.tasks.workspace import Workspace
from agentogami.contracts import EffectClass, GuardViolation, RunDeps, RunFence, Scope, StateUnavailable
from agentogami.hosts import skill_task
from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, OwnedArtifactWrites, task_artifact_names
from agentogami.hosts.task_schema import task_tables
from agentogami.kernel.dispatch import write_intents
from agentogami.kernel.dispatch.namespaces import namespace_authority, namespace_call, namespace_context
from agentogami.kernel.state.namespaces import NamespaceStore
from runtime_harness import ROOT_SCOPE
from test_owned_write_port import (
    DATA, NONCE, _artifact_rows, _Crash, _files, _intents, _LostAnswer, _principal_binding, _world,
)


class _Stop:
    def is_set(self):
        return False

    def reason(self):
        return None

    def set(self, reason):
        raise AssertionError('unexpected stop')


@contextmanager
def in_call(w, *, effect=EffectClass.WRITE_IDEMPOTENT, cancelled=lambda: False):
    """The redeemed same-task tool call the guard requires (what dispatch opens around a task callback)."""
    key = (w.run_id, 'call')
    deps = RunDeps(identity=w.deps.identity, scope=ROOT_SCOPE, stop=_Stop())
    with namespace_authority(key, deps, 'tasks', effect, cancelled):
        with namespace_call(key):
            yield


def _guard(w, *, units=None, fence=None, owned=True):
    return GuardedTaskArtifacts(w.artifacts, units=units or w.units, fence=fence or w.runtime.fence,
                                writes=w.writes if owned else None)


async def _metadata_unit(w, guard, *, units=None, fence=None):
    """The caller's task-files unit: the guard-wrapped mutation fence opens it, COMMIT closes it."""
    publishing = guard.publishing(fence or w.runtime.fence)
    async with (units or w.units)(w.scope) as uow:
        return await publishing(uow, RunFence(run_id=w.run_id, generation=w.deps.identity.generation))


async def _run_row_is_free(engine, run_id):
    """True when ANOTHER connection can take the run row lock right now (no unit holds it)."""
    async with engine.connect() as other:
        try:
            await other.execute(text('SELECT 1 FROM runs WHERE run_id=:r FOR UPDATE NOWAIT'), {'r': run_id})
            return True
        except Exception as exc:
            if getattr(getattr(exc, 'orig', None), 'sqlstate', None) == '55P03':
                return False
            raise
        finally:
            await other.rollback()


def _as_intent(row):
    return write_intents.WriteIntent(intent_id=row['intent_id'], blob_name=row['blob_name'],
                                     temporary_name=row['temporary_name'], sha256=row['sha256'], size=row['size'])


# ---------------------------------------------------------------------------------------------------------
# The split: intent first with the caller's authority, bytes with NO unit open, publication with the metadata.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_task_put_commits_the_intent_first_writes_without_a_unit_and_publishes_with_the_metadata(
        runtime_db, tmp_path):
    seen = {}

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        real = w.writes.write

        async def observed(scope, workspace, intent, data):
            seen['rows'] = await _intents(w)  # committed, seen from another connection
            seen['files'] = _files(w.root)
            seen['workspace'] = workspace
            seen['run_free'] = await _run_row_is_free(engine, w.run_id)
            return await real(scope, workspace, intent, data)
        w.writes.write = observed
        with in_call(w):
            ref = await guard.put(w.scope, DATA, 'text/plain; charset=utf-8')
            [pending] = seen['rows']
            assert pending['state'] == 'pending' and seen['files'] == [], 'a byte existed before the intent'
            assert seen['run_free'], 'the run-fence unit was still held around the byte write'
            assert seen['workspace'] == w.binding
            assert (ref.name, ref.sha256, ref.size) == (pending['blob_name'], pending['sha256'], pending['size'])
            assert pending['sha256'] == hashlib.sha256(DATA).hexdigest()
            # Written, but not yet published: the metadata unit has not run.
            [still] = await _intents(w)
            assert still['state'] == 'pending' and _files(w.root) == [ref.name]
            await _metadata_unit(w, guard)
        [published] = await _intents(w)
        assert published['state'] == 'published' and published['published_at'] is not None
        assert (published['run_id'], published['workspace_id'], published['workspace_owner_subject_id']) == (
            w.run_id, w.wid, w.actor.subject_id)
        assert published['session_digest'] is None
        assert await w.artifacts.open(ref) == DATA
        assert _files(w.root) == [ref.name], 'the temp name must be gone after the owned write'
        with in_call(w):  # nothing is left handed off: a second metadata unit publishes nothing more
            await _metadata_unit(w, guard)
        assert len(await _intents(w)) == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_put_without_the_port_keeps_the_legacy_bytes_first_path(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w, owned=False)
        with in_call(w):
            ref = await guard.put(w.scope, DATA, 'text/plain')
            await _metadata_unit(w, guard)
        assert await _intents(w) == [], 'a custom store has no port: its bytes stay unattributed'
        assert await w.artifacts.open(ref) == DATA
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Crash points.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_task_put_crash_before_intent_commit_leaves_no_intent_and_no_bytes(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        real = w.runtime.fence

        async def crashing(uow, fence):
            await real(uow, fence)
            raise _Crash()
        guard = _guard(w, fence=crashing)
        with in_call(w):
            with pytest.raises(_Crash):
                await guard.put(w.scope, DATA, 'text/plain')
        await_metadata = _guard(w)
        with in_call(w):
            await _metadata_unit(w, await_metadata)
        assert await _intents(w) == []
        assert not w.root.exists(), 'planning or the failed unit created the artifact directory or a file'
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_put_intent_committed_crash_before_bytes_is_pending_and_census_keeps_the_names(
        runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)

        async def crash(*args):
            raise _Crash()
        real = w.writes.write
        w.writes.write = crash
        with in_call(w):
            with pytest.raises(_Crash):
                await guard.put(w.scope, DATA, 'text/plain')
            await _metadata_unit(w, guard)  # nothing was handed off, so nothing is published
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == []
        names = [row['blob_name'], row['temporary_name']]
        assert await task_artifact_names(w.units, w.client)(names) == set(names), 'census dropped the intent'
        ref = await real(w.scope, w.binding, _as_intent(row), DATA)  # recovery replays the SAME immutable plan
        assert ref.name == row['blob_name'] and len(await _intents(w)) == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_put_lost_publication_answer_keeps_one_published_intent(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        with in_call(w):
            ref = await guard.put(w.scope, DATA, 'text/plain')
            with pytest.raises(StateUnavailable):
                await _metadata_unit(w, guard, units=_LostAnswer(w.units, {1}))
        [row] = await _intents(w)
        assert row['state'] == 'published' and row['blob_name'] == ref.name
        assert _files(w.root) == [ref.name] and (w.root / ref.name).read_bytes() == DATA
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_put_metadata_unit_rolled_back_leaves_the_intent_pending_with_exact_bytes(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        real = w.runtime.fence

        async def then_fails(uow, fence):
            await real(uow, fence)
            raise GuardViolation('synthetic: the task changed before its files row')
        with in_call(w):
            ref = await guard.put(w.scope, DATA, 'text/plain')
            with pytest.raises(GuardViolation, match='synthetic'):
                await _metadata_unit(w, guard, fence=then_fails)
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == [ref.name]
        names = [row['blob_name'], row['temporary_name']]
        assert await task_artifact_names(w.units, w.client)(names) == set(names)
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Scope, origin, preparation.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_task_put_foreign_tenant_scope_is_refused_before_any_intent_or_byte(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        with in_call(w):
            with pytest.raises(GuardViolation):
                await guard.put(Scope(client_id=w.client, tenant_id='another-tenant'), DATA, 'text/plain')
            with pytest.raises(GuardViolation):
                await guard.put(Scope(client_id='another-client', tenant_id=w.actor.tenant_id), DATA, 'text/plain')
        assert await _intents(w) == [] and not w.root.exists()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_put_read_authority_or_missing_call_is_refused_before_any_intent(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        with pytest.raises(GuardViolation):  # no redeemed call at all
            await guard.put(w.scope, DATA, 'text/plain')
        with in_call(w, effect=EffectClass.READ):
            with pytest.raises(GuardViolation):
                await guard.put(w.scope, DATA, 'text/plain')
        assert await _intents(w) == [] and not w.root.exists()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_publication_is_refused_for_another_run_and_for_a_changed_origin(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        with in_call(w):
            await guard.put(w.scope, DATA, 'text/plain')
            other_run = SimpleNamespace(run_id='another-run')
            with pytest.raises(GuardViolation):
                async with w.units(w.scope) as uow:
                    await guard.publish_handed_off(uow, other_run)
            [row] = await _intents(w)
            assert row['state'] == 'pending', 'another run published this intent'
            # The refused attempt consumed the entry; a fresh put proves the origin recheck.
            await guard.put(w.scope, DATA + b'2', 'text/plain')
            async with engine.begin() as conn:
                await conn.execute(text('UPDATE runs SET workspace_id=NULL, workspace_owner_subject_id=NULL '
                                        'WHERE run_id=:r'), {'r': w.run_id})
            with pytest.raises(GuardViolation):
                await _metadata_unit(w, guard)
        assert {r['state'] for r in await _intents(w)} == {'pending'}
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_put_preparing_workspace_refuses_before_any_byte(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        await asyncio.to_thread(w.store._prepare_retirement, w.wid, principal=_principal_binding(w),
                                retirement_id=NONCE)
        with in_call(w):
            with pytest.raises(GuardViolation, match='preparing'):
                await guard.put(w.scope, DATA, 'text/plain')
            await _metadata_unit(w, guard)
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == [], 'bytes were written into a preparing workspace'
        assert await _artifact_rows(w) == []
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_task_put_cancelled_after_the_write_keeps_the_intent_pending(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        stop = [False]
        real = w.writes.write

        async def then_cancel(*args):
            ref = await real(*args)
            stop[0] = True
            return ref
        w.writes.write = then_cancel
        with in_call(w, cancelled=lambda: stop[0]):
            with pytest.raises(GuardViolation):
                await guard.put(w.scope, DATA, 'text/plain')
        stop[0] = False
        with in_call(w):
            await _metadata_unit(w, guard)
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == [row['blob_name']]
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Each caller reaches the REAL port callback (OwnedArtifactWrites.write), not a stand-in.
# ---------------------------------------------------------------------------------------------------------

def _count_port_writes(monkeypatch, *, before=None):
    calls = []
    real = OwnedArtifactWrites.write

    async def counted(self, scope, workspace, intent, data):
        calls.append((workspace, intent.blob_name))
        if before is not None:
            await before(scope, workspace, intent, data)
        return await real(self, scope, workspace, intent, data)
    monkeypatch.setattr(OwnedArtifactWrites, 'write', counted)
    return calls


def _task_values(w, task):
    p = w.actor
    return dict(task_id=task, principal={'client_id': p.client_id, 'tenant_id': p.tenant_id,
                                         'subject_id': p.subject_id},
                members=[], repository=None, base_revision=None, objective='The user exact objective.',
                source_message={'run_id': 'source-run', 'idx': 0, 'part': 0}, constraints=[], done_criteria=[],
                state='open', waiting_reason=None, scope_snapshot={}, spend_limit=100, max_runs=1,
                auto_resume=False, resume_cap=0, task_session_id='task-session-' + task,
                creation_key=task, fingerprint='original')


def _store(w, fence):
    return NamespaceStore('tasks', task_tables(), units=w.units, fence=fence, authority=namespace_context)


@pytest.mark.postgres
def test_d272_workspace_task_file_write_reaches_the_real_port_and_publishes_with_its_files_row(
        runtime_db, tmp_path, monkeypatch):
    calls = _count_port_writes(monkeypatch)

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        # The production store's fence is the guard-wrapped task mutation fence; here the plain run fence.
        store = _store(w, guard.publishing(w.runtime.fence))
        workspace = Workspace(store, artifacts=guard)
        task = 'task-' + w.run_id[:8]
        with in_call(w):
            async with store.transaction() as tx:
                await tx.insert('tasks', _task_values(w, task))
            receipt = await workspace.write(task, 'PLAN.md', 'first plan\n', write_key='k1')
            assert len(calls) == 1 and calls[0][0] == w.binding, 'the task write bypassed the owned port'
            [row] = await _intents(w)
            async with store.transaction() as tx:
                state = await tx.get('workspaces', task)
                file_row = await tx.get('files', state['manifest']['PLAN.md'])
            assert row['state'] == 'published' and file_row['blob_name'] == row['blob_name']
            assert (row['sha256'], row['size']) == (receipt['sha256'], receipt['size'])
            assert (await workspace.read(task, 'PLAN.md'))['content'] == 'first plan\n'
            # A same-key replay answers from the receipt; it only costs the one pre-write receipt check.
            assert await workspace.write(task, 'PLAN.md', 'first plan\n', write_key='k1') == receipt
            assert len(calls) == 1 and len(await _intents(w)) == 1
            second = await workspace.write(task, 'PLAN.md', 'second\n', base_hash=receipt['sha256'],
                                           write_key='k2')
            assert second['files_revision'] == 2
        rows = await _intents(w)
        assert [r['state'] for r in rows] == ['published', 'published'] and len(calls) == 2
        assert sorted(_files(w.root)) == sorted(r['blob_name'] for r in rows)
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_workspace_task_file_write_into_a_preparing_workspace_writes_no_file_row(
        runtime_db, tmp_path, monkeypatch):
    calls = _count_port_writes(monkeypatch)

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        guard = _guard(w)
        store = _store(w, guard.publishing(w.runtime.fence))
        workspace = Workspace(store, artifacts=guard)
        task = 'task-' + w.run_id[:8]
        with in_call(w):
            async with store.transaction() as tx:
                await tx.insert('tasks', _task_values(w, task))
            await asyncio.to_thread(w.store._prepare_retirement, w.wid, principal=_principal_binding(w),
                                    retirement_id=NONCE)
            with pytest.raises(GuardViolation, match='preparing'):
                await workspace.write(task, 'PLAN.md', 'x\n', write_key='k1')
            assert await workspace.list(task) == ()
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == [] and len(calls) == 1
    runtime_db.run(scenario)


def _skill_bound(w):
    """The SkillHost surface skill_task.stage uses: units, artifacts, product services, the run and approval
    checks (here the plain run fence; the approval checks have their own tests)."""
    async def run(uow, identity):
        return await w.runtime.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))

    async def check(uow, identity, action, wid):
        return await run(uow, identity)  # the real check ends by returning the checked run
    return SimpleNamespace(host=SimpleNamespace(units=w.units, artifacts=w.artifacts, products=w.products),
                           _run=run, _check=check, _live=lambda action=None: namespace_context())


PACKAGE = {'name': 'demo', 'pin': 'sha256:' + hashlib.sha256(b'demo').hexdigest(),
           'files': {'SKILL.md': '# Demo\nsynthetic skill text\n', 'notes.md': 'second file\n'}}


def _skill_action():
    return SimpleNamespace(prepared=SimpleNamespace(preconditions={'task_id': None, 'repository': 'org/repo'}),
                           idempotency_key='skill-key-1')


def _skill_action_for(task):
    action = _skill_action()
    action.prepared.preconditions['task_id'] = task
    return action


@pytest.mark.postgres
def test_d272_skill_task_artifacts_reach_the_real_port_and_publish_with_their_files_rows(
        runtime_db, tmp_path, monkeypatch):
    calls = _count_port_writes(monkeypatch)

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = 'task-' + w.run_id[:8]
        plain = _store(w, w.runtime.fence)
        bound, action = _skill_bound(w), _skill_action_for(task)
        with in_call(w):
            async with plain.transaction() as tx:
                await tx.insert('tasks', _task_values(w, task))
            written = await skill_task.stage(bound, w.deps.identity, action, PACKAGE)
            assert written['task_id'] == task
            plan = skill_task.package_files(PACKAGE)
            assert len(calls) == len(plan), 'a skill task artifact bypassed the owned port'
            assert all(c[0] == w.binding for c in calls)
            rows = await _intents(w)
            assert len(rows) == len(plan) and {r['state'] for r in rows} == {'published'}
            assert {(r['run_id'], r['workspace_id']) for r in rows} == {(w.run_id, w.wid)}
            async with plain.transaction() as tx:
                state = await tx.get('workspaces', task)
                blobs = {(await tx.get('files', fid))['blob_name'] for fid in state['manifest'].values()}
            assert blobs == {r['blob_name'] for r in rows}
            # The same key again is the immutable receipt: no new bytes, no new intent.
            assert await skill_task.stage(bound, w.deps.identity, action, PACKAGE) == written
        assert len(await _intents(w)) == len(plan) and len(calls) == len(plan)
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_skill_task_artifact_intent_commits_before_bytes_and_holds_no_unit_during_the_write(
        runtime_db, tmp_path, monkeypatch):
    seen = []

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = 'task-' + w.run_id[:8]
        plain = _store(w, w.runtime.fence)

        async def observe(scope, workspace, intent, data):
            seen.append((await _intents(w), _files(w.root), await _run_row_is_free(engine, w.run_id)))
        _count_port_writes(monkeypatch, before=observe)
        with in_call(w):
            async with plain.transaction() as tx:
                await tx.insert('tasks', _task_values(w, task))
            await skill_task.stage(_skill_bound(w), w.deps.identity, _skill_action_for(task), PACKAGE)
        assert len(seen) == len(PACKAGE['files']) + 1
        for index, (rows, files, free) in enumerate(seen):
            assert len(rows) == index + 1 and rows[-1]['state'] == 'pending' and free
            assert len(files) == index, 'bytes before the intent, or an earlier file lost'
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_skill_task_crash_before_bytes_leaves_a_pending_intent_and_no_files_row(
        runtime_db, tmp_path, monkeypatch):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = 'task-' + w.run_id[:8]
        plain = _store(w, w.runtime.fence)

        async def crash(scope, workspace, intent, data):
            raise _Crash()
        _count_port_writes(monkeypatch, before=crash)
        with in_call(w):
            async with plain.transaction() as tx:
                await tx.insert('tasks', _task_values(w, task))
            with pytest.raises(_Crash):
                await skill_task.stage(_skill_bound(w), w.deps.identity, _skill_action_for(task), PACKAGE)
            async with plain.transaction() as tx:
                assert await tx.get('workspaces', task) is None
        rows = await _intents(w)
        assert len(rows) == 1 and rows[0]['state'] == 'pending' and _files(w.root) == []
        names = [rows[0]['blob_name'], rows[0]['temporary_name']]
        assert await task_artifact_names(w.units, w.client)(names) == set(names)
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_skill_task_artifact_outside_the_approved_plan_or_scope_writes_nothing(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        task = 'task-' + w.run_id[:8]
        store = skill_task._SkillTaskStore(_skill_bound(w), w.deps.identity, _skill_action_for(task),
                                           skill_task.package_files(PACKAGE))
        artifacts = skill_task._SkillTaskArtifacts(store)
        with in_call(w):
            with pytest.raises(GuardViolation):
                await artifacts.put(w.scope, b'not in the approved plan', 'text/plain')
            with pytest.raises(GuardViolation):
                await artifacts.put(Scope(client_id=w.client, tenant_id='another-tenant'),
                                    next(iter(skill_task.package_files(PACKAGE).values())).encode(), 'text/plain')
        assert await _intents(w) == [] and not w.root.exists()
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# End to end: a real governed ws_write (admission, approval-free write, the real TaskPreflight mutation fence).
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_governed_ws_write_publishes_its_intent_through_the_real_task_mutation_fence(
        runtime_db, monkeypatch, tmp_path):
    import httpx
    from execute_harness import Call, StreamCensus, Turn
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.hosts.task_files import TaskFilePreflight
    from agentogami.kernel.compose import Composer
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    import test_tasks as tasks_test
    from test_dispatch_admission import resume
    from test_task_starter import starter_for

    monkeypatch.setattr(tasks_test, 'TOOLS', tasks_test.TOOLS | {'ws_write', 'ws_read'})
    rig, authority = tasks_test.task_rig(runtime_db, monkeypatch, max_runs=5, spend=2_000_000)
    created = tasks_test.task_start(rig)
    tasks_test.task_decide(rig, authority, created)
    resume(rig, created)
    [task] = tasks_test.task_rows(rig)
    original = Composer.__init__

    def owned(self, **kwargs):
        original(self, **kwargs)
        # What hosts/wiring.py:open_kernel wires (asserted in tests/hosts/test_wiring.py).
        self._tasks.file_preflight = TaskFilePreflight(kwargs['artifacts'])
        object.__setattr__(self._task_artifacts, '_writes', OwnedArtifactWrites(kwargs['artifacts'], None))
        self._tasks.blobs = self._task_artifacts
    monkeypatch.setattr(Composer, '__init__', owned)
    seen = []

    async def respond(sent):
        seen.append(sent)
        if len(seen) == 1:
            return Turn(calls=(Call('ws_write', {'task': task['task_id'], 'path': 'PLAN.md',
                                                  'content': '# Plan\nsynthetic\n'}),))
        return Turn(text='done')
    rig.census = StreamCensus([respond] * 6)

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        store = FilesystemArtifactStore(tmp_path / 'e2e-plan', client_id=rig.client_id,
                                        referenced=task_artifact_names(units, rig.client_id))
        async with httpx.AsyncClient(transport=rig.census) as client:
            wired = rig.wired

            async def with_store(*args, **kwargs):
                return await wired(*args, artifacts=store, **kwargs)
            rig.wired = with_store
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task['task_id'])
            run_id = await runtime._start_task(claim)
            [lease] = await runtime.claim('d272-s4b-worker', 1)
            await runtime.execute(lease)
            assert (await runtime.result(lease.run_id, rig.principal())).status.value == 'completed'
            return run_id, store.root
    run_id, root = runtime_db.run(scenario)
    [operation] = runtime_db.rows('operations', "run_id=:r AND tool='ws_write'", {'r': run_id})
    assert operation['status'] == 'succeeded'
    [intent] = runtime_db.rows('artifact_write_intents', 'client_id=:c', {'c': rig.client_id})
    assert intent['state'] == 'published' and intent['run_id'] == run_id, 'the task mutation fence did not publish'
    assert (intent['workspace_id'], intent['workspace_owner_subject_id']) == (None, None)
    assert _files(root) == [intent['blob_name']]
    from agentogami.hosts.task_schema import task_tables
    from sqlalchemy import select
    table = task_tables()['files'].table

    async def file_rows(engine):
        async with engine.connect() as conn:
            return (await conn.execute(select(table).where(table.c.client_id == rig.client_id))).mappings().all()
    [file_row] = runtime_db.run(file_rows)
    assert (file_row['blob_name'], file_row['sha256'], file_row['size']) == (
        intent['blob_name'], intent['sha256'], intent['size'])
