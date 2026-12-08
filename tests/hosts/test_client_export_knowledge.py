"""05.44: the owner's knowledge read for an export, against a real pgvector store and real admitted workspace runs.

Index names are tenant-wide, so the index alone proves nothing: only sources that a COMPLETE ingest job of this
owner, run in this workspace's own runs, selected may cross. Each foreign case below plants content that must stay.
"""
import hashlib
import json
from types import SimpleNamespace

import pytest

from test_quality_knowledge_sources import (OWN, PAGE, SID, TEXT, attributed_run, db, fresh_index, ingest,  # noqa: F401
                                            vector)
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
from agentogami.contracts import TenantScope
from agentogami.hosts.client_export_knowledge import current_digest, read_owned_index, render_index
from agentogami.kernel.state import SqlUnitOfWorkFactory


def host_of(engine):
    return SimpleNamespace(engine=engine, units=SqlUnitOfWorkFactory(engine))


@pytest.mark.postgres
def test_owner_reads_their_complete_sources_with_citation_labels_and_texts(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        export = await read_owned_index(host_of(engine), run.principal, wid, index)
        assert [(row['source_id'], row['kind'], row['source']) for row in export.sources] == [(SID, 'page', PAGE)]
        assert [(c['text'], c['position'], c['total']) for c in export.chunks] == [(TEXT, 1, 1)]
        assert (export.model_id, export.dimensions) == ('offline', 768)
        files = render_index(export)
        assert json.loads(files[f'knowledge/{index}/manifest.json'])['sources'][0]['chunks'] == 1
        assert 'embedding"' not in files[f'knowledge/{index}/chunks.jsonl'], 'no vector column is ever read'
    db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('foreign', ['tenant', 'client', 'subject', 'unfinished_job', 'other_workspace'])
def test_foreign_or_unowned_content_never_crosses(db, foreign):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        _, other_run = await attributed_run(engine)
        if foreign == 'tenant':
            await ingest(store, run, index=index, scope=TenantScope(client_id='c1', tenant_id='foreign'))
        elif foreign == 'client':
            await ingest(store, run, index=index, scope=TenantScope(client_id='other-client', tenant_id='t1'))
        elif foreign == 'subject':
            await ingest(store, run, index=index, owner='intruder')
        elif foreign == 'unfinished_job':
            await ingest(store, run, index=index, complete=False)
        else:
            await ingest(store, other_run, index=index)  # an own-tenant index built by another workspace's run
        export = await read_owned_index(host_of(engine), run.principal, wid, index)
        assert export.sources == () and export.chunks == (), foreign
    db.run(scenario)


@pytest.mark.postgres
def test_a_tenant_mates_source_in_the_same_index_is_left_out(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        other_wid, other_run = await attributed_run(engine, subject='u2')
        await ingest(store, run, index=index)
        mate_page = 'https://shop.example/private-notes'
        await store.replace_source(index, hashlib.sha256(('pages:' + mate_page).encode()).hexdigest(), scope=OWN,
            kind='page', source=mate_page, content_sha256='3' * 64,
            chunks=[KnowledgeChunk('mate-chunk', 'Colleague-only text.', vector(0., 1., 0.))])
        export = await read_owned_index(host_of(engine), run.principal, wid, index)
        assert [row['source'] for row in export.sources] == [PAGE]
        assert all('Colleague-only' not in chunk['text'] for chunk in export.chunks)
        # The colleague's own workspace does not see ours either.
        assert (await read_owned_index(host_of(engine), other_run.principal, other_wid, index)).sources == ()
    db.run(scenario)


@pytest.mark.postgres
def test_a_reingest_between_the_reads_changes_the_digest(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        taken = await read_owned_index(host_of(engine), run.principal, wid, index)
        assert await current_digest(host_of(engine), run.principal, wid, index) == taken.digest
        await store.replace_source(index, SID, scope=OWN, kind='page', source=PAGE, content_sha256='9' * 64,
            chunks=[KnowledgeChunk('chunk-returns', 'Changed.', vector(1., 0., 0.))])
        assert await current_digest(host_of(engine), run.principal, wid, index) != taken.digest
    db.run(scenario)


@pytest.mark.postgres
def test_a_missing_index_or_a_workspace_without_runs_is_empty_not_an_error(db):
    async def scenario(engine):
        wid, run = await attributed_run(engine)
        export = await read_owned_index(host_of(engine), run.principal, wid, fresh_index())
        assert (export.model_id, export.sources, export.chunks) == (None, (), ())
        assert (await read_owned_index(host_of(engine), run.principal, 'ws_unknown', fresh_index())).sources == ()
    db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['foreign_job', 'foreign_source'])
def test_job_and_source_scoping_are_each_enforced_on_their_own(db, case):
    """Each query is scoped by tenant by itself: a leak through one cannot hide behind the other's filter."""
    foreign = TenantScope(client_id='c1', tenant_id='foreign')

    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        page_chunks = [KnowledgeChunk('foreign-chunk', 'Foreign tenant text.', vector(1., 0., 0.))]
        for scope in (OWN, foreign):
            await store.create_index(index, scope=scope, model_id='offline', dimensions=768)
        if case == 'foreign_job':
            # Our tenant holds the source; only ANOTHER tenant holds the finished job that names it.
            await store.replace_source(index, SID, scope=OWN, kind='page', source=PAGE, content_sha256='1' * 64,
                chunks=[KnowledgeChunk('own-chunk', 'Own text.', vector(1., 0., 0.))])
            job_scope = foreign
        else:
            # Our tenant holds a finished job; only ANOTHER tenant holds the source it names.
            await store.replace_source(index, SID, scope=foreign, kind='page', source=PAGE, content_sha256='1' * 64,
                chunks=page_chunks)
            job_scope = OWN
        await store.start_job(index, 'j-' + case, scope=job_scope, cost={'amount': None, 'usage_complete': False},
            owner_subject_id=run.principal.subject_id, run_id=run.run_id,
            selection={'kind': 'pages', 'sources': [PAGE]})
        await store.claim_job('j-' + case, scope=job_scope, owner_subject_id=run.principal.subject_id, run_id=run.run_id)
        await store.finish_job('j-' + case, scope=job_scope, owner_subject_id=run.principal.subject_id,
            run_id=run.run_id, pages_read=1, pages_skipped=[], chunks=1, tokens=1,
            cost={'amount': None, 'usage_complete': True}, state='complete', attempt_ids=[])
        export = await read_owned_index(host_of(engine), run.principal, wid, index)
        assert export.sources == () and export.chunks == (), case
    db.run(scenario)


@pytest.mark.postgres
def test_another_tenants_chunks_of_the_same_index_and_source_id_never_join_ours(db):
    foreign = TenantScope(client_id='c1', tenant_id='foreign')

    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        await store.create_index(index, scope=foreign, model_id='offline', dimensions=768)
        await store.replace_source(index, SID, scope=foreign, kind='page', source=PAGE, content_sha256='1' * 64,
            chunks=[KnowledgeChunk('foreign-chunk', 'Foreign tenant text.', vector(1., 0., 0.))])
        export = await read_owned_index(host_of(engine), run.principal, wid, index)
        assert [chunk['text'] for chunk in export.chunks] == [TEXT]
    db.run(scenario)
