"""Live round 2 (2026-11-18, uc06): the knowledge reading tools a built agent has (list_knowledge, get_outline, find_mentions,
read_section, read_pages, read_around, search_knowledge) must read the quality loop's test world exactly as they read production.

The defect: `copy_knowledge` (04.97) made only `indexes`, `sources` and `chunks` in the world's `quality_<id>` schema, but
`list_knowledge`'s card reads the OCR state of each source from `ocr_jobs` (migration 0052), and the world's retriever maps
the whole `cap_knowledge` namespace to the world schema. Every `list_knowledge` call in a self-test case therefore failed with
`UndefinedTable: relation "quality_<id>.ocr_jobs" does not exist` (29 times in the live run), and the model got the SQL error as
the tool's result. A card of a pinned source must also say what production says (its OCR job's state).

Real Postgres, synthetic offline embeddings. The tests come from the contract: the world is a read-only snapshot of exactly the
pinned sources; everything a read tool reads of them is there, and nothing else is.
"""
from __future__ import annotations

import pytest
from sqlalchemy import func, select, text

from types import SimpleNamespace

from agentogami.capabilities.knowledge.store import (KEYWORD_BM25, KnowledgeChunk, KnowledgeStore, PgvectorRetriever, chunk_rows,
                                                   metadata as knowledge_metadata)
from agentogami.contracts import TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import isolated_schema, run_async

pytestmark = pytest.mark.postgres

OWN = TenantScope(client_id="client", tenant_id="tenant")
WORKSPACE = "w1"
ANATOMY = {"version": 1, "method": "toc", "pages": 2, "chars": 40, "languages": {"en": 1.0},
           "sections": [{"id": "s1", "title": "Alpha", "level": 1, "start": 0, "end": 40, "page_from": 1, "page_to": 2}]}
# The knowledge tables a read tool never reads, with the reason the test world does not copy them. A new table of the knowledge
# capability is NOT silently missing from the world: `test_every_knowledge_table_is_copied_or_declared_unread` fails until it is
# either copied by `hosts/test_world_knowledge.copy_knowledge` or named here with the reason it is not read.
NOT_READ_BY_A_WORLD = {
    "ingest_results": "the ingest's own idempotency record (a write path); a world is read-only and never ingests",
}


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


class Embedder:
    async def embed(self, texts):
        return (EmbeddingVector("offline", 768, (1.0,) + (0.0,) * 767),)


def physical(engine):
    return engine.get_execution_options().get("schema_translate_map", {}).get("cap_knowledge", "cap_knowledge")


async def production(engine):
    """A knowledge store with two sources of the workspace: `plain` (no OCR job) and `scanned` (an OCR job that is pending)."""
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    await store.create_index("manuals", scope=OWN, model_id="offline", dimensions=768)
    for source_id in ("plain", "scanned"):
        await store.replace_source("manuals", source_id, scope=OWN, kind="document", source=source_id + ".pdf",
            content_sha256="a" * 64, workspace_id=WORKSPACE, anatomy=ANATOMY,
            chunks=[KnowledgeChunk(source_id + "-1", "Alpha\n\nthe hotel limit is 140 pounds", EmbeddingVector(
                "offline", 768, (1.0,) + (0.0,) * 767), None, "s1", 0, 38, 1, 2)])
    await store.set_ocr_job("manuals", "scanned", scope=OWN, workspace_id=WORKSPACE, content_sha256="a" * 64,
        document={"name": "scanned.pdf", "blob": {}}, pages=[{"page": 2, "lang": "eng", "quality": 0.1, "words": 3}])
    return store


async def pins(engine):
    async with engine.connect() as conn:
        out = []
        for source_id in ("plain", "scanned"):
            count, size = (await conn.execute(select(func.count(), _bytes()).select_from(chunk_rows)
                .where(chunk_rows.c.source_id == source_id))).one()
            out.append({"index_name": "manuals", "source_id": source_id, "content_sha256": "a" * 64,
                        "chunk_count": int(count), "byte_count": int(size)})
        return out


def _bytes():
    from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression
    return knowledge_bytes_expression()


def world_retriever(store, target, monkeypatch):
    """The world's retriever as the built agent gets it: `TestWorldHost.knowledge_access` (the real method: its tool-name, scope and
    pinned-index checks and its `cap_knowledge` -> world schema map) behind `WorldRetriever`, the class `_WorldRetrieval.for_index`
    returns. Only the run-lease lifecycle (`access`: the world record, the lease and the guards) is replaced by the world's record,
    because this test has no run; that guard does not build the retriever or touch a table."""
    import contextlib
    from agentogami.adapters.test_world.knowledge import WorldRetriever
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.contracts import SpecRef
    from agentogami.hosts import test_world

    async def authorize(connection, selected):
        raise AssertionError("a read of the pinned copy needs no authorisation of its own")

    scope = QualityScope(client_id=OWN.client_id, tenant_id=OWN.tenant_id, workspace_id=WORKSPACE, subject_id="u1")
    world = test_world.TestWorldHost(QualityHostStore(None, authorize=authorize), scope=scope,
                                     target_ref=SpecRef(client_id=scope.client_id, name="agent", version="1", spec_hash="0" * 64))
    world.host = SimpleNamespace(engine=store.engine)
    action = SimpleNamespace(prepared=SimpleNamespace(tool="list_knowledge"))
    monkeypatch.setattr(test_world, "authorized_action", lambda: action)

    @contextlib.asynccontextmanager
    async def access(given, *, reading=False):
        assert given is action
        assert reading, "a search embeds its question over the network: it must hold none of the client's locks meanwhile"
        yield (SimpleNamespace(resource_name=target), SimpleNamespace(knowledge_refs=[{"index_name": "manuals"}]), None)
    world.access = access
    return WorldRetriever(world.knowledge_access, index="manuals", embedder=Embedder(), keyword=KEYWORD_BM25)


def test_a_world_with_knowledge_answers_every_knowledge_read_tool_as_production_does(knowledge_schema, monkeypatch):
    from agentogami.hosts.test_world_knowledge import copy_knowledge

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            store = await production(engine)
            target = "quality_" + "ab" * 16
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{target}"'))
                await copy_knowledge(conn, target, OWN, await pins(engine), workspace_id=WORKSPACE)
            try:
                live = PgvectorRetriever(store, index="manuals", embedder=Embedder(), keyword=KEYWORD_BM25)
                world = world_retriever(store, target, monkeypatch)
                # list_knowledge: this is the call that failed with `relation "quality_<id>.ocr_jobs" does not exist`
                catalog = await world.catalog(scope=OWN, offset=0)
                assert catalog == await live.catalog(scope=OWN, offset=0), "the world's cards are production's cards"
                states = {card.name: card.anatomy["ocr"]["state"] for card in catalog.cards}
                assert states == {"plain.pdf": None, "scanned.pdf": "pending"}, "a card says what the source's OCR job says"
                ref = catalog.cards[0].ref
                for call in (
                    lambda r: r.outline(ref, scope=OWN, kind="sections", depth=2, offset=0),
                    lambda r: r.mentions("hotel", scope=OWN, sources=None, offset=0, limit=5),
                    lambda r: r.read_section(ref, "Alpha", scope=OWN),
                    lambda r: r.read_pages(ref, 1, 2, scope=OWN),
                    lambda r: r.read_around("plain-1", scope=OWN, before=100, after=100),
                    lambda r: r.search_in("hotel limit", scope=OWN, top_k=3, sources=None),
                    lambda r: r.fetch("plain-1", scope=OWN),
                ):
                    assert await call(world) == await call(live)
            finally:
                async with engine.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA "{target}" CASCADE'))
        finally:
            await engine.dispose()
    run_async(scenario())


def test_the_world_copies_only_the_pinned_sources_ocr_job(knowledge_schema):
    """A world is a snapshot of the pins: an OCR job of a source that is not pinned is not copied (nothing of it leaks). The copy of a
    pinned source's job takes every non-computed column, like `sources` and `chunks` (the original file's reference, the pages, the
    lease and the attempts included); the card reads only `state` and `reason`, and the world's role has no grant on a clone table."""
    from agentogami.hosts.test_world_knowledge import copy_knowledge

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            await production(engine)
            target = "quality_" + "cd" * 16
            only_plain = [pin for pin in await pins(engine) if pin["source_id"] == "plain"]
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{target}"'))
                await copy_knowledge(conn, target, OWN, only_plain, workspace_id=WORKSPACE)
                jobs = (await conn.execute(text(f'SELECT source_id FROM "{target}".ocr_jobs'))).all()
                sources = (await conn.execute(text(f'SELECT source_id FROM "{target}".sources'))).all()
                await conn.execute(text(f'DROP SCHEMA "{target}" CASCADE'))
            assert jobs == [] and [row[0] for row in sources] == ["plain"]
        finally:
            await engine.dispose()
    run_async(scenario())


def test_every_knowledge_table_is_copied_or_declared_unread(knowledge_schema):
    """The ratchet: a later migration that adds a table to the knowledge capability fails here until the test world copies it (or
    this file says why a world never reads it). This is how `ocr_jobs` (0052) was missed: nothing tied the copy to the schema."""
    from agentogami.hosts.test_world_knowledge import copy_knowledge

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            await production(engine)
            target = "quality_" + "ef" * 16
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{target}"'))
                await copy_knowledge(conn, target, OWN, await pins(engine), workspace_id=WORKSPACE)
                world = {row[0] for row in (await conn.execute(text(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = :s"), {"s": target}))}
                live = {row[0] for row in (await conn.execute(text(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = :s"), {"s": physical(engine)}))}
                await conn.execute(text(f'DROP SCHEMA "{target}" CASCADE'))
            from agentogami.hosts.test_world_knowledge import WORLD_KNOWLEDGE_TABLES
            assert set(WORLD_KNOWLEDGE_TABLES) == world, ("the fixture-table collision guard (hosts/test_world._prepare_serial) must "
                "name exactly the knowledge tables the world copies, or a client's table of that name collides with a clone")
            declared = {table.name for table in knowledge_metadata.tables.values()}
            assert declared <= live, "the model names a table the migrations did not make"
            missing = live - world - set(NOT_READ_BY_A_WORLD)
            assert not missing, (f"the test world does not copy {sorted(missing)} of the knowledge capability: copy it in "
                                 "hosts/test_world_knowledge.copy_knowledge (and re-audit the single-writer scan) or declare it "
                                 "in NOT_READ_BY_A_WORLD here with the reason a read tool never reads it")
            assert not set(NOT_READ_BY_A_WORLD) - live, "NOT_READ_BY_A_WORLD names a table that no longer exists"
        finally:
            await engine.dispose()
    run_async(scenario())
