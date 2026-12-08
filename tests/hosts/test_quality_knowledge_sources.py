"""04.96 (pattern): cases from the client's own indexed knowledge, hash-pinned.

Real forward migrations, a real pgvector store, real admitted workspace runs. Fakes only
where a live model would be: embeddings are synthetic and no retrieval/embedding call is made.
"""
import asyncio
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

# Standalone runs do not collect tests/kernel/runtime, which puts its harness on sys.path.
sys.path.append(str(Path(__file__).parents[1] / 'kernel' / 'runtime'))
from runtime_harness import Ports, make_runtime, migrated_runtime_db, principal

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, PgvectorRetriever
from agentogami.capabilities.quality.generation import GenerationRequest, SourceRef, generate_cases
from agentogami.capabilities.quality.generation_sources import knowledge_chunk_digest, knowledge_source_ref
from agentogami.capabilities.quality.models import canonical
from agentogami.contracts import GuardViolation, Scope, TenantScope
from agentogami.hosts.quality_generation import QualityGeneration
from agentogami.hosts.quality_knowledge_sources import QualityKnowledgeSources
from agentogami.kernel.dispatch.capability import _authorized
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.db import PgSchema


@pytest.fixture(scope='module')
def db(pg_schema: PgSchema):
    yield from migrated_runtime_db(pg_schema)


PAGE = 'https://shop.example/returns'
SID = hashlib.sha256(('pages:' + PAGE).encode()).hexdigest()  # knowledge.py _publish's source key
TEXT = 'Returns policy\nChunk 1 of 1\n\nYou may return an unused item within 30 days for a full refund.'
OWN = TenantScope(client_id='c1', tenant_id='t1')


def fresh_index():
    return 'idx-' + uuid4().hex[:10]


def vector(*values):
    return EmbeddingVector('offline', 768, tuple(values) + (0.,) * (768 - len(values)))


async def attributed_run(engine, subject='u1'):
    """A real admitted brain run attributed to a fresh workspace (the runtime's own start)."""
    binding = WorkspaceAttribution(workspace_id='ws_' + uuid4().hex[:12], client_id='c1', tenant_id='t1',
        subject_id=subject, kind='user')
    async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
        await lifecycle.register_workspace(uow, binding)
    runtime = make_runtime(engine, Ports())
    run_id = await runtime._start_authenticated(principal(subject), 'brain:' + binding.workspace_id,
        'index my returns page', uuid4().hex, _workspace=binding)
    async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
        return binding.workspace_id, await uow.runs.get(run_id)


async def ingest(store, run, *, index, chunk_id='chunk-returns', text=TEXT, scope=OWN, complete=True,
                 owner=None, page=PAGE, content='1' * 64, job=None):
    """The ingest service's own writes: create_index, replace_source, then a complete owned job."""
    await store.create_index(index, scope=scope, model_id='offline', dimensions=768)
    source_id = hashlib.sha256(('pages:' + page).encode()).hexdigest()
    await store.replace_source(index, source_id, scope=scope, kind='page', source=page, content_sha256=content,
        chunks=[KnowledgeChunk(chunk_id, text, vector(1., 0., 0.))])
    job = job or 'job-' + uuid4().hex[:8]
    owner = owner or run.principal.subject_id
    await store.start_job(index, job, scope=scope, cost={'amount': None, 'usage_complete': False},
        owner_subject_id=owner, run_id=run.run_id, selection={'kind': 'pages', 'sources': [page]})
    await store.claim_job(job, scope=scope, owner_subject_id=owner, run_id=run.run_id)
    await store.finish_job(job, scope=scope, owner_subject_id=owner, run_id=run.run_id, pages_read=1,
        pages_skipped=[], chunks=1, tokens=10, cost={'amount': None, 'usage_complete': True},
        state='complete' if complete else 'partial', attempt_ids=[])


def reference(index, chunk_id='chunk-returns', text=TEXT, content='1' * 64, page=PAGE):
    """The ref a tool would hand the brain for the chunk as ingested."""
    record = dict(chunk_id=chunk_id, source=page, position=1, total=1, text=text, content_sha256=content)
    return SourceRef(**knowledge_source_ref(index, record))


def generator(engine, store):
    return QualityGeneration(units=SqlUnitOfWorkFactory(engine), artifacts=None,
        knowledge=QualityKnowledgeSources(store))


def request(wid, *sources, tiles=('returns',)):
    return GenerationRequest(workspace_id=wid, draft_id='kn', expected_revision=None, sources=sources, tiles=tiles)


async def generated(engine, gen, run, ask):
    """The host's real source resolver inside generate_cases, as the native generator calls it."""
    async def resolve(_action, source):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=run.client_id, tenant_id=run.tenant_id)) as uow:
            return await gen._read(uow, run, source, ask)
    return await generate_cases(object(), ask, resolve=resolve)


def guarded_action(ask):
    return SimpleNamespace(prepared=SimpleNamespace(tool='propose_cases', args=ask.model_dump(mode='json',
        exclude_unset=True)), approval_id=None)


@pytest.mark.postgres
def test_knowledge_case_binds_exact_chunk_text_hash_and_required_citation(db, monkeypatch):
    async def never(*_args, **_kwargs):
        raise AssertionError('case generation called retrieval or embedding')
    monkeypatch.setattr(PgvectorRetriever, 'search', never)
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        ref = reference(index)
        payload = await generated(engine, generator(engine, store), run, request(wid, ref))
        [case] = [item for item in payload['cases'] if item['source'] == 'knowledge']
        assert case['lifecycle'] == 'draft' and case['tile'] == 'returns' and case['kind'] == 'question'
        criteria = case['expected']['criteria']
        # The exact chunk text and the required citation of that very chunk.
        assert any(TEXT in line for line in criteria)
        assert 'Cite this exact source: ' + PAGE + ' (chunk 1 of 1)' in criteria
        assert 'Returns policy' in case['input']
        # The case provenance carries the source pin that the chunk digest produced.
        import json
        assert json.loads(case['provenance'])['source_sha256'] == ref.sha256 == knowledge_chunk_digest(index,
            dict(chunk_id='chunk-returns', source=PAGE, position=1, total=1, text=TEXT, content_sha256='1' * 64))
    db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('foreign', ['tenant', 'client', 'subject', 'unfinished_job', 'other_workspace', 'bad_ref'])
def test_foreign_or_unowned_index_is_refused(db, foreign):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        other_wid, other_run = await attributed_run(engine)
        ref = reference(index)
        if foreign == 'tenant':
            await ingest(store, run, index=index, scope=TenantScope(client_id='c1', tenant_id='foreign'))
        elif foreign == 'client':
            await ingest(store, run, index=index, scope=TenantScope(client_id='other-client', tenant_id='t1'))
        elif foreign == 'subject':
            await ingest(store, run, index=index, owner='intruder')
        elif foreign == 'unfinished_job':
            await ingest(store, run, index=index, complete=False)
        elif foreign == 'other_workspace':
            await ingest(store, other_run, index=index)  # an own-tenant index built by another workspace's run
        else:
            await ingest(store, run, index=index)
            ref = SourceRef(kind='knowledge', source_id='no-separator', sha256=ref.sha256)
        with pytest.raises(GuardViolation, match='knowledge'):
            await generated(engine, generator(engine, store), run, request(wid, ref))
    db.run(scenario)


@pytest.mark.postgres
def test_unconfigured_knowledge_reader_never_falls_back_to_synthetic(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        bare = QualityGeneration(units=SqlUnitOfWorkFactory(engine), artifacts=None)
        with pytest.raises(GuardViolation, match='trusted read proof'):
            await generated(engine, bare, run, request(wid, reference(index)))
    db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['text', 'deleted'])
def test_changed_or_deleted_chunk_is_refused_at_generation_and_at_protected_request_time(db, change):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        gen, ref = generator(engine, store), reference(index)
        ask = request(wid, ref)
        action = guarded_action(ask)
        scope = Scope(client_id='c1', tenant_id='t1')
        payload = await generated(engine, gen, run, ask)
        token = gen._proposal.set((action, canonical(payload)))
        try:
            # Positive control: unchanged, the protected-request guard and final-use check pass.
            with _authorized(action):
                async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                    await gen.guard_before_root(uow, run, action)
                    await gen.guard_current_sources(uow, run, action)
            if change == 'text':
                altered = TEXT.replace('30 days', '90 days')
                await store.replace_source(index, SID, scope=OWN, kind='page', source=PAGE,
                    content_sha256='1' * 64, chunks=[KnowledgeChunk('chunk-returns', altered, vector(1., 0., 0.))])
            else:
                await store.replace_source(index, SID, scope=OWN, kind='page', source=PAGE,
                    content_sha256='2' * 64, chunks=[KnowledgeChunk('chunk-new', 'Other', vector(0., 1., 0.))])
            with pytest.raises(GuardViolation, match='knowledge'):
                await generated(engine, gen, run, ask)
            with _authorized(action):
                async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                    with pytest.raises(GuardViolation, match='knowledge'):
                        await gen.guard_before_root(uow, run, action)
                async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                    with pytest.raises(GuardViolation, match='knowledge'):
                        await gen.guard_current_sources(uow, run, action)
        finally:
            gen._proposal.reset(token)
    db.run(scenario)


@pytest.mark.postgres
def test_source_custody_blocks_a_reingest_until_the_draft_commits(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        gen, ref = generator(engine, store), reference(index)
        ask = request(wid, ref)
        action = guarded_action(ask)
        payload = await generated(engine, gen, run, ask)
        token = gen._proposal.set((action, canonical(payload)))
        try:
            with _authorized(action):
                async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
                    await gen.guard_before_root(uow, run, action)
                    replace = asyncio.create_task(store.replace_source(index, SID, scope=OWN,
                        kind='page', source=PAGE, content_sha256='1' * 64,
                        chunks=[KnowledgeChunk('chunk-returns', 'edited', vector(1., 0., 0.))]))
                    done, _ = await asyncio.wait({replace}, timeout=1.0)
                    assert not done, 'a re-ingest changed the chunk while the draft held its source custody'
            await asyncio.wait_for(replace, 10)
        finally:
            gen._proposal.reset(token)
    db.run(scenario)


@pytest.mark.postgres
def test_chunk_of_another_subjects_source_in_the_same_index_name_is_refused(db):
    """Ownership is per source: index names are tenant-wide, so another subject's page is not ours."""
    other_page = 'https://shop.example/other'
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        _, other_run = await attributed_run(engine, subject='u2')
        await ingest(store, run, index=index)
        await ingest(store, other_run, index=index, chunk_id='chunk-other', text='Other\nChunk 1 of 1\n\nsecret',
            page=other_page, content='3' * 64)
        gen = generator(engine, store)
        own = reference(index)
        theirs = reference(index, chunk_id='chunk-other', text='Other\nChunk 1 of 1\n\nsecret', page=other_page,
            content='3' * 64)
        assert (await generated(engine, gen, run, request(wid, own)))['cases']  # positive control
        with pytest.raises(GuardViolation, match='knowledge'):
            await generated(engine, gen, run, request(wid, theirs))
    db.run(scenario)


@pytest.mark.postgres
def test_one_chunk_is_one_case_on_one_tile_never_a_copy_per_tile(db):
    """G2: the review's probe, for knowledge: one chunk and eight tiles used to give eight identical cases."""
    tiles = tuple(f'tile{index}' for index in range(8))
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        ref = reference(index)
        with pytest.raises(ValueError, match='needs its tile'):   # F3: several tiles need the source's tile
            request(wid, ref, tiles=tiles)
        named = SourceRef(**{**ref.model_dump(), 'tile': 'tile5'})
        payload = await generated(engine, generator(engine, store), run, request(wid, named, tiles=tiles))
        assert [item['tile'] for item in payload['cases'] if item['source'] == 'knowledge'] == ['tile5']
    db.run(scenario)
