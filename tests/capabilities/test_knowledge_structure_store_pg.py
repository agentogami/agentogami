"""R4 (STUDY-2026-11 4.4-4.5, 9): the store writes where a chunk sits and the document's anatomy, in `replace_source`'s one
transaction, and clears the anatomy when a source is written again without one. Real Postgres, synthetic embeddings."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows, sources
from agentogami.contracts import TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import isolated_schema, run_async

pytestmark = pytest.mark.postgres

OWN = TenantScope(client_id="client", tenant_id="tenant")
ANATOMY = {"version": 1, "method": "toc", "pages": 3, "sections": [{"id": "s1", "title": "Alpha", "start": 0, "end": 40}]}


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


def vector():
    return EmbeddingVector("offline", 768, (1.0,) + (0.0,) * 767)


async def fresh(engine):
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    await store.create_index("manuals", scope=OWN, model_id="offline", dimensions=768)
    return store


async def rows(engine):
    async with engine.connect() as conn:
        chunks = [dict(r) for r in (await conn.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.section_id, chunk_rows.c.start_char,
            chunk_rows.c.end_char, chunk_rows.c.page_from, chunk_rows.c.page_to).order_by(chunk_rows.c.position))).mappings()]
        anatomy = (await conn.execute(select(sources.c.anatomy))).scalars().all()
    return chunks, anatomy


def test_replace_source_round_trips_the_spans_pages_and_anatomy_and_clears_the_anatomy_of_a_plain_replace(knowledge_schema):
    async def scenario():
        engine = knowledge_schema.engine()
        try:
            store = await fresh(engine)
            structured = [KnowledgeChunk("a", "H\n\nbody one", vector(), None, "s1", 0, 8, 1, 2),
                          KnowledgeChunk("b", "H\n\nbody two", vector(), None, "s1", 7, 15, 2, 2)]
            await store.replace_source("manuals", "src", scope=OWN, kind="document", source="a.pdf", content_sha256="a" * 64,
                                       chunks=structured, anatomy=ANATOMY)
            chunks, anatomy = await rows(engine)
            assert chunks == [dict(chunk_id="a", section_id="s1", start_char=0, end_char=8, page_from=1, page_to=2),
                              dict(chunk_id="b", section_id="s1", start_char=7, end_char=15, page_from=2, page_to=2)]
            assert anatomy == [ANATOMY]
            # a replace with a new anatomy swaps it
            await store.replace_source("manuals", "src", scope=OWN, kind="document", source="a.pdf", content_sha256="b" * 64,
                                       chunks=structured[:1], anatomy={**ANATOMY, "method": "none"})
            assert (await rows(engine))[1] == [{**ANATOMY, "method": "none"}]
            # a source written again by the old chunker (no structure): its chunks have NULL spans and the old anatomy is gone
            await store.replace_source("manuals", "src", scope=OWN, kind="document", source="a.pdf", content_sha256="c" * 64,
                                       chunks=[KnowledgeChunk("c", "plain", vector())])
            chunks, anatomy = await rows(engine)
            assert chunks == [dict(chunk_id="c", section_id=None, start_char=None, end_char=None, page_from=None, page_to=None)]
            assert anatomy == [None], "an anatomy of the replaced content is never left behind"
        finally:
            await engine.dispose()
    run_async(scenario())


def test_a_span_that_cannot_be_one_is_refused_and_the_old_source_stays(knowledge_schema):
    from sqlalchemy.exc import IntegrityError

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            store = await fresh(engine)
            await store.replace_source("manuals", "src", scope=OWN, kind="document", source="a.pdf", content_sha256="a" * 64,
                                       chunks=[KnowledgeChunk("a", "old", vector(), None, "s1", 0, 3, 1, 1)], anatomy=ANATOMY)
            for bad in (KnowledgeChunk("x", "t", vector(), None, "s1", 5, 5, 1, 1), KnowledgeChunk("x", "t", vector(), None, "s1", 0, 4, 2, 1),
                        KnowledgeChunk("x", "t", vector(), None, "s1", 3, None, 1, 1)):
                with pytest.raises(IntegrityError):
                    await store.replace_source("manuals", "src", scope=OWN, kind="document", source="a.pdf",
                                               content_sha256="b" * 64, chunks=[bad], anatomy=None)
            chunks, anatomy = await rows(engine)
            assert [c["chunk_id"] for c in chunks] == ["a"] and anatomy == [ANATOMY]
        finally:
            await engine.dispose()
    run_async(scenario())


def test_the_test_world_copy_carries_spans_and_anatomy_and_the_pin_bytes_do_not_move(knowledge_schema):
    """R4: the world copies every column that is not computed, so its search and reads see what production does, while the approved
    pin measure (text and embedding bytes) ignores the new columns: a pin recorded before R4 still matches its copy."""
    from sqlalchemy import func, text
    from agentogami.hosts.test_world_knowledge import copy_knowledge, knowledge_bytes_expression

    async def scenario():
        engine = knowledge_schema.engine()
        physical = engine.get_execution_options().get("schema_translate_map", {}).get("cap_knowledge", "cap_knowledge")
        try:
            store = await fresh(engine)
            chunks = [KnowledgeChunk("a", "H\n\nbody one", vector(), None, "s1", 0, 8, 1, 2)]
            await store.replace_source("manuals", "src", scope=OWN, kind="document", source="a.pdf", content_sha256="a" * 64,
                                       chunks=chunks, anatomy=ANATOMY, workspace_id="w1")
            async def pin():
                async with engine.connect() as conn:
                    return (await conn.execute(select(func.count(), knowledge_bytes_expression()).select_from(chunk_rows))).one()
            count, size = await pin()
            await store.replace_source("manuals", "src", scope=OWN, kind="document", source="a.pdf", content_sha256="a" * 64,
                                       chunks=chunks, anatomy={**ANATOMY, "opening": "x" * 50_000}, workspace_id="w1")
            assert await pin() == (count, size), "the pin measure ignores the anatomy and the spans"
            target = "quality_" + "cd" * 16
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{target}"'))
                await copy_knowledge(conn, target, OWN, [{"index_name": "manuals", "source_id": "src", "content_sha256": "a" * 64,
                                                          "chunk_count": int(count), "byte_count": int(size)}], workspace_id="w1")
                row = (await conn.execute(text(f'SELECT section_id, start_char, end_char, page_from, page_to FROM "{target}".chunks'))).one()
                anatomy = (await conn.execute(text(f'SELECT anatomy FROM "{target}".sources'))).scalar_one()
                await conn.execute(text(f'DROP SCHEMA "{target}" CASCADE'))
            assert tuple(row) == ("s1", 0, 8, 1, 2) and anatomy["opening"] == "x" * 50_000
        finally:
            await engine.dispose()
    run_async(scenario())
