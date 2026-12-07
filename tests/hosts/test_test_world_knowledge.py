"""04.97 private snapshot adapter: actual PG copy, no approval/publication claim."""
from importlib import import_module, util
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from test_api import api_db

from agentogami.contracts import TenantScope
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_world_knowledge_copies_exact_pins_and_preserves_two_world_scope(api_db):
    assert util.find_spec('agentogami.hosts.test_world_knowledge') is not None, '04.97 pinned knowledge snapshot is missing'
    module = import_module('agentogami.hosts.test_world_knowledge')
    from agentogami.capabilities.knowledge.store import (KnowledgeStore, KnowledgeChunk,
        PgvectorRetriever, chunk_rows, indexes)
    from agentogami.adapters.test_world.postgres import ScratchPostgres, validate_database
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    from world_support import database
    vector = EmbeddingVector('offline', 768, (1.,) + (0.,) * 767)
    async def scenario():
        engine, names = api_db.engine(), ['quality_' + uuid4().hex for _ in range(2)]
        resources, store = ScratchPostgres(engine), KnowledgeStore(engine)
        scopes = [TenantScope(client_id='world-copy-' + uuid4().hex, tenant_id=value) for value in ('a', 'b')]
        refs = []
        try:
            for number, scope in enumerate(scopes):
                await store.create_index('manuals', scope=scope, model_id='offline', dimensions=768)
                await store.replace_source('manuals', 'doc', scope=scope, kind='document', source='snapshot.pdf',
                    content_sha256=str(number + 1) * 64,
                    chunks=[KnowledgeChunk('passage', 'frozen-world-' + str(number), vector)])
                # Each scope's source has an OCR job (a card reads its state from `ocr_jobs`); a world copies its own scope's only
                await store.set_ocr_job('manuals', 'doc', scope=scope, workspace_id=None, content_sha256=str(number + 1) * 64,
                    document={'name': 'job-of-scope-' + str(number), 'blob': {}}, pages=[{'page': 1, 'lang': 'eng', 'quality': 0.1, 'words': 2}])
                async with engine.connect() as connection:
                    count, size = (await connection.execute(select(func.count(), module.knowledge_bytes_expression())
                        .select_from(chunk_rows).where(chunk_rows.c.client_id == scope.client_id,
                            chunk_rows.c.tenant_id == scope.tenant_id))).one()
                refs.append({'index_name': 'manuals', 'source_id': 'doc',
                    'content_sha256': str(number + 1) * 64, 'chunk_count': count, 'byte_count': size})
                async with resources.locked(names[number]) as connection:
                    await resources.create(connection, names[number], validate_database(database(0)))
                    await module.copy_knowledge(connection, names[number], scope, [refs[number]], workspace_id=None)
            # Live refresh does not mutate either world's approved snapshot.
            await store.replace_source('manuals', 'doc', scope=scopes[0], kind='document', source='changed.pdf',
                content_sha256='3' * 64, chunks=[KnowledgeChunk('passage', 'live-mutated', vector)])
            for number, scope in enumerate(scopes):
                mapping = dict(engine.get_execution_options().get('schema_translate_map', {}))
                mapping['cap_knowledge'] = names[number]
                backend = PgvectorRetriever(KnowledgeStore(engine.execution_options(schema_translate_map=mapping)),
                    index='manuals', embedder=None)
                own = await backend.fetch('passage', scope=scope)
                assert own.text == 'frozen-world-' + str(number)
                assert await backend.fetch('passage', scope=scopes[1 - number]) is None
                async with engine.connect() as connection:
                    jobs = (await connection.execute(text(f'SELECT client_id, tenant_id, document->>\'name\' FROM "{names[number]}".ocr_jobs'))).all()
                assert jobs == [(scope.client_id, scope.tenant_id, 'job-of-scope-' + str(number))], 'a world holds its own scope\'s job only'
                async with engine.connect() as connection:
                    physical = (await connection.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname=:schema"),
                        {'schema': names[number]})).scalars().all()
                    assert not any('USING hnsw' in ddl or 'USING ivfflat' in ddl or 'USING gin' in ddl for ddl in physical)
            # Wrong/new source hash or foreign scope refuses before snapshot DDL.
            rejected = 'quality_' + uuid4().hex
            for scope, pin in [(scopes[0], refs[0]), (scopes[1], refs[0])]:
                async with engine.begin() as connection:
                    with pytest.raises(ValueError, match='world_knowledge_pin_unavailable'):
                        await module.copy_knowledge(connection, rejected, scope, [pin], workspace_id=None)
                    assert (await connection.execute(text('SELECT count(*) FROM pg_namespace WHERE nspname=:name'),
                        {'name': rejected})).scalar_one() == 0
        finally:
            for name in names:
                async with resources.locked(name) as connection:
                    await resources.drop(connection, name)
            await engine.dispose()
    run_async(scenario())


def test_world_knowledge_reference_caps_refuse_without_truncation():
    assert util.find_spec('agentogami.hosts.test_world_knowledge') is not None, '04.97 pinned knowledge snapshot is missing'
    module = import_module('agentogami.hosts.test_world_knowledge')
    from agentogami.adapters.sql.results import _NODES
    from agentogami.kernel.dispatch.attachment_conversion import MAX_INPUT_BYTES
    pin = {'index_name': 'manuals', 'source_id': 'doc', 'content_sha256': '1' * 64,
        'chunk_count': 1, 'byte_count': 100}
    for field, value in [('chunk_count', _NODES + 1), ('byte_count', MAX_INPUT_BYTES + 1)]:
        with pytest.raises(ValueError, match='world_knowledge_bounds_exceeded'):
            module.validate_refs([{**pin, field: value}])
    with pytest.raises(ValueError, match='invalid_world_knowledge'):
        module.validate_refs([pin, pin])


@pytest.mark.postgres
def test_world_knowledge_refuses_a_pin_of_another_workspaces_source(api_db):
    """review M1 (probe test_probe_pins.py): a source ingested in workspace w-other of the same tenant, pinned by a
    fixture of a world of workspace w-own, is refused before any DDL; the same pin is copied for its own workspace."""
    module = import_module('agentogami.hosts.test_world_knowledge')
    from agentogami.adapters.test_world.postgres import ScratchPostgres, validate_database
    from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    from world_support import database
    vector = EmbeddingVector('offline', 768, (1.,) + (0.,) * 767)

    async def scenario():
        engine, name = api_db.engine(), 'quality_' + uuid4().hex
        resources, store = ScratchPostgres(engine), KnowledgeStore(engine)
        scope = TenantScope(client_id='probe-' + uuid4().hex, tenant_id='t1')
        await store.create_index('faq', scope=scope, model_id='offline', dimensions=768)
        await store.replace_source('faq', 'other-doc', scope=scope, kind='document', source='bakery.pdf',
            content_sha256='a' * 64, chunks=[KnowledgeChunk('secret of the other workspace', 'x', vector)],
            workspace_id='w-other')
        async with engine.connect() as c:
            count, size = (await c.execute(select(func.count(), module.knowledge_bytes_expression())
                .select_from(chunk_rows).where(chunk_rows.c.client_id == scope.client_id,
                    chunk_rows.c.tenant_id == scope.tenant_id))).one()
        ref = {'index_name': 'faq', 'source_id': 'other-doc', 'content_sha256': 'a' * 64,
               'chunk_count': count, 'byte_count': size}
        try:
            async with engine.begin() as c:
                with pytest.raises(ValueError, match='world_knowledge_pin_unavailable'):
                    await module.copy_knowledge(c, name, scope, [ref], workspace_id='w-own')
                assert (await c.execute(text('SELECT count(*) FROM pg_namespace WHERE nspname=:name'),
                    {'name': name})).scalar_one() == 0
            async with resources.locked(name) as c:
                await resources.create(c, name, validate_database(database(0)))
                await module.copy_knowledge(c, name, scope, [ref], workspace_id='w-other')
            async with engine.connect() as c:
                assert (await c.execute(text(f'SELECT count(*) FROM "{name}".chunks'))).scalar_one() == 1
        finally:
            async with resources.locked(name) as c:
                await resources.drop(c, name)
            await engine.dispose()
    run_async(scenario())
