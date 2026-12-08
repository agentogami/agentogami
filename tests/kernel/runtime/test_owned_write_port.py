"""item 10 slice S3: the owned write port, wired for ArtifactSpill.

The private `artifact_write_intents` row (migration 0030) commits through the run fence and the final
workspace lifecycle guard BEFORE the first final/temporary byte; the exact planned write runs inside the
workspace OS writer (`WorkspaceStore.writer`) in one `finish_thread` call; publication marks that same intent
`published` in the unit that inserts the `artifacts` row. Crash points of the blob packet
(`b272-owned-blob-wiring-20261016.md`): before intent commit, after intent before bytes, during the temp write,
after rename before metadata, lost COMMIT answers. Real threads and the real OS writer; synthetic payloads.
"""
import asyncio
import hashlib
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.adapters.artifacts import filesystem as fs_adapter
from agentogami.contracts import (
    BlobRef, GuardViolation, RunIdentity, Scope, StaleGeneration, StateUnavailable,
)
from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_artifacts import OwnedArtifactWrites, task_artifact_names
from agentogami.kernel.dispatch import write_intents
from agentogami.kernel.dispatch.artifact_spill import ArtifactSpill
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_lifecycle import register_workspace
from agentogami.kernel.state import SqlUnitOfWorkFactory
from runtime_harness import Ports, make_runtime, principal

NONCE = '0123456789abcdef0123456789abcdef'
DATA = b'spilled synthetic result\n' * 64


class _Crash(BaseException):
    """A process death at an exact point: nothing after it runs, no ordinary handler catches it."""


class _World:
    pass


async def _world(engine, tmp_path, *, bound=True, products=True):
    w = _World()
    w.client = 'd272-s3-' + uuid4().hex[:12]
    w.actor = principal(client_id=w.client)
    w.scope = scope_of(w.actor)
    w.units = SqlUnitOfWorkFactory(engine)
    w.engine = engine
    w.store = WorkspaceStore(tmp_path / 'workspaces')
    w.wid = w.store.create('owner', principal=(w.actor.client_id, w.actor.tenant_id, w.actor.subject_id))
    w.binding = WorkspaceAttribution(workspace_id=w.wid, client_id=w.client, tenant_id=w.actor.tenant_id,
                                     subject_id=w.actor.subject_id, kind='user')
    async with w.units(w.scope) as uow:
        await register_workspace(uow, w.binding)
    w.runtime = make_runtime(engine, Ports(), client_id=w.client)
    session = ('brain:' + w.wid) if bound else 'plain-session'
    w.run_id = await w.runtime._start_authenticated(w.actor, session, 'synthetic input', uuid4().hex,
                                                    _workspace=w.binding if bound else None)
    [w.lease] = await w.runtime.claim('d272-s3-worker', 1)
    w.deps = SimpleNamespace(identity=RunIdentity(
        principal=w.actor, acting_as=None, session_id=session, run_id=w.run_id, segment_id=w.lease.segment_id,
        root_run_id=w.run_id, parent_run_id=None, policy_revision=0, generation=w.lease.generation))
    w.root = tmp_path / 'artifacts'
    w.artifacts = FilesystemArtifactStore(w.root, client_id=w.client,
                                          referenced=task_artifact_names(w.units, w.client))
    w.products = ProductServices(tmp_path / 'workspaces', workspaces=w.store) if products else None
    w.writes = OwnedArtifactWrites(w.artifacts, w.products)
    w.spill = ArtifactSpill(store=w.artifacts, units=w.units, fence=w.runtime.fence, writes=w.writes)
    w.marker = w.store.root / '.platform' / 'workspace-ids' / w.wid / 'preparing.json'
    return w


async def _intents(w):
    async with w.engine.connect() as conn:
        rows = await conn.execute(text('SELECT * FROM artifact_write_intents WHERE client_id=:c ORDER BY created_at'),
                                  {'c': w.client})
        return [dict(row._mapping) for row in rows]


async def _artifact_rows(w):
    async with w.engine.connect() as conn:
        rows = await conn.execute(text('SELECT * FROM artifacts WHERE client_id=:c'), {'c': w.client})
        return [dict(row._mapping) for row in rows]


def _files(root: Path):
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def _principal_binding(w):
    return {'client_id': w.actor.client_id, 'tenant_id': w.actor.tenant_id, 'subject_id': w.actor.subject_id}


def _intent_of(row):
    return write_intents.WriteIntent(intent_id=row['intent_id'], blob_name=row['blob_name'],
                                     temporary_name=row['temporary_name'], sha256=row['sha256'], size=row['size'])


# ---------------------------------------------------------------------------------------------------------
# The ordinary path: intent first (visible from another transaction before any byte), exact publication.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_intent_is_committed_and_visible_before_the_first_byte(runtime_db, tmp_path):
    seen = {}

    async def scenario(engine):
        w = await _world(engine, tmp_path)
        real = w.writes.write

        async def observed(scope, workspace, intent, data):
            seen['rows'] = await _intents(w)  # a separate connection: committed, not just flushed
            seen['files'] = _files(w.root)
            seen['workspace'] = workspace
            return await real(scope, workspace, intent, data)
        w.writes.write = observed
        artifact_id = await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        [pending] = seen['rows']
        assert pending['state'] == 'pending' and pending['published_at'] is None
        assert seen['files'] == [], 'a byte existed before the intent committed'
        assert seen['workspace'] == w.binding
        [published] = await _intents(w)
        [artifact] = await _artifact_rows(w)
        assert artifact['artifact_id'] == artifact_id
        assert published['intent_id'] == pending['intent_id'] and published['state'] == 'published'
        assert published['published_at'] is not None
        assert (artifact['name'], artifact['sha256'], artifact['size']) == (
            pending['blob_name'], pending['sha256'], pending['size'])
        assert pending['sha256'] == hashlib.sha256(DATA).hexdigest() and pending['size'] == len(DATA)
        assert _files(w.root) == [pending['blob_name']], 'the temp name must be gone after publication'
        ref = BlobRef(name=artifact['name'], sha256=artifact['sha256'], size=artifact['size'])
        assert await w.artifacts.open(ref) == DATA
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_intent_rows_are_scoped_exactly(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path / 'a')
        other = await _world(engine, tmp_path / 'b')
        await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        [row] = await _intents(w)
        assert {k: row[k] for k in ('client_id', 'tenant_id', 'owner_subject_id', 'workspace_id',
                                    'workspace_owner_subject_id', 'run_id', 'session_digest')} == {
            'client_id': w.client, 'tenant_id': w.actor.tenant_id, 'owner_subject_id': w.actor.subject_id,
            'workspace_id': w.wid, 'workspace_owner_subject_id': w.actor.subject_id, 'run_id': w.run_id,
            'session_digest': None}
        assert await _intents(other) == []
        names = [row['blob_name'], row['temporary_name']]
        async with w.units(Scope.system(w.client)) as uow:
            assert await write_intents.intent_names(uow, names) == set(names)
        async with w.units(Scope.system(other.client)) as uow:
            assert await write_intents.intent_names(uow, names) == set(), 'another client saw the names'
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_unbound_run_writes_through_the_same_port_with_null_origin(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path, bound=False)
        entered = []
        original = w.store.writer
        w.store.writer = lambda *a, **k: entered.append(a) or original(*a, **k)
        await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        [row] = await _intents(w)
        assert (row['workspace_id'], row['workspace_owner_subject_id'], row['state']) == (None, None, 'published')
        assert entered == [], 'an unbound write must not enter a workspace it has no proof for'
        assert _files(w.root) == [row['blob_name']]
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Crash points.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_crash_before_intent_commit_leaves_no_intent_and_no_bytes(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        real = w.runtime.fence

        async def crashing(uow, fence):
            await real(uow, fence)
            raise _Crash()
        w.spill = ArtifactSpill(store=w.artifacts, units=w.units, fence=crashing, writes=w.writes)
        with pytest.raises(_Crash):
            await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        assert await _intents(w) == []
        assert not w.root.exists(), 'planning created the artifact directory or a file'
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('state', ['retiring', 'erased'])
def test_d272_retirement_winner_prevents_the_intent_and_every_byte(runtime_db, tmp_path, state):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        async with engine.begin() as conn:
            await conn.execute(text('UPDATE workspace_lifecycle SET state=:s WHERE workspace_id=:w'),
                               {'s': state, 'w': w.wid})
        calls = []
        real = w.writes.write

        async def counted(*args):
            calls.append(args)
            return await real(*args)
        w.writes.write = counted
        with pytest.raises(GuardViolation):
            await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        assert await _intents(w) == [] and calls == [] and not w.root.exists()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_crash_after_intent_before_bytes_is_retained_and_exactly_replayable(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)

        async def crash(*args):
            raise _Crash()
        real = w.writes.write
        w.writes.write = crash
        with pytest.raises(_Crash):
            await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        [row] = await _intents(w)
        assert row['state'] == 'pending' and _files(w.root) == []
        names = [row['blob_name'], row['temporary_name']]
        assert await task_artifact_names(w.units, w.client)(names) == set(names), 'census dropped the intent'
        # Recovery replays the SAME immutable plan; it never allocates a fresh name.
        ref = await real(w.scope, w.binding, _intent_of(row), DATA)
        assert (ref.name, ref.sha256, ref.size) == (row['blob_name'], row['sha256'], row['size'])
        assert _files(w.root) == [row['blob_name']] and len(await _intents(w)) == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_failure_during_temp_write_retains_pending_custody(runtime_db, tmp_path, monkeypatch):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        real_fsync = fs_adapter.os.fsync

        def failing(fd):
            raise OSError('synthetic fsync failure')
        monkeypatch.setattr(fs_adapter.os, 'fsync', failing)
        with pytest.raises(OSError):
            await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        monkeypatch.setattr(fs_adapter.os, 'fsync', real_fsync)
        [row] = await _intents(w)
        assert row['state'] == 'pending'
        assert _files(w.root) == [], 'a failed write left a temp or final file'
        assert await _artifact_rows(w) == []
        # A process death mid-write leaves the exact planned temp; it is owned and the replay clears it.
        (w.root / row['temporary_name']).write_bytes(DATA[:7])
        names = [row['temporary_name']]
        assert await task_artifact_names(w.units, w.client)(names) == set(names)
        ref = await w.writes.write(w.scope, w.binding, _intent_of(row), DATA)
        assert ref.name == row['blob_name'] and _files(w.root) == [row['blob_name']]
        assert (w.root / row['blob_name']).read_bytes() == DATA
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_crash_after_rename_before_metadata_keeps_exact_bytes_owned(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        real, calls = w.runtime.fence, []

        async def second_fails(uow, fence):
            calls.append(fence)
            if len(calls) == 2:
                raise StaleGeneration('synthetic: the run moved on between the bytes and the row')
            return await real(uow, fence)
        w.spill = ArtifactSpill(store=w.artifacts, units=w.units, fence=second_fails, writes=w.writes)
        with pytest.raises(StaleGeneration):
            await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        [row] = await _intents(w)
        assert row['state'] == 'pending' and await _artifact_rows(w) == []
        final = w.root / row['blob_name']
        assert _files(w.root) == [row['blob_name']]
        assert hashlib.sha256(final.read_bytes()).hexdigest() == row['sha256'] and final.stat().st_size == row['size']
        from datetime import datetime, timedelta, timezone
        assert await w.artifacts.collect_unreferenced(datetime.now(timezone.utc) + timedelta(days=1)) == 0
        assert final.exists(), 'the sweep removed bytes a pending intent owns'
    runtime_db.run(scenario)


class _LostAnswer:
    """The unit commits; the answer to COMMIT is lost (the caller sees an unknown outcome)."""

    def __init__(self, units, lose):
        self._units, self._lose, self.opened = units, lose, 0

    def __call__(self, scope):
        self.opened += 1
        number, outer = self.opened, self

        class _Unit:
            async def __aenter__(self):
                self._inner = outer._units(scope)
                return await self._inner.__aenter__()

            async def __aexit__(self, *exc):
                result = await self._inner.__aexit__(*exc)
                if exc[0] is None and number in outer._lose:
                    raise StateUnavailable(commit_unknown=True)
                return result
        return _Unit()


@pytest.mark.postgres
def test_d272_unknown_intent_commit_writes_no_bytes_and_allocates_no_second_name(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        planned = []
        real_plan = w.writes.plan

        async def counted(*args):
            planned.append(args)
            return await real_plan(*args)
        w.writes.plan = counted
        lost = _LostAnswer(w.units, {1})
        w.spill = ArtifactSpill(store=w.artifacts, units=lost, fence=w.runtime.fence, writes=w.writes)
        with pytest.raises(StateUnavailable):
            await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        [row] = await _intents(w)
        assert row['state'] == 'pending', 'the committed intent must remain the custody record'
        assert len(planned) == 1 and lost.opened == 1, 'an unknown COMMIT retried or allocated again'
        assert _files(w.root) == [] and not w.root.exists()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_lost_publication_answer_keeps_one_published_intent(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        w.spill = ArtifactSpill(store=w.artifacts, units=_LostAnswer(w.units, {2}), fence=w.runtime.fence,
                                writes=w.writes)
        with pytest.raises(StateUnavailable):
            await w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain')
        [row] = await _intents(w)
        [artifact] = await _artifact_rows(w)
        assert row['state'] == 'published' and artifact['name'] == row['blob_name']
        assert _files(w.root) == [row['blob_name']]
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# The workspace writer: preparation drains a running write; a delayed callback is refused.
# ---------------------------------------------------------------------------------------------------------

def _pause_inside_writer(monkeypatch, store, wid):
    """Pause the REAL write thread after it acquired the workspace writer, before its first byte."""
    entered, release, held = threading.Event(), threading.Event(), []
    original = FilesystemArtifactStore._write_owned

    def paused(self, plan, data):
        held.append(str(store._find(wid).resolve()) in getattr(store._writer_depth, 'held', set()))
        entered.set()
        assert release.wait(20)
        return original(self, plan, data)
    monkeypatch.setattr(FilesystemArtifactStore, '_write_owned', paused)
    return entered, release, held


@pytest.mark.postgres
def test_d272_preparation_waits_for_a_running_owned_write(runtime_db, tmp_path, monkeypatch):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        entered, release, held = _pause_inside_writer(monkeypatch, w.store, w.wid)
        task = asyncio.create_task(w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain'))
        assert await asyncio.to_thread(entered.wait, 20)
        assert held == [True], 'the planned write ran outside the workspace OS writer'
        [row] = await _intents(w)
        seen, failure = {}, []

        def prepare():
            try:
                w.store._prepare_retirement(w.wid, principal=_principal_binding(w), retirement_id=NONCE)
                seen['final_after'] = (w.root / row['blob_name']).exists()
                seen['temp_after'] = (w.root / row['temporary_name']).exists()
            except BaseException as exc:  # reported to the test thread
                failure.append(exc)
        preparer = threading.Thread(target=prepare, daemon=True)
        preparer.start()
        await asyncio.sleep(0.4)
        assert preparer.is_alive(), 'preparation overtook a running owned write'
        assert not w.marker.exists()
        release.set()
        artifact_id = await task
        await asyncio.to_thread(preparer.join, 20)
        assert not preparer.is_alive() and not failure, failure
        assert seen == {'final_after': True, 'temp_after': False}, 'preparing.json landed before the bytes'
        assert w.marker.exists()
        [published] = await _intents(w)
        assert published['state'] == 'published' and artifact_id
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_other_process_preparation_refuses_within_its_bound_while_a_write_runs(runtime_db, tmp_path, monkeypatch):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        entered, release, _ = _pause_inside_writer(monkeypatch, w.store, w.wid)
        task = asyncio.create_task(w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain'))
        assert await asyncio.to_thread(entered.wait, 20)
        elsewhere = WorkspaceStore(w.store.root)  # its own in-process lock: only the OS lock excludes it
        try:
            with pytest.raises(WorkspaceError, match='busy'):
                await asyncio.to_thread(elsewhere._prepare_retirement, w.wid, principal=_principal_binding(w),
                                        retirement_id=NONCE)
            assert not w.marker.exists()
        finally:
            release.set()
        await task
        await asyncio.to_thread(elsewhere._prepare_retirement, w.wid, principal=_principal_binding(w),
                                retirement_id=NONCE)
        assert w.marker.exists()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_cancelled_spill_drains_the_write_thread_before_returning(runtime_db, tmp_path, monkeypatch):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        entered, release, _ = _pause_inside_writer(monkeypatch, w.store, w.wid)
        task = asyncio.create_task(w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain'))
        assert await asyncio.to_thread(entered.wait, 20)
        task.cancel()
        await asyncio.sleep(0.1)
        task.cancel()  # a second cancellation must not abandon the OS thread either
        await asyncio.sleep(0.1)
        assert not task.done(), 'cancellation returned while the OS thread still held the writer'
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        [row] = await _intents(w)
        assert row['state'] == 'pending', 'a cancelled spill must keep the intent as custody'
        assert _files(w.root) == [row['blob_name']]
        # The writer was released with the thread: preparation proceeds now.
        await asyncio.to_thread(w.store._prepare_retirement, w.wid, principal=_principal_binding(w),
                                retirement_id=NONCE)
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_delayed_callback_after_preparation_is_refused_without_bytes(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        waiting, release = threading.Event(), threading.Event()
        original = w.store.writer

        from contextlib import contextmanager

        @contextmanager
        def delayed(ws_id, **kwargs):
            waiting.set()
            assert release.wait(20)  # the callback is queued before it acquires the writer
            with original(ws_id, **kwargs):
                yield
        w.store.writer = delayed
        task = asyncio.create_task(w.spill.write(w.deps, tool_call_id='call-1', data=DATA, media_type='text/plain'))
        assert await asyncio.to_thread(waiting.wait, 20)
        [row] = await _intents(w)
        assert row['state'] == 'pending'
        await asyncio.to_thread(w.store._prepare_retirement, w.wid, principal=_principal_binding(w),
                                retirement_id=NONCE)
        release.set()
        with pytest.raises(GuardViolation, match='preparing'):
            await task
        assert _files(w.root) == [], 'a delayed callback wrote after preparation'
        [row] = await _intents(w)
        assert row['state'] == 'pending' and await _artifact_rows(w) == []
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Foreign workspace / tenant / missing product custody.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
@pytest.mark.parametrize('case', ['subject', 'tenant_scope', 'unknown_workspace', 'no_products', 'client'])
def test_d272_foreign_workspace_or_tenant_is_refused_before_any_byte(runtime_db, tmp_path, case):
    async def scenario(engine):
        w = await _world(engine, tmp_path, products=case != 'no_products')
        planned = await w.writes.plan(w.scope, DATA)
        intent = write_intents.new_intent(planned)
        scope, binding = w.scope, w.binding
        if case == 'subject':
            binding = binding.model_copy(update={'subject_id': 'someone-else'})
        elif case == 'tenant_scope':
            scope = Scope(client_id=w.client, tenant_id='another-tenant')
        elif case == 'unknown_workspace':
            binding = binding.model_copy(update={'workspace_id': 'ws_' + '0' * 12})
        elif case == 'client':
            binding = binding.model_copy(update={'client_id': 'another-client'})
        with pytest.raises(GuardViolation):
            await w.writes.write(scope, binding, intent, DATA)
        assert _files(w.root) == []
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_intent_insert_refuses_a_foreign_origin_or_scope(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        intent = write_intents.new_intent(await w.writes.plan(w.scope, DATA))
        foreign = w.binding.model_copy(update={'client_id': 'another-client'})
        for workspace, scope in ((foreign, w.scope), (w.binding, Scope.system(w.client))):
            with pytest.raises((GuardViolation, ValueError)):
                async with w.units(scope) as uow:
                    await write_intents.insert_intent(uow, intent, owner_subject_id=w.actor.subject_id,
                                                      workspace=workspace, run_id=w.run_id)
        assert await _intents(w) == []
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# The adapter's private planned write (no database).
# ---------------------------------------------------------------------------------------------------------

def _adapter(tmp_path):
    async def nothing(names):
        return set()
    return FilesystemArtifactStore(tmp_path / 'blobs', client_id='c1', referenced=nothing)


def test_d272_planning_is_allocation_only(tmp_path):
    store = _adapter(tmp_path)
    plan = asyncio.run(store._plan_owned(Scope(client_id='c1', tenant_id='t1'), DATA))
    assert not store.root.exists()
    assert fs_adapter._OWN_NAME.fullmatch(plan.blob_name) and fs_adapter._OWN_NAME.fullmatch(plan.temporary_name)
    assert plan.temporary_name.startswith(fs_adapter.TEMP_PREFIX)
    assert (plan.sha256, plan.size) == (hashlib.sha256(DATA).hexdigest(), len(DATA))
    with pytest.raises(ValueError):
        asyncio.run(store._plan_owned(Scope(client_id='c2', tenant_id='t1'), DATA))


def test_d272_planned_write_checks_bytes_and_never_overwrites_another_identity(tmp_path):
    store = _adapter(tmp_path)
    plan = asyncio.run(store._plan_owned(Scope(client_id='c1', tenant_id='t1'), DATA))
    with pytest.raises(ValueError):
        store._write_owned(plan, DATA + b'x')  # differs from the planned hash/size
    assert not store.root.exists()
    store.root.mkdir()
    (store.root / plan.blob_name).write_bytes(b'another identity')
    with pytest.raises(FileExistsError):
        store._write_owned(plan, DATA)
    assert (store.root / plan.blob_name).read_bytes() == b'another identity'
    assert _files(store.root) == [plan.blob_name]


def test_d272_planned_write_replay_is_exact_and_idempotent(tmp_path):
    store = _adapter(tmp_path)
    plan = asyncio.run(store._plan_owned(Scope(client_id='c1', tenant_id='t1'), DATA))
    first = store._write_owned(plan, DATA)
    # A crash after link and before the temp unlink: both names, same bytes.
    (store.root / plan.temporary_name).write_bytes(DATA)
    second = store._write_owned(plan, DATA)
    assert first == second == BlobRef(name=plan.blob_name, sha256=plan.sha256, size=plan.size)
    assert _files(store.root) == [plan.blob_name]


def test_d272_planned_write_never_replaces_a_final_that_appears_mid_write(tmp_path, monkeypatch):
    store = _adapter(tmp_path)
    plan = asyncio.run(store._plan_owned(Scope(client_id='c1', tenant_id='t1'), DATA))
    real_fsync = fs_adapter.os.fsync

    def racing(fd):
        real_fsync(fd)
        if not (store.root / plan.blob_name).exists():
            (store.root / plan.blob_name).write_bytes(b'another identity')  # appears after the pre-check
    monkeypatch.setattr(fs_adapter.os, 'fsync', racing)
    with pytest.raises(FileExistsError):
        store._write_owned(plan, DATA)
    assert (store.root / plan.blob_name).read_bytes() == b'another identity'
    assert _files(store.root) == [plan.blob_name], 'the temp must be removed on a refused publish'
