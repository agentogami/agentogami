"""P70: replace and remove a knowledge source, in the store (04.84), on a real pgvector schema, offline.

Evidence: ~/agentogami-temp/e2e-golden/08-synthetic/S6/run-1/README.md (finding 3): the brain had no tool to delete or replace
a file in the agent's knowledge, so a weekly catalog refresh could not be promised.

`replace_source` swaps a source's chunks in the caller's one transaction (no reader sees neither or both; a failure leaves the
old content); `remove_source` deletes an own source and every chunk of it, and only an own one: the same tenant, index and
workspace, otherwise it is unknown and nothing is touched.
"""
from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows, sources
from agentogami.contracts import TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import isolated_schema, run_async

OWN = TenantScope(client_id="c1", tenant_id="t1")
OTHER_TENANT = TenantScope(client_id="c1", tenant_id="t2")


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


def vector(*values):
    return EmbeddingVector("offline", 768, tuple(values) + (0.,) * (768 - len(values)))


def chunk(chunk_id, text, *values):
    return KnowledgeChunk(chunk_id, text, vector(*(values or (1., 0., 0.))))


async def seeded(schema):
    """Two workspaces of one tenant and one other tenant, each with a source named catalog.csv."""
    engine = schema.engine()
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    for scope in (OWN, OTHER_TENANT):
        await store.create_index("kb", scope=scope, model_id="offline", dimensions=768)
    await store.replace_source("kb", "mine", scope=OWN, kind="document", source="catalog.csv", content_sha256="1" * 64,
        chunks=[chunk("mine-1", "price list nine"), chunk("mine-2", "more rows nine")], workspace_id="ws-a")
    await store.replace_source("kb", "sibling", scope=OWN, kind="document", source="hours.md", content_sha256="2" * 64,
        chunks=[chunk("sibling-1", "opens at seven")], workspace_id="ws-a")
    await store.replace_source("kb", "theirs", scope=OWN, kind="document", source="catalog.csv", content_sha256="3" * 64,
        chunks=[chunk("theirs-1", "another agent's price list")], workspace_id="ws-b")
    await store.replace_source("kb", "mine", scope=OTHER_TENANT, kind="document", source="catalog.csv",
        content_sha256="4" * 64, chunks=[chunk("tenant-1", "another tenant's price list")], workspace_id="ws-a")
    await store.replace_source("kb", "only-t2", scope=OTHER_TENANT, kind="document", source="t2.csv",
        content_sha256="5" * 64, chunks=[chunk("tenant-2", "only the other tenant has this")], workspace_id="ws-a")
    return engine, store


async def chunk_ids(engine, scope=OWN):
    async with engine.connect() as conn:
        return sorted((await conn.execute(select(chunk_rows.c.chunk_id).where(
            chunk_rows.c.client_id == scope.client_id, chunk_rows.c.tenant_id == scope.tenant_id))).scalars().all())


async def source_ids(engine, scope=OWN):
    async with engine.connect() as conn:
        return sorted((await conn.execute(select(sources.c.source_id).where(
            sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id))).scalars().all())


@pytest.mark.postgres
def test_remove_source_deletes_the_own_source_and_all_its_chunks_and_nothing_else(knowledge_schema):
    async def scenario():
        engine, store = await seeded(knowledge_schema)
        try:
            assert await store.remove_source("kb", "mine", scope=OWN, workspace_id="ws-a") == 2
            assert await source_ids(engine) == ["sibling", "theirs"]
            assert await chunk_ids(engine) == ["sibling-1", "theirs-1"]
            assert await source_ids(engine, OTHER_TENANT) == ["mine", "only-t2"]
            assert await chunk_ids(engine, OTHER_TENANT) == ["tenant-1", "tenant-2"]
            assert await store.remove_source("kb", "mine", scope=OWN, workspace_id="ws-a") is None   # already gone: unknown
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("who", ["another-workspace", "no-workspace", "another-tenant", "another-index", "unknown-id"])
def test_remove_source_refuses_a_source_that_is_not_the_callers_own_as_unknown(knowledge_schema, who):
    async def scenario():
        engine, store = await seeded(knowledge_schema)
        try:
            before = (await source_ids(engine), await chunk_ids(engine), await source_ids(engine, OTHER_TENANT))
            call = {
                "another-workspace": dict(source_id="theirs", scope=OWN, workspace_id="ws-a"),   # ws-b's source, asked from ws-a
                "no-workspace": dict(source_id="mine", scope=OWN, workspace_id=None),            # a run outside any workspace
                "another-tenant": dict(source_id="only-t2", scope=OWN, workspace_id="ws-a"),   # exists only in tenant t2
                "another-index": dict(source_id="mine", scope=OWN, workspace_id="ws-a", index="other"),
                "unknown-id": dict(source_id="nope", scope=OWN, workspace_id="ws-a"),
            }[who]
            index = call.pop("index", "kb")
            if index != "kb":
                await store.create_index(index, scope=OWN, model_id="offline", dimensions=768)
            source_id = call.pop("source_id")
            assert await store.remove_source(index, source_id, **call) is None
            assert (await source_ids(engine), await chunk_ids(engine), await source_ids(engine, OTHER_TENANT)) == before
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
def test_own_sources_lists_exactly_the_callers_workspace(knowledge_schema):
    async def scenario():
        engine, store = await seeded(knowledge_schema)
        try:
            mine = await store.own_sources("kb", scope=OWN, workspace_id="ws-a")
            assert [(row["source_id"], row["source"], row["kind"]) for row in mine] == [
                ("mine", "catalog.csv", "document"), ("sibling", "hours.md", "document")]
            assert [row["source_id"] for row in await store.own_sources("kb", scope=OWN, workspace_id="ws-b")] == ["theirs"]
            assert await store.own_sources("kb", scope=OWN, workspace_id="ws-zzz") == []
            assert await store.own_sources("kb", scope=OWN, workspace_id=None) == []
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
def test_replace_source_swaps_the_chunks_in_one_transaction_so_a_reader_sees_the_old_or_the_new_never_neither_or_both(
        knowledge_schema):
    async def scenario():
        engine, store = await seeded(knowledge_schema)
        try:
            async with engine.connect() as reader:
                async def seen():
                    return sorted((await reader.execute(select(chunk_rows.c.chunk_id).where(
                        chunk_rows.c.client_id == "c1", chunk_rows.c.tenant_id == "t1", chunk_rows.c.source_id == "mine"))).scalars().all())
                async with engine.begin() as writer:
                    await store.replace_source("kb", "mine", scope=OWN, kind="document", source="catalog.csv",
                        content_sha256="9" * 64, chunks=[chunk("new-1", "price list ten")], connection=writer,
                        workspace_id="ws-a", must_exist=True)
                    inside = sorted((await writer.execute(select(chunk_rows.c.chunk_id).where(
                        chunk_rows.c.source_id == "mine", chunk_rows.c.tenant_id == "t1"))).scalars().all())
                    assert inside == ["new-1"]            # the writer's own view: only the new
                    await reader.rollback()
                    assert await seen() == ["mine-1", "mine-2"]   # every other reader, before the commit: only the old
                await reader.rollback()
                assert await seen() == ["new-1"]                  # after the commit: only the new
            assert await store.source_hash("kb", "mine", scope=OWN) == "9" * 64
            assert await chunk_ids(engine) == ["new-1", "sibling-1", "theirs-1"]
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
def test_replace_source_failing_midway_leaves_the_old_content_and_hash_intact(knowledge_schema):
    """Two new chunks with one id: the second insert fails after the old chunks were deleted in the same transaction."""
    async def scenario():
        engine, store = await seeded(knowledge_schema)
        try:
            with pytest.raises(IntegrityError):
                await store.replace_source("kb", "mine", scope=OWN, kind="document", source="catalog.csv",
                    content_sha256="9" * 64, chunks=[chunk("dup", "ten a"), chunk("dup", "ten b")], workspace_id="ws-a",
                    must_exist=True)
            assert await chunk_ids(engine) == ["mine-1", "mine-2", "sibling-1", "theirs-1"]
            assert await store.source_hash("kb", "mine", scope=OWN) == "1" * 64
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("target", ["unknown", "another-workspace", "no-workspace"])
def test_replace_source_that_must_exist_never_creates_or_takes_over_a_source(knowledge_schema, target):
    async def scenario():
        engine, store = await seeded(knowledge_schema)
        try:
            before = (await source_ids(engine), await chunk_ids(engine))
            source_id, workspace = {"unknown": ("nope", "ws-a"), "another-workspace": ("theirs", "ws-a"),
                                    "no-workspace": ("mine", None)}[target]
            with pytest.raises(ValueError):
                await store.replace_source("kb", source_id, scope=OWN, kind="document", source="catalog.csv",
                    content_sha256="9" * 64, chunks=[chunk("new-1", "ten")], workspace_id=workspace, must_exist=True)
            assert (await source_ids(engine), await chunk_ids(engine)) == before
            async with engine.connect() as conn:
                assert (await conn.execute(select(func.count()).select_from(chunk_rows).where(
                    chunk_rows.c.chunk_id == "new-1"))).scalar_one() == 0
        finally:
            await engine.dispose()
    run_async(scenario())
