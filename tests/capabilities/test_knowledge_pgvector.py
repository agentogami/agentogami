"""04.84: native scoped hybrid retrieval; synthetic, offline embeddings only."""
from __future__ import annotations

from importlib.util import find_spec
from dataclasses import replace

import pytest

from agentogami.contracts import TenantScope
from agentogami.testing.db import isolated_schema, run_async
from agentogami.kernel.state.migrate import upgrade


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


def native():
    assert find_spec("agentogami.capabilities.retrieval.pgvector") is not None, (
        "04.84 native pgvector knowledge retrieval is not implemented"
    )
    from agentogami.capabilities.retrieval.pgvector import PgvectorRetriever, KnowledgeStore, KnowledgeChunk
    return PgvectorRetriever, KnowledgeStore, KnowledgeChunk


def offline_vector(model, values):
    """Synthetic coordinates on three axes of a supported 768-dimensional space."""
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    return EmbeddingVector(model, 768, tuple(values) + (0.,) * (768 - len(values)))


@pytest.mark.postgres
@pytest.mark.parametrize("foreign_count", [120, 800])
def test_knowledge_saturated_hnsw_keeps_scoped_candidates_and_bounds_fallback(knowledge_schema, foreign_count):
    from sqlalchemy import event
    retriever_type, store_type, chunk_type = native()

    class OfflineEmbedding:
        async def embed(self, texts):
            return (offline_vector("offline", (1., 0., 0.)),)

    async def scenario():
        engine = knowledge_schema.engine()
        captured, expansions = [], []
        def force_hnsw(conn):
            for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort", "jit"):
                conn.exec_driver_sql(f"SET LOCAL {setting} = off")
        def observe(conn, cursor, statement, parameters, context, executemany):
            if "<=>" in statement:
                captured.append((statement, parameters))
            if "set_config" in statement and "hnsw" in str(parameters):
                expansions.append(parameters)
        try:
            await upgrade(engine, contract=True)
            store = store_type(engine)
            own = TenantScope(client_id="client", tenant_id="tenant")
            foreign = TenantScope(client_id="client", tenant_id="foreign")
            for scope in (own, foreign):
                await store.create_index("manuals", scope=scope, model_id="offline", dimensions=768)
            await store.replace_source("manuals", "doc", scope=own, kind="document", source="owned.pdf",
                content_sha256="1" * 64, chunks=[
                    chunk_type("owned", "semantic only", offline_vector("offline", (.8, .6, 0.))),
                    chunk_type("below-floor", "semantic only", offline_vector("offline", (-1., 0., 0.)))])
            await store.replace_source("manuals", "doc", scope=foreign, kind="document", source="secret.pdf",
                content_sha256="2" * 64, chunks=[chunk_type(f"foreign-{n}", "secret",
                    offline_vector("offline", (1., 0., 0.))) for n in range(foreign_count)])
            # Same owner, different index/model also compete in the physical index.
            await store.create_index("other", scope=own, model_id="other-model", dimensions=768)
            await store.replace_source("other", "doc", scope=own, kind="document", source="other.pdf",
                content_sha256="3" * 64, chunks=[chunk_type("wrong-index", "secret",
                    offline_vector("other-model", (1., 0., 0.)))])
            event.listen(engine.sync_engine, "begin", force_hnsw)
            event.listen(engine.sync_engine, "before_cursor_execute", observe)
            hits = await retriever_type(store, index="manuals", embedder=OfflineEmbedding(), floor=.1).search(
                "no lexical match", scope=own, top_k=1)
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
            async with engine.begin() as conn:
                statement, parameters = captured[0]
                plan = "\n".join((await conn.exec_driver_sql("EXPLAIN " + statement, parameters)).scalars())
            assert "ix_knowledge_cosine_768" in plan, plan
            assert [hit.id for hit in hits] == ["owned"], "HNSW candidate budget must not starve the tenant"
            assert hits[0].source == "owned.pdf (chunk 1 of 2)"
            # A bounded ANN attempt sequence ends in a scoped exact scan when
            # fewer than the x4 candidates survive; foreign content is never read.
            assert len(expansions) == 3 and len(captured) == 4
            assert [set(params.values()) for params in expansions] == [
                {'hnsw.ef_search', '40', True}, {'hnsw.ef_search', '160', True}, {'hnsw.ef_search', '640', True}]
            assert "MATERIALIZED" in captured[-1][0]
        finally:
            for name, listener in (("begin", force_hnsw), ("before_cursor_execute", observe)):
                if event.contains(engine.sync_engine, name, listener):
                    event.remove(engine.sync_engine, name, listener)
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("via", ["store", "sql"])
def test_knowledge_dimension_requires_a_forward_migration(knowledge_schema, via):
    from sqlalchemy import insert, select
    from sqlalchemy.exc import IntegrityError
    from agentogami.capabilities.knowledge.store import indexes
    _, store_type, _ = native()

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            await upgrade(engine, contract=True)
            store = store_type(engine)
            scope = TenantScope(client_id="client", tenant_id="tenant")
            for dimensions in (3, 512, 2048):
                if via == "store":
                    with pytest.raises(ValueError, match="forward migration"):
                        await store.create_index("unsupported", scope=scope, model_id="offline", dimensions=dimensions)
                else:
                    # Bypassing the adapter cannot introduce an unindexed size.
                    with pytest.raises(IntegrityError):
                        async with engine.begin() as conn:
                            await conn.execute(insert(indexes).values(client_id=scope.client_id,
                                tenant_id=scope.tenant_id, name="direct", model_id="offline", dimensions=dimensions))
            async with engine.connect() as conn:
                assert not (await conn.execute(select(indexes))).all()
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("dimensions", [768, 1024, 1536])
def test_knowledge_search_uses_its_migrated_hnsw_dimension(knowledge_schema, dimensions):
    from sqlalchemy import event
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    retriever_type, store_type, chunk_type = native()
    vector = (1.,) + (0.,) * (dimensions - 1)

    class OfflineEmbedding:
        async def embed(self, texts):
            return (EmbeddingVector("offline", dimensions, vector),)

    async def scenario():
        engine = knowledge_schema.engine()
        captured = []
        def observe(conn, cursor, statement, parameters, context, executemany):
            if "<=>" in statement and statement.lstrip().startswith("SELECT"):
                captured.append((statement, parameters))
        try:
            await upgrade(engine, contract=True)
            store = store_type(engine)
            scope = TenantScope(client_id="client", tenant_id="tenant")
            # Different dimensions coexist: a cast must never touch the other size.
            for size in (768, 1024, 1536):
                await store.create_index(str(size), scope=scope, model_id="offline", dimensions=size)
                await store.replace_source(str(size), "document", scope=scope, kind="document",
                    source="manual.pdf", content_sha256="1" * 64, chunks=[chunk_type("owned", "semantic",
                        EmbeddingVector("offline", size, (1.,) + (0.,) * (size - 1)))])
            event.listen(engine.sync_engine, "before_cursor_execute", observe)
            hits = await retriever_type(store, index=str(dimensions), embedder=OfflineEmbedding()).search(
                "no lexical match", scope=scope, top_k=1)
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
            assert [hit.id for hit in hits] == ["owned"]
            statement, parameters = captured[0]
            async with engine.begin() as conn:
                # Tiny fixtures favor a seq scan. Ask if the actual public search
                # query can use the index, without asserting production costs.
                await conn.exec_driver_sql("SET LOCAL enable_seqscan = off")
                await conn.exec_driver_sql("SET LOCAL enable_bitmapscan = off")
                await conn.exec_driver_sql("SET LOCAL enable_sort = off")
                plan = "\n".join((await conn.exec_driver_sql("EXPLAIN " + statement, parameters)).scalars())
            assert f"ix_knowledge_cosine_{dimensions}" in plan, plan
        finally:
            if event.contains(engine.sync_engine, "before_cursor_execute", observe):
                event.remove(engine.sync_engine, "before_cursor_execute", observe)
            await engine.dispose()

    run_async(scenario())


def run_pgvector_isolation(pg_schema):
    from agentogami.kernel.state.namespaces import CAPABILITY_SCHEMAS
    assert CAPABILITY_SCHEMAS.get("knowledge") == "cap_knowledge", "native knowledge must use its registered capability namespace"
    from agentogami.testing.conformance.retrieval import check_retriever_tenant_isolation, isolation_cases
    retriever_type, store_type, chunk_type = native()

    class OfflineEmbedding:
        async def embed(self, texts):
            value = (1., 0., 0.) if texts == ["sharedneedle"] else (-1., 0., 0.)
            return (offline_vector("offline", value),)

    async def scenario():
        engine = schema.engine()
        try:
            store = store_type(engine)
            await upgrade(engine, contract=True)
            cases = isolation_cases(TenantScope(client_id="client", tenant_id="tenant"))
            expected = []
            for number, case in enumerate(cases):
                await store.create_index("manuals", scope=case.scope, model_id="offline", dimensions=768)
                # A foreign tenant has a strictly closer vector than the own rows.
                vector = (.8, .6, 0.) if number == 0 else (1., 0., 0.)
                for passage in case.expected:
                    await store.replace_source("manuals", passage.id, scope=case.scope, kind="document",
                        source=passage.source, content_sha256="1" * 64,
                        chunks=[chunk_type(passage.id, passage.text, offline_vector("offline", vector))])
                expected.append(replace(case, expected=tuple(p.model_copy(update={"source": p.source + " (chunk 1 of 1)"})
                                                            for p in case.expected)))
            retriever = retriever_type(store, index="manuals", embedder=OfflineEmbedding(), floor=.1)
            await check_retriever_tenant_isolation(retriever, expected)
        finally:
            await engine.dispose()
    with isolated_schema(pg_schema.url) as schema:
        run_async(scenario())


@pytest.mark.postgres
def test_hybrid_search_fuses_vector_and_text_with_no_fused_floor(knowledge_schema):
    retriever_type, store_type, chunk_type = native()

    class OfflineEmbedding:
        async def embed(self, texts):
            assert texts == ["needle"]
            return (offline_vector("offline-embedding", (1., 0., 0.)),)

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            store = store_type(engine)
            await upgrade(engine, contract=True)
            scope = TenantScope(client_id="client", tenant_id="tenant")
            await store.create_index("manuals", scope=scope, model_id="offline-embedding", dimensions=768)
            await store.replace_source("manuals", "page", scope=scope, kind="page",
                source="https://client.test/manual", content_sha256="1" * 64,
                chunks=[chunk_type("semantic", "meaning only", offline_vector("offline-embedding", (1., 0., 0.))),
                        chunk_type("lexical", "needle", offline_vector("offline-embedding", (0., 1., 0.)))])
            retriever = retriever_type(store, index="manuals", embedder=OfflineEmbedding(), floor=.9)
            hits = await retriever.search("needle", scope=scope, top_k=2)
            assert [hit.id for hit in hits] == ["semantic", "lexical"]
            assert [hit.score for hit in hits] == pytest.approx([.7 / 61, .3 / 61])
            assert all(hit.score < .1 for hit in hits)
            assert [hit.source for hit in hits] == ["https://client.test/manual (chunk 1 of 2)",
                                                   "https://client.test/manual (chunk 2 of 2)"]
            assert (await retriever.fetch("lexical", scope=scope)).source == hits[1].source
            # The fourth vector candidate wins after its text rank is added.
            # A x1/x2 candidate window loses it; raw-score blending differs too.
            await store.create_index("window", scope=scope, model_id="offline-embedding", dimensions=768)
            await store.replace_source("window", "document", scope=scope, kind="document", source="window.pdf",
                content_sha256="2" * 64, chunks=[
                    chunk_type("a", "alpha", offline_vector("offline-embedding", (1., 0., 0.))),
                    chunk_type("b", "beta", offline_vector("offline-embedding", (.99, .1, 0.))),
                    chunk_type("c", "gamma", offline_vector("offline-embedding", (.98, .2, 0.))),
                    chunk_type("d", "needle", offline_vector("offline-embedding", (.97, .3, 0.)))])
            window = retriever_type(store, index="window", embedder=OfflineEmbedding(), floor=.1)
            winner, = await window.search("needle", scope=scope, top_k=1)
            assert winner.id == "d" and winner.source == "window.pdf (chunk 4 of 4)"
            assert winner.score == pytest.approx(.7 / 64 + .3 / 61)
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_index_refuses_mixed_embedding_models(knowledge_schema):
    retriever_type, store_type, chunk_type = native()
    from agentogami.kernel.gateway.embeddings import EmbeddingVector

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            store = store_type(engine)
            await upgrade(engine, contract=True)
            scope = TenantScope(client_id="client", tenant_id="tenant")
            await store.create_index("manuals", scope=scope, model_id="model-one", dimensions=768)
            for model, dimension in (("model-two", 768), ("model-one", 1024)):
                with pytest.raises(ValueError, match="re-embed"):
                    await store.create_index("manuals", scope=scope, model_id=model, dimensions=dimension)
            await store.replace_source("manuals", "doc", scope=scope, kind="document", source="manual.pdf",
                content_sha256="1" * 64, chunks=[chunk_type("kept", "original", offline_vector("model-one", (1., 0., 0.)))])
            for wrong in (offline_vector("model-two", (1., 0., 0.)),
                          EmbeddingVector("model-one", 2, (1., 0.))):
                with pytest.raises(ValueError, match="re-embed"):
                    await store.replace_source("manuals", "doc", scope=scope, kind="document", source="manual.pdf",
                        content_sha256="2" * 64, chunks=[chunk_type("wrong", "replacement", wrong)])
            retriever = retriever_type(store, index="manuals", embedder=None)
            assert (await retriever.fetch("kept", scope=scope)).text == "original"
            assert await retriever.fetch("wrong", scope=scope) is None
            from sqlalchemy import update
            from sqlalchemy.exc import IntegrityError
            from agentogami.capabilities.knowledge.store import indexes, chunk_rows
            # Direct corrupt rows cannot bypass the adapter's Python guards.
            for statement in (
                update(indexes).values(model_id="model-two"),
                update(indexes).values(dimensions=2),
                update(chunk_rows).values(model_id="model-two"),
            ):
                with pytest.raises(IntegrityError):
                    async with engine.begin() as conn:
                        await conn.execute(statement)

            class WrongQueryModel:
                async def embed(self, texts):
                    return (offline_vector("model-two", (1., 0., 0.)),)

            class FailedProvider:
                async def embed(self, texts):
                    raise RuntimeError("offline provider failure")

            with pytest.raises(ValueError, match="re-embed"):
                await retriever_type(store, index="manuals", embedder=WrongQueryModel()).search("original", scope=scope, top_k=1)
            with pytest.raises(RuntimeError, match="offline provider failure"):
                await retriever_type(store, index="manuals", embedder=FailedProvider()).search("original", scope=scope, top_k=1)
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_knowledge_head_keeps_native_indexes_and_public_extension_after_cleanup(pg_schema):
    from sqlalchemy import create_engine, text
    _, store_type, _ = native()
    admin = create_engine(pg_schema.url)
    try:
        with isolated_schema(pg_schema.url) as schema:
            async def scenario():
                engine = schema.engine()
                try:
                    await upgrade(engine, contract=True)
                    await upgrade(engine, contract=True)
                    scope = TenantScope(client_id="client", tenant_id="tenant")
                    await store_type(engine).create_index("native", scope=scope, model_id="offline", dimensions=768)
                    async with engine.connect() as conn:
                        extension = (await conn.execute(text(
                            "SELECT e.oid,n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace WHERE e.extname='vector'"
                        ))).one()
                        assert extension[1] == "public"
                        native_indexes = (await conn.execute(text(
                            "SELECT indexdef FROM pg_indexes WHERE schemaname=:s AND tablename='chunks'"
                        ), {"s": schema.name + "_cap_knowledge"})).scalars().all()
                        assert any("USING gin" in definition for definition in native_indexes)
                        assert any("USING hnsw" in definition and "vector_cosine_ops" in definition
                                   for definition in native_indexes), "native cosine HNSW index is required"
                        hnsw = [definition for definition in native_indexes if "USING hnsw" in definition]
                        assert len(hnsw) == 3
                        for size in (768, 1024, 1536):
                            assert any(f"vector({size})" in definition and f"dimensions = {size}" in definition
                                       for definition in hnsw)
                        tables = (await conn.execute(text(
                            "SELECT tablename FROM pg_tables WHERE schemaname=:s"
                        ), {"s": schema.name + "_cap_knowledge"})).scalars().all()
                        assert set(tables) == {"indexes", "sources", "chunks", "ingest_results", "ocr_jobs"}   # Ocr_jobs
                        return extension[0]
                finally:
                    await engine.dispose()
            oid = run_async(scenario())
        with admin.connect() as conn:
            assert conn.execute(text("SELECT oid FROM pg_extension WHERE extname='vector'")).scalar_one() == oid
            assert not conn.execute(text("SELECT nspname FROM pg_namespace WHERE nspname=:s"),
                {"s": schema.name + "_cap_knowledge"}).all()
    finally:
        admin.dispose()
