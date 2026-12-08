"""P69: a column the client marked internal never reaches knowledge, through the real ingest service and store.

Evidence: ~/agentogami-temp/e2e-golden/08-synthetic/S6/run-1/README.md (GAP 1): `cost_price` and `Supplier` of an uploaded
catalog CSV sat in the served agent's chunks and embeddings, kept from customers by instructions alone.

The client marks the columns in its document selection (`select_document(..., internal_columns=[...])`, persisted in the
authenticated selection); the ingest cuts them out of the CSV text before chunking and before the content hash. Names only
are recorded; a column the header lacks, or a file that is not a CSV, skips the source by name and embeds nothing.
Offline: one mocked embedding wire records every request body.
"""
from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from gateway_harness import FAKE_KEY, gateway, run_deps
from budget_harness import BudgetDb, RecordingEmit, make_budget, fence_check
from test_embeddings import guarded_embedding
from test_knowledge_ingest_budget import ClientAuthority, Pages, host_api

from agentogami.capabilities.knowledge.store import KnowledgeStore, PgvectorRetriever, chunk_rows, ingest_results, sources
from agentogami.contracts import Secret, TenantScope
from agentogami.kernel.gateway import ProviderModel, build_embedder
from agentogami.kernel.gateway.pricing import Prices
from agentogami.kernel.state import SqlUnitOfWorkFactory

CATALOG = (
    "SKU,نام کالا / Name,Price (toman),cost_price,Supplier,Notes\n"
    "PE-1001,کلید تک پل / Single-pole switch,185000,121000,Tehran Supply Co,\n"
    'PE-1002,"Socket, earthed",212000,140000,"Tehran Supply, Co",ok\n'
    'PE-1003,"Cable\n2.5 mm",950000,"1,230,000","Delta\nCable Works",new\n'
    "PE-1004,کابل افشان,۱۲۰۰۰۰۰,۸۳۰۰۰۰,تامین‌کننده شمال,\n"
).encode("utf-8-sig")   # a spreadsheet's export: UTF-8 with a byte order mark
PRIVATE_VALUES = ("121000", "140000", "1,230,000", "Tehran Supply", "Delta", "۸۳۰۰۰۰", "تامین‌کننده شمال")
PRIVATE_HEADERS = ("cost_price", "Supplier")
KEPT = ("Single-pole switch", "کلید تک پل", "Socket, earthed", "2.5 mm", "کابل افشان", "212000")
SCOPE = TenantScope(client_id="c1", tenant_id="t1")


@pytest.fixture(scope="module")
def gateway_db(pg_schema):
    from agentogami.kernel.state.migrate import upgrade
    from agentogami.testing.db import isolated_schema
    with isolated_schema(pg_schema.url) as schema:
        db = BudgetDb(schema)
        db.run(lambda engine: upgrade(engine, contract=True))
        yield db


class Query:
    """The retriever's query embedder: the same constant vector every chunk gets."""
    async def embed(self, texts):
        from agentogami.kernel.gateway.embeddings import EmbeddingVector
        return [EmbeddingVector("embed-test", 768, (0.1,) * 768) for _ in texts]


async def document_rig(engine, run, deps, tmp_path, *, content=CATALOG, name="catalog.csv"):
    """A real ingest service over the real store, one stored artifact, and an embedding wire that records every body."""
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.kernel.dispatch.attachments import AttachmentService
    from agentogami.kernel.dispatch.registry import ToolRegistry
    from agentogami.kernel.state.repositories import artifact_names

    units, store = SqlUnitOfWorkFactory(engine), KnowledgeStore(engine)
    await store.create_index(run.run_id, scope=SCOPE, model_id="embed-test", dimensions=768)
    blobs = FilesystemArtifactStore(tmp_path, client_id="c1", referenced=artifact_names(units, "c1"))
    attachment = await AttachmentService(units=units, store=blobs).ingest(run.identity.principal, run.session_id, content, name)
    service = host_api().KnowledgeIngestion(store, units=units, fetcher=Pages(), fence=fence_check,
        authority=ClientAuthority(run.identity.principal), currency="USD", artifacts=blobs, registry=ToolRegistry())
    sent, state = [], {"refuse": False}

    def answer(request):
        sent.append(json.loads(request.content))
        if state["refuse"]:   # the provider turns the request down (P70: a failure before anything is written)
            return httpx.Response(503, json={"error": {"message": "synthetic refusal"}})
        return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
            {"object": "embedding", "index": n, "embedding": [0.1] * 768} for n in range(len(sent[-1]["input"]))],
            "usage": {"prompt_tokens": 7, "total_tokens": 7}})
    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    embedder = build_embedder(ProviderModel(wire="openai", base_url="https://embedding.test/v1", model_name="embed-test",
        api_key=Secret(FAKE_KEY), max_output_tokens=1), budget=make_budget(RecordingEmit()), units=units,
        prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0), http_client=client, dimensions=768)

    class Rig:
        def __init__(self):
            self.sent, self.service, self.store, self.index = sent, service, store, run.run_id
            self.artifact, self.client, self.run, self.deps, self.embedder = attachment.artifact_ref, client, run, deps, embedder
            self.state = state

        async def upload(self, content, name="catalog.csv"):
            """Another stored artifact of the same session (the next week's file)."""
            return (await AttachmentService(units=units, store=blobs).ingest(
                run.identity.principal, run.session_id, content, name)).artifact_ref

        async def ingest(self, internal_columns=(), *, artifact=None, selection=None, **selecting):
            """The client's selection (with the columns it marked), then the dispatched ingest of exactly that selection."""
            artifact = artifact or self.artifact
            if selection is None:
                selection = await service.select_document(run.identity.principal, run.run_id, run.run_id, artifact,
                    internal_columns=internal_columns, **selecting)
            out = []

            class Job:
                async def embed(self, ignored):
                    out.append(await service.ingest_document(run.run_id, artifact, selection=selection, deps=deps, embedder=embedder))
                    return []
            await guarded_embedding(gateway("openai", [], units), run, Job(), ["start"], deps=deps, as_tool=True)
            return out[0]

        async def chunks(self):
            async with engine.connect() as conn:
                return [dict(row) for row in (await conn.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.text).where(
                    chunk_rows.c.index_name == run.run_id).order_by(chunk_rows.c.chunk_id))).mappings()]

        async def source_rows(self):
            async with engine.connect() as conn:
                return [dict(row) for row in (await conn.execute(select(sources).where(
                    sources.c.index_name == run.run_id))).mappings()]

        async def jobs(self):
            async with engine.connect() as conn:
                return [dict(row) for row in (await conn.execute(select(ingest_results).where(
                    ingest_results.c.index_name == run.run_id).order_by(ingest_results.c.created_at))).mappings()]

        async def search(self, query):
            return await PgvectorRetriever(store, index=run.run_id, embedder=Query(), floor=0).search(query, scope=SCOPE, top_k=5)
    return Rig()


def deps_of(gateway_db, run):
    actual = gateway_db.in_uow(lambda uow: uow.runs.get(run.run_id), run.scope)
    return run_deps(run).model_copy(update={"identity": run.identity, "scope": actual.scope})


def dump(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def no_private(value, *, headers=True):
    text = dump(value)
    for private in PRIVATE_VALUES + (PRIVATE_HEADERS if headers else ()):
        assert private not in text, private


@pytest.mark.postgres
def test_an_internal_column_reaches_no_chunk_embedding_source_row_digest_or_search_result(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path)
        # the client typed the names its own way: other case, other spacing
        row = await rig.ingest(["  Cost_Price", "SUPPLIER "])
        assert row["state"] == "complete" and row["pages_skipped"] == []
        assert row["selection"]["internal_columns"] == ["Cost_Price", "SUPPLIER"]   # names only, as the client typed them
        # 1. what was sent to be embedded (the provider's request bodies)
        embedded = [text for body in rig.sent for text in body["input"]]
        assert embedded and all(any(kept in text for kept in KEPT) or "Chunk" in text for text in embedded)
        no_private(rig.sent)
        for kept in KEPT:
            assert kept in dump(rig.sent), kept
        # 2. the chunks the store holds, 3. the source row, 4. the job row and what the tool tells the brain, 5. the outline (05.59: it replaced the digest)
        no_private(await rig.chunks())
        no_private(await rig.source_rows())
        no_private({key: value for key, value in row.items() if key != "selection"})
        no_private(row["outline"])
        # 6. a search for the kept words finds them, and a search for the private ones finds none of the private values
        found = await rig.search("Single-pole switch")
        assert found and any("Single-pole switch" in passage.text for passage in found)
        no_private([passage.text for passage in found] + [passage.source for passage in found])
        for query in ("121000", "Tehran Supply", "cost_price"):
            no_private([passage.text for passage in await rig.search(query)])
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_text_is_cut_before_chunking_so_a_row_survives_whole_and_the_rest_is_deterministic(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        first = await document_rig(engine, run, deps, tmp_path)
        await first.ingest(["cost_price", "supplier"])
        [chunk] = await first.chunks()
        # The kept column names head the chunk and each row is one line (a cell's line break read as a space)
        assert chunk["text"] == (
            "catalog.csv › SKU, نام کالا / Name, Price (toman), Notes\nChunk 1 of 1\n\n"
            "PE-1001,کلید تک پل / Single-pole switch,185000,\n"
            'PE-1002,"Socket, earthed",212000,ok\n'
            "PE-1003,Cable 2.5 mm,950000,new\n"
            "PE-1004,کابل افشان,۱۲۰۰۰۰۰,")
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("case", ["typo", "unterminated-quote", "not-a-csv-name", "shifted-row"])
def test_a_source_that_cannot_be_read_without_its_internal_columns_is_skipped_by_name_and_embeds_nothing(
        gateway_db, tmp_path, case):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)
    content, name, columns, reason, missing = {
        "typo": (CATALOG, "catalog.csv", ["cost_price", "suplier"], "internal-column-not-found", ["suplier"]),
        "unterminated-quote": (b'SKU,cost_price\nA,"121000\nB,5\n', "catalog.csv", ["cost_price"], "internal-columns-need-csv", None),
        "not-a-csv-name": (b"SKU,cost_price\nA,121000\n", "catalog.txt", ["cost_price"], "internal-columns-need-csv", None),
        "shifted-row": (b"SKU,cost_price\nA,121000,leftover\n", "catalog.csv", ["cost_price"], "internal-columns-misaligned", None),
    }[case]

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=content, name=name)
        row = await rig.ingest(columns)
        assert row["state"] == "failed" and row["pages_read"] == 0 and row["chunks"] == 0
        entry = {"source": rig.artifact, "reason": reason, **({} if missing is None else {"columns": missing})}
        assert row["pages_skipped"] == [entry]
        # fail closed: nothing was embedded, stored or searchable, and no digest names the file
        assert rig.sent == [] and await rig.chunks() == [] and await rig.source_rows() == []
        assert "121000" not in dump(row)
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_changing_the_excluded_set_re_ingests_the_same_source_and_the_same_set_does_not(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path)
        # before the client marked anything the file is read whole (the S6 state)
        await rig.ingest()
        whole = await rig.chunks()
        assert "121000" in dump(whole) and "Tehran Supply" in dump(whole)
        requests = len(rig.sent)

        marked = await rig.ingest(["cost_price", "supplier"])
        assert marked["state"] == "complete" and marked["pages_skipped"] == [] and len(rig.sent) == requests + 1
        cut = await rig.chunks()
        no_private(cut)
        assert not {chunk["chunk_id"] for chunk in whole} & {chunk["chunk_id"] for chunk in cut}   # the whole file's chunks are gone
        assert len(await rig.source_rows()) == 1                                                  # one source, replaced in place

        again = await rig.ingest(["COST_PRICE", " Supplier"])   # the same set in other words: nothing to do, nothing paid
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == requests + 1
        assert await rig.chunks() == cut

        narrower = await rig.ingest(["supplier"])               # another set: read again; the cost figures return, the supplier does not
        assert narrower["state"] == "complete" and len(rig.sent) == requests + 2
        text = dump(await rig.chunks())
        assert "121000" in text and "Tehran Supply" not in text and "Supplier" not in text
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_selection_is_the_only_authority_a_tool_cannot_add_or_drop_a_column(gateway_db, tmp_path):
    """The ingest consumes the columns the host stored with the client's selection; the dispatched call has no argument
    for them, and a selection made without any ingests the file as the client chose (whole)."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path)
        job = await rig.service.select_document(run.identity.principal, run.run_id, run.run_id, rig.artifact,
            internal_columns=["cost_price"])
        stored = (await rig.jobs())[0]["selection"]
        assert stored["internal_columns"] == ["cost_price"] and stored["sources"] == [rig.artifact]
        plain = await rig.service.select_document(run.identity.principal, run.run_id, run.run_id, rig.artifact)
        assert "internal_columns" not in (await rig.jobs())[1]["selection"] and plain != job
        from agentogami.contracts import GuardViolation
        with pytest.raises(GuardViolation):    # more names than a catalog has
            await rig.service.select_document(run.identity.principal, run.run_id, run.run_id, rig.artifact,
                internal_columns=[f"c{n}" for n in range(51)])
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_document_route_stores_the_columns_the_client_marked_inside_the_selection(gateway_db):
    """The client's upload card is the only issuer: the route carries the column names into the authenticated selection."""
    from hashlib import sha256
    from fastapi import FastAPI
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.knowledge_routes import knowledge_router
    from agentogami.kernel.policy.authority import CurrentIdentity
    run = gateway_db.seed_run()
    principal = run.identity.principal
    token = "synthetic-internal-columns-token"
    auth = Authenticator([(sha256(token.encode()).digest(), principal)], identities=[CurrentIdentity(principal, frozenset())])

    async def scenario(engine):
        units, store = SqlUnitOfWorkFactory(engine), KnowledgeStore(engine)
        await store.create_index(run.run_id, scope=SCOPE, model_id="offline", dimensions=768)
        service = host_api().KnowledgeIngestion(store, units=units, fetcher=Pages(), fence=fence_check, authority=auth, currency="USD")
        app = FastAPI()
        app.include_router(knowledge_router(auth, service))
        body = {"index": run.run_id, "run_id": run.run_id, "artifact_id": "a" * 32}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": "Bearer " + token}) as client:
            for refused in ({"internal_columns": [""]}, {"internal_columns": ["  "]}, {"internal_columns": "cost_price"},
                            {"internal_columns": ["x" * 201]}, {"internal_columns": [f"c{n}" for n in range(51)]},
                            {"internal_columns": [3]}, {"confirm": True}):
                assert (await client.post("/api/knowledge/selections/documents", json={**body, **refused})).status_code == 422, refused
            # pages have no columns: the field is not part of that selection at all
            assert (await client.post("/api/knowledge/selections/pages", json={
                "index": run.run_id, "run_id": run.run_id, "urls": ["https://public.example/a"], "internal_columns": ["x"]})).status_code == 422
            plain = await client.post("/api/knowledge/selections/documents", json=body)
            marked = await client.post("/api/knowledge/selections/documents", json={
                **body, "internal_columns": [" Cost_Price", "supplier", "COST_PRICE"]})
            assert plain.status_code == marked.status_code == 200
        async with engine.connect() as conn:
            rows = {row["job_id"]: row["selection"] for row in (await conn.execute(select(ingest_results).where(
                ingest_results.c.index_name == run.run_id))).mappings()}
        assert "internal_columns" not in rows[plain.json()["job_id"]]
        assert rows[marked.json()["job_id"]]["internal_columns"] == ["Cost_Price", "supplier"]   # stripped, one per name
    gateway_db.run(scenario)
