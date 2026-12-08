"""item 10 slice S4a: conversation attachments on the owned write port.

An upload has no run. Its origin is the verified workspace attribution of its session (the host's
`owned_workspace`), and one upload produces up to three blobs (original, text, BM25 index): three pending
`artifact_write_intents` rows commit in ONE unit, with the conversation owner checked and the origin's final
lifecycle guard staged, BEFORE the first final/temporary byte. The existing dedup unit is split so no unit is
nested (a pool of one connection must complete); the SAME three intents are published in the unit that commits
the attachment metadata. Crash points of the blob packet (`b272-owned-blob-wiring-20261016.md`): before the
intent commit, after the intent before bytes, between blobs, after bytes before metadata, lost COMMIT answers.
Real threads and the real OS writer; synthetic payloads.
"""
import asyncio
import hashlib
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.contracts import GuardViolation, NotFound
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_artifacts import OwnedArtifactWrites, task_artifact_names
from agentogami.kernel.dispatch import attachments as attachment_module
from agentogami.kernel.dispatch.attachments import AttachmentService
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_lifecycle import register_workspace
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.engine import ISOLATION_LEVEL
from agentogami.kernel.state.session_digest import session_digest
from runtime_harness import principal

NONCE = '0123456789abcdef0123456789abcdef'
BODY = b'plain synthetic attachment text\n' * 16
NAME = 'notes.txt'


class _Crash(BaseException):
    """A process death at an exact point: nothing after it runs, no ordinary handler catches it."""


class _Units:
    """Hook the Nth unit this service opens (1-based): `before` runs at its pre-commit, `after` once it committed."""

    def __init__(self, units, hooks):
        self.units, self.hooks, self.opened = units, hooks, 0

    def __call__(self, scope):
        self.opened += 1
        before, after = self.hooks.get(self.opened, (None, None))
        unit = self.units(scope)

        class Wrapped:
            async def __aenter__(self_):
                opened = await unit.__aenter__()
                if before:
                    opened.before_commit(before)
                return opened

            async def __aexit__(self_, typ, exc, tb):
                result = await unit.__aexit__(typ, exc, tb)
                if exc is None and after:
                    await after()
                return result
        return Wrapped()


class _World:
    pass


async def _world(engine, tmp_path, *, hooks=None, register=True, ordinary=False):
    w = _World()
    w.client = 'd272-s4a-' + uuid4().hex[:12]
    w.actor = principal(client_id=w.client)
    w.scope = scope_of(w.actor)
    w.units = SqlUnitOfWorkFactory(engine)
    w.engine = engine
    w.store = WorkspaceStore(tmp_path / 'workspaces')
    w.wid = w.store.create('owner', principal=(w.actor.client_id, w.actor.tenant_id, w.actor.subject_id))
    w.binding = WorkspaceAttribution(workspace_id=w.wid, client_id=w.client, tenant_id=w.actor.tenant_id,
                                     subject_id=w.actor.subject_id, kind='user')
    if register:
        async with w.units(w.scope) as uow:
            await register_workspace(uow, w.binding)
    w.session = 'brain:' + w.wid
    w.root = tmp_path / 'artifacts'
    w.artifacts = FilesystemArtifactStore(w.root, client_id=w.client,
                                          referenced=task_artifact_names(w.units, w.client))
    w.products = ProductServices(tmp_path / 'workspaces', workspaces=w.store)
    w.writes = OwnedArtifactWrites(w.artifacts, w.products)
    w.opened = _Units(w.units, hooks or {})
    w.service = AttachmentService(units=w.opened, store=w.artifacts, writes=w.writes)
    w.marker = w.store.root / '.platform' / 'workspace-ids' / w.wid / 'preparing.json'
    return w


async def _intents(w):
    async with w.engine.connect() as conn:
        rows = await conn.execute(text('SELECT * FROM artifact_write_intents WHERE client_id=:c ORDER BY created_at, intent_id'),
                                  {'c': w.client})
        return [dict(row._mapping) for row in rows]


async def _count(w, table):
    async with w.engine.connect() as conn:
        return (await conn.execute(text(f'SELECT count(*) FROM {table} WHERE client_id=:c'), {'c': w.client})).scalar_one()


def _files(root: Path):
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def _principal_binding(w):
    return {'client_id': w.actor.client_id, 'tenant_id': w.actor.tenant_id, 'subject_id': w.actor.subject_id}


def _spy(w):
    """Record what is durable and on disk at the moment of each byte write."""
    seen = []
    real = w.writes.write

    async def observed(scope, workspace, intent, data):
        seen.append({'rows': await _intents(w), 'files': _files(w.root), 'intent': intent.intent_id})
        return await real(scope, workspace, intent, data)
    w.writes.write = observed
    return seen


async def _upload(w, data=BODY, name=NAME, **kwargs):
    kwargs.setdefault('workspace', w.binding)
    return await w.service.ingest(w.actor, w.session, data, name, **kwargs)


# ---------------------------------------------------------------------------------------------------------
# The ordinary path: three intents visible before the first byte, exact publication with the metadata.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_s4a_three_intents_are_committed_before_each_blob_and_published_with_the_metadata(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        seen = _spy(w)
        catalog = await _upload(w)
        assert len(seen) == 3, 'an upload is original + text + index'
        for position, step in enumerate(seen):
            # a separate connection: all three rows were COMMITTED (not just flushed) before blob #1
            assert len(step['rows']) == 3 and {r['state'] for r in step['rows']} == {'pending'}, position
            assert len(step['files']) == position, 'a byte existed before its predecessor completed'
            assert not [f for f in step['files'] if f.startswith('.tmp_')]
        rows = await _intents(w)
        assert {r['intent_id'] for r in rows} == {step['intent'] for step in seen}
        assert {r['state'] for r in rows} == {'published'} and all(r['published_at'] for r in rows)
        # the same origin and conversation on all three; an upload has no run
        assert {(r['workspace_id'], r['workspace_owner_subject_id'], r['owner_subject_id'], r['run_id'])
                for r in rows} == {(w.wid, w.actor.subject_id, w.actor.subject_id, None)}
        assert {r['session_digest'] for r in rows} == {session_digest(w.scope, w.session)}
        assert sorted(_files(w.root)) == sorted(r['blob_name'] for r in rows), 'a temp name survived publication'
        # the metadata references exactly the three intents' blobs
        async with engine.connect() as conn:
            artifacts = (await conn.execute(text('SELECT name, sha256, size FROM artifacts WHERE client_id=:c'),
                                            {'c': w.client})).all()
            [source] = (await conn.execute(text('SELECT * FROM attachment_sources WHERE client_id=:c'),
                                           {'c': w.client})).mappings().all()
        assert sorted((a.name, a.sha256, a.size) for a in artifacts) == sorted(
            (r['blob_name'], r['sha256'], r['size']) for r in rows)
        assert source['artifact_id'] == catalog.artifact_ref and source['session_id'] == w.session
        assert hashlib.sha256(BODY).hexdigest() in {r['sha256'] for r in rows}, 'the original bytes are one of the three'
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_session_digest_is_set_scope_bound_and_never_the_raw_session(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        await _upload(w)
        digests = {r['session_digest'] for r in await _intents(w)}
        assert digests == {session_digest(w.scope, w.session)}
        [digest] = digests
        assert len(digest) == 64 and w.session not in digest and w.wid not in digest
        other_tenant = scope_of(principal(client_id=w.client, tenant_id='t2'))
        assert session_digest(other_tenant, w.session) != digest
        assert session_digest(w.scope, w.session + 'x') != digest
        assert session_digest(w.scope, w.session) == digest
        for bad in ('', None, 3):
            with pytest.raises(ValueError):
                session_digest(w.scope, bad)
        from agentogami.contracts import Scope
        with pytest.raises(ValueError):
            session_digest(Scope.system(w.client), w.session)
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_an_unbound_session_uses_the_same_port_with_an_unproved_origin(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        seen = _spy(w)
        await w.service.ingest(w.actor, 'plain-session', BODY, NAME)  # no workspace attribution
        assert len(seen) == 3 and all(len(s['rows']) == 3 for s in seen)
        rows = await _intents(w)
        assert {(r['workspace_id'], r['workspace_owner_subject_id'], r['state']) for r in rows} == {
            (None, None, 'published')}
        assert {r['session_digest'] for r in rows} == {session_digest(w.scope, 'plain-session')}
    runtime_db.run(scenario)


def test_d272_s4a_followup_origin_pairs_only_a_workspace_session_with_its_workspace():
    wid = 'ws_0123456789ab'
    binding = WorkspaceAttribution(workspace_id=wid, client_id='c1', tenant_id='t1', subject_id='u1', kind='user')
    bound = 'session_' + '0' * 32
    origin = attachment_module._verified_origin
    # the normal cases: a workspace session with its workspace, a bound session with its workspace, a plain
    # session without one
    assert origin(principal(), 'brain:' + wid, binding) == binding
    assert origin(principal(), 'agent:' + wid, binding) == binding
    assert origin(principal(), bound, binding) == binding
    assert origin(principal(), 'plain-session', None) is None
    assert origin(principal(), bound, None) is None
    # a workspace session never goes without its workspace
    for session in ('brain:' + wid, 'agent:' + wid):
        with pytest.raises(GuardViolation):
            origin(principal(), session, None)
    # only a workspace session or a bound session takes a workspace origin
    for session in ('plain-session', 'session_' + '0' * 31, 'session_' + 'A' * 32):
        with pytest.raises(GuardViolation):
            origin(principal(), session, binding)


# ---------------------------------------------------------------------------------------------------------
# Crash points.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_s4a_crash_before_the_intent_commit_writes_no_byte(runtime_db, tmp_path):
    async def scenario(engine):
        async def die():
            raise RuntimeError('precommit crash')
        w = await _world(engine, tmp_path, hooks={2: (die, None)})  # unit 1 = dedup probe, unit 2 = the intents
        seen = _spy(w)
        with pytest.raises(RuntimeError, match='precommit'):
            await _upload(w)
        assert seen == [] and _files(w.root) == [] and not w.root.exists()
        assert await _intents(w) == [] and await _count(w, 'attachment_sources') == 0
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_unknown_intent_commit_answer_writes_no_byte_and_keeps_custody(runtime_db, tmp_path):
    async def scenario(engine):
        async def lost():
            raise _Crash()
        w = await _world(engine, tmp_path, hooks={2: (None, lost)})
        seen = _spy(w)
        with pytest.raises(_Crash):
            await _upload(w)
        rows = await _intents(w)
        assert seen == [] and _files(w.root) == [], 'a byte was written after an unknown intent COMMIT'
        assert len(rows) == 3 and {r['state'] for r in rows} == {'pending'}
        names = [n for r in rows for n in (r['blob_name'], r['temporary_name'])]
        assert await task_artifact_names(w.units, w.client)(names) == set(names), 'census dropped an intent name'
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_crash_after_intents_before_bytes_stays_pending_and_census_keeps_every_name(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)

        async def crash(*args):
            raise _Crash()
        w.writes.write = crash
        with pytest.raises(_Crash):
            await _upload(w)
        rows = await _intents(w)
        assert len(rows) == 3 and {r['state'] for r in rows} == {'pending'} and _files(w.root) == []
        names = [n for r in rows for n in (r['blob_name'], r['temporary_name'])]
        assert await task_artifact_names(w.units, w.client)(names) == set(names)
        assert await _count(w, 'attachment_sources') == 0 and await _count(w, 'artifacts') == 0
        # a retry plans afresh (new immutable names); the stranded plan stays custody, never reused or lost
        w.writes.write = OwnedArtifactWrites(w.artifacts, w.products).write
        await _upload(w)
        after = await _intents(w)
        assert len(after) == 6 and {r['state'] for r in after} == {'pending', 'published'}
        assert {r['intent_id'] for r in after if r['state'] == 'pending'} == {r['intent_id'] for r in rows}
        assert await _count(w, 'attachment_sources') == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_crash_between_blobs_keeps_the_exact_written_prefix_pending(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        real, calls = w.writes.write, []

        async def second_crashes(scope, workspace, intent, data):
            calls.append(intent.intent_id)
            if len(calls) == 2:
                raise _Crash()
            return await real(scope, workspace, intent, data)
        w.writes.write = second_crashes
        with pytest.raises(_Crash):
            await _upload(w)
        rows = {r['intent_id']: r for r in await _intents(w)}
        assert len(rows) == 3 and {r['state'] for r in rows.values()} == {'pending'}
        assert _files(w.root) == [rows[calls[0]]['blob_name']], 'exactly the first planned blob exists'
        assert await _count(w, 'attachment_sources') == 0
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_crash_after_bytes_before_metadata_leaves_three_pending_intents_with_their_bytes(runtime_db, tmp_path):
    async def scenario(engine):
        async def die():
            raise RuntimeError('metadata crash')
        w = await _world(engine, tmp_path, hooks={3: (die, None)})  # unit 3 = metadata + publication
        with pytest.raises(RuntimeError, match='metadata'):
            await _upload(w)
        rows = await _intents(w)
        assert len(rows) == 3 and {r['state'] for r in rows} == {'pending'} and all(r['published_at'] is None for r in rows)
        assert _files(w.root) == sorted(r['blob_name'] for r in rows)
        assert await _count(w, 'attachment_sources') == 0 and await _count(w, 'artifacts') == 0
        names = [n for r in rows for n in (r['blob_name'], r['temporary_name'])]
        assert await task_artifact_names(w.units, w.client)(names) == set(names)
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_lost_publication_answer_publishes_each_intent_exactly_once(runtime_db, tmp_path):
    async def scenario(engine):
        async def lost():
            raise _Crash()
        w = await _world(engine, tmp_path, hooks={3: (None, lost)})
        with pytest.raises(_Crash):
            await _upload(w)
        first = await _intents(w)
        assert len(first) == 3 and {r['state'] for r in first} == {'published'}
        assert await _count(w, 'attachment_sources') == 1 and await _count(w, 'artifacts') == 3
        # the retry is a dedup hit: no new plan, no new byte, the publication is untouched
        calls = _spy(w)
        retry = await _upload(w)
        assert calls == [] and retry.artifact_ref
        second = await _intents(w)
        assert [(r['intent_id'], r['state'], r['published_at']) for r in second] == [
            (r['intent_id'], r['state'], r['published_at']) for r in first]
        assert _files(w.root) == sorted(r['blob_name'] for r in first)
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Dedup still dedups, without nesting units (a pool of ONE connection must complete).
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_s4a_dedup_completes_with_a_pool_of_one_connection(runtime_db, tmp_path):
    async def scenario(_engine):
        engine = create_async_engine(runtime_db.schema.url, pool_size=1, max_overflow=0, pool_timeout=5,
                                     isolation_level=ISOLATION_LEVEL)
        try:
            w = await _world(engine, tmp_path)
            one = await asyncio.wait_for(_upload(w), 60)
            again = await asyncio.wait_for(_upload(w), 60)  # a dedup hit
            assert one == again
            racing = await asyncio.wait_for(asyncio.gather(
                _upload(w, b'second body\n' * 8, 'second.txt'), _upload(w, b'second body\n' * 8, 'second.txt')), 60)
            assert racing[0] == racing[1] and racing[0] != one
            assert await _count(w, 'attachment_sources') == 2
        finally:
            await engine.dispose()
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_dedup_hit_converts_nothing_and_writes_nothing(runtime_db, tmp_path, monkeypatch):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        original = attachment_module.convert_attachment
        conversions = []

        async def counted(*args):
            conversions.append(args)
            return await original(*args)
        monkeypatch.setattr(attachment_module, 'convert_attachment', counted)
        one = await _upload(w)
        seen = _spy(w)
        assert await _upload(w) == one
        assert len(conversions) == 1 and seen == []
        assert len(await _intents(w)) == 3 and await _count(w, 'attachment_sources') == 1
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_concurrent_identical_uploads_publish_one_source_and_every_intent(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        a, b = await asyncio.gather(_upload(w), _upload(w))
        assert a == b and await _count(w, 'attachment_sources') == 1 and await _count(w, 'artifacts') == 3
        rows = await _intents(w)
        # the loser's bytes are exact and held: its intents are published, never left pending with bytes present
        assert len(rows) in (3, 6) and {r['state'] for r in rows} == {'published'}
        assert _files(w.root) == sorted(r['blob_name'] for r in rows)
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Foreign attribution, retired and preparing workspaces.
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
@pytest.mark.parametrize('case', ['subject', 'tenant', 'client', 'unregistered', 'session_mismatch', 'not_user'])
def test_d272_s4a_foreign_attribution_is_refused_before_any_intent_or_byte(runtime_db, tmp_path, case):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        seen = _spy(w)
        other = w.store.create('owner', principal=(w.actor.client_id, w.actor.tenant_id, w.actor.subject_id))
        base = w.binding.model_dump()
        workspace, session = {
            'subject': (dict(base, subject_id='intruder'), w.session),
            'tenant': (dict(base, tenant_id='t2'), w.session),
            'client': (dict(base, client_id='another-client'), w.session),
            'unregistered': (dict(base, workspace_id=other), 'brain:' + other),
            'session_mismatch': (base, 'brain:' + other),
            'not_user': (dict(base, kind='service'), w.session),
        }[case]
        with pytest.raises((GuardViolation, ValueError)):
            await w.service.ingest(w.actor, session, BODY, NAME, workspace=WorkspaceAttribution(**workspace))
        assert seen == [] and await _intents(w) == [] and not w.root.exists()
        assert await _count(w, 'attachment_sources') == 0 and await _count(w, 'artifacts') == 0
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_foreign_conversation_is_refused_before_any_intent_or_byte(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        intruder = principal('intruder', client_id=w.client)
        await w.service.ingest(intruder, 'shared-name', BODY, NAME)  # the intruder owns this conversation
        before = await _intents(w)
        seen = _spy(w)
        with pytest.raises(NotFound):
            await w.service.ingest(w.actor, 'shared-name', b'other body\n' * 4, 'other.txt')
        assert seen == [] and await _intents(w) == before
        assert len(_files(w.root)) == 3
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('state', ['retiring', 'erased'])
def test_d272_s4a_retired_workspace_refuses_the_intent_and_every_byte(runtime_db, tmp_path, state):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        async with engine.begin() as conn:
            await conn.execute(text('UPDATE workspace_lifecycle SET state=:s WHERE workspace_id=:w'),
                               {'s': state, 'w': w.wid})
        seen = _spy(w)
        with pytest.raises(GuardViolation):
            await _upload(w)
        assert seen == [] and await _intents(w) == [] and not w.root.exists()
        assert await _count(w, 'attachment_sources') == 0
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_preparing_workspace_refuses_before_the_first_byte(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        await asyncio.to_thread(w.store._prepare_retirement, w.wid, principal=_principal_binding(w),
                                retirement_id=NONCE)
        assert w.marker.exists()
        with pytest.raises(GuardViolation, match='preparing'):
            await _upload(w)
        rows = await _intents(w)
        assert len(rows) == 3 and {r['state'] for r in rows} == {'pending'}, 'committed intents stay custody'
        assert _files(w.root) == [], 'a byte was written under a preparation marker'
        assert await _count(w, 'attachment_sources') == 0 and await _count(w, 'artifacts') == 0
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_d272_s4a_retirement_between_bytes_and_metadata_rolls_the_publication_back(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)

        async def retire():
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                                   {'w': w.wid})
        real = w.writes.write
        calls = []

        async def retire_after_last(scope, workspace, intent, data):
            ref = await real(scope, workspace, intent, data)
            calls.append(ref)
            if len(calls) == 3:
                await retire()
            return ref
        w.writes.write = retire_after_last
        with pytest.raises(GuardViolation):
            await _upload(w)
        rows = await _intents(w)
        assert len(rows) == 3 and {r['state'] for r in rows} == {'pending'}
        assert await _count(w, 'attachment_sources') == 0 and await _count(w, 'artifacts') == 0
    runtime_db.run(scenario)


# ---------------------------------------------------------------------------------------------------------
# Compatibility: a custom store keeps the bytes-first path; upload guards live elsewhere (host tests).
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_d272_s4a_a_service_without_a_port_keeps_the_bytes_first_path(runtime_db, tmp_path):
    async def scenario(engine):
        w = await _world(engine, tmp_path)
        legacy = AttachmentService(units=w.units, store=w.artifacts)
        catalog = await legacy.ingest(w.actor, w.session, BODY, NAME, workspace=w.binding)
        assert catalog.name == NAME and await _intents(w) == [] and len(_files(w.root)) == 3
        assert await legacy.ingest(w.actor, w.session, BODY, NAME) == catalog
    runtime_db.run(scenario)
