"""Item 10 of the brain build list: every passage the store returns says where it sits, for every kind of source.

Real Postgres (`pg_schema`), offline embeddings, the store's own writer. A structured document's passage names its section path and
page, a web page's its title and URL path, a CSV's its sheet and columns, and an older document its name; the search of both tool
versions and `fetch_passage` carry the same address, and the rendered passage shows it.
"""
from __future__ import annotations

import pytest

from agentogami.capabilities.knowledge.ingest import chunk_document, structured_document
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, PgvectorRetriever, Readable
from agentogami.capabilities.retrieval.render import render_passages
from agentogami.contracts import TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import isolated_schema, run_async

pytestmark = pytest.mark.postgres

OWN = TenantScope(client_id="client", tenant_id="tenant")
POLICY, PAGE, SHEET, OLD = (c * 12 + "0001" for c in "abcd")
URL = "https://shop.example/help/%D8%A7%D8%B1%D8%B3%D8%A7%D9%84"
PAGES = ["# Leave policy\nIntro words about leave.\n", "## Annual leave\nThe needle: twenty days of annual leave.\n",
         "### Carry-over\nThe needle carries over five days.\n"]


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


def vector():
    return EmbeddingVector("offline", 768, (1.,) + (0.,) * 767)


class Embedder:
    async def embed(self, texts):
        return (vector(),)


async def library(engine):
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    await store.create_index("manuals", scope=OWN, model_id="offline", dimensions=768)
    document = structured_document("Leave policy.pdf", PAGES, kind="md")
    await store.replace_source("manuals", POLICY, scope=OWN, kind="document", source="Leave policy.pdf", content_sha256="1" * 64,
        workspace_id="w1", anatomy=document.anatomy, chunks=[
            KnowledgeChunk(f"{POLICY}-{n}", c.text, vector(), None, c.section_id, c.start_char, c.end_char, c.page_from, c.page_to)
            for n, c in enumerate(document.chunks, 1)])
    for source_id, kind, name, title, text in (
            (PAGE, "page", URL, "Shipping and returns", "The needle ships in two days."),
            (SHEET, "document", "Price list.csv", "Price list.csv",
             "sku,name,price\n" + "\n".join(f"A{n},the needle bread {n},{n}" for n in range(200))),
            (OLD, "document", "Old handbook.docx", "Old handbook.docx", "The needle of the old handbook.")):
        chunks = [KnowledgeChunk(f"{source_id}-{n}", body, vector()) for n, body in enumerate(chunk_document(title, text), 1)]
        await store.replace_source("manuals", source_id, scope=OWN, kind=kind, source=name, content_sha256="2" * 64,
                                   chunks=chunks, workspace_id="w1")
    return PgvectorRetriever(store, index="manuals", embedder=Embedder(), readable=Readable("w1", None), floor=0)


def run(fixture, scenario):
    async def go():
        engine = fixture.engine()
        try:
            await scenario(engine)
        finally:
            await engine.dispose()
    run_async(go())


def test_every_kind_of_passage_carries_its_address_in_both_searches_and_a_fetch(knowledge_schema):
    seen = {}

    async def scenario(engine):
        retriever = await library(engine)
        seen["v1"] = await retriever.search("needle", scope=OWN, top_k=50)
        seen["v2"] = [item.passage for item in (await retriever.search_in("needle", scope=OWN, top_k=50, sources=None)).passages]
        later = next(p for p in seen["v1"] if p.id.startswith(SHEET) and not p.id.endswith("-1"))
        seen["fetched"] = await retriever.fetch(later.id, scope=OWN)
    run(knowledge_schema, scenario)
    for passages in (seen["v1"], seen["v2"]):
        by_source = {}
        for passage in passages:
            by_source.setdefault(passage.id[:16], set()).add(passage.address)
        assert by_source[PAGE] == {"Shipping and returns · /help/ارسال"}
        assert by_source[SHEET] == {"Price list.csv · columns: sku, name, price"}, "a later chunk of rows still names its columns"
        assert by_source[OLD] == {"Old handbook.docx"}
        assert {"Leave policy.pdf › Leave policy › Annual leave, page 2",
                "Leave policy.pdf › Leave policy › Annual leave › Carry-over, page 3"} <= by_source[POLICY]
    assert seen["fetched"].address == "Price list.csv · columns: sku, name, price"
    rendered = render_passages([seen["fetched"]])
    assert 'address="Price list.csv · columns: sku, name, price"' in rendered
