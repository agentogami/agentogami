"""Bug-class sweep 1, P64: one bad page never aborts the whole ingest, and a refusal about the whole job still does.

G6 run 1: one long page ended `ingest_pages` "outcome uncertain" and the brain never saw the pages that were stored (fixed in
round 10 for the embedding window). The sweep found the same shape in the per-page `except` ladder: every `GuardViolation`
was a whole-job stop, including the one that is about a single page (its embedding came back with the wrong number of
vectors). That page is skipped by name now; the refusals that are about the run (owner, scope, policy, index model,
cancellation) still stop the job, as does `StateUnavailable`, so a refusal that every later page would meet is not paid for
page after page."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from gateway_harness import gateway, run_deps
from budget_harness import fence_check
from test_embeddings import guarded_embedding
from test_knowledge_ingest_budget import ClientAuthority, Pages, gateway_db, host_api  # noqa: F401  (the fixture is imported)

from agentogami.capabilities.knowledge.store import KnowledgeStore, sources
from agentogami.contracts import GuardViolation, TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state import SqlUnitOfWorkFactory


class TitledPages(Pages):
    """Three pages whose titles tell them apart at the embedder."""
    async def fetch_raw(self, url, *, before_request=None):
        if url.endswith("robots.txt") or before_request is None:
            return await super().fetch_raw(url, before_request=before_request)
        before_request(url)
        self.read.append(url)
        name = url.rsplit("/", 1)[1]
        return dict(url=url, status=200, content_type="text/html", body=f"<title>{name}</title><p>Words of {name}.</p>".encode())


class FakeEmbedder:
    """Returns one vector per text, except it misbehaves for the page titled `bad_title`."""
    model_id = "embed-test"   # the host refuses a reader that does not name the index's model before it embeds (review)

    def __init__(self, bad_title, how):
        self.bad_title, self.how, self.calls = bad_title, how, []

    async def embed(self, texts):
        self.calls.append(texts[0].split("\n", 1)[0])
        vector = EmbeddingVector("embed-test", 768, (0.1,) * 768)
        if texts[0].startswith(self.bad_title + "\n"):
            if self.how == "short":
                return tuple(vector for _ in texts[:-1])
            raise GuardViolation("Knowledge index model changed")
        return tuple(vector for _ in texts)


def _ingest(gateway_db, how):
    run = gateway_db.seed_run(spend=10_000_000)

    async def read(uow):
        return await uow.runs.get(run.run_id)
    actual = gateway_db.in_uow(read, run.scope)
    deps = run_deps(run).model_copy(update={"identity": run.identity, "scope": actual.scope})
    scope = TenantScope(client_id="c1", tenant_id="t1")
    urls = ["https://public.example/" + name for name in ("first", "bad", "last")]
    out = {}

    async def scenario(engine):
        store, units, pages = KnowledgeStore(engine), SqlUnitOfWorkFactory(engine), TitledPages()
        await store.create_index(run.run_id, scope=scope, model_id="embed-test", dimensions=768)
        service = host_api().KnowledgeIngestion(store, units=units, fetcher=pages, fence=fence_check,
            authority=ClientAuthority(deps.identity.principal), currency="USD")
        selection = await service.select_pages(deps.identity.principal, run.run_id, run.run_id, urls)
        embedder = FakeEmbedder("bad", how)

        class Job:
            async def embed(self, ignored):
                try:
                    out["result"] = await service.ingest_pages(run.run_id, urls, selection=selection, deps=deps, embedder=embedder)
                except GuardViolation as stop:
                    out["stopped"] = str(stop)
                return []
        await guarded_embedding(gateway("openai", [], units), run, Job(), ["start"], deps=deps, as_tool=True)
        out["row"] = await store.job(selection, scope=scope, owner_subject_id="u1", run_id=run.run_id)
        async with engine.connect() as conn:
            out["saved"] = (await conn.execute(select(sources.c.source).where(sources.c.index_name == run.run_id))).scalars().all()
        out["embedded"], out["read"] = embedder.calls, pages.read
    gateway_db.run(scenario)
    return urls, out


@pytest.mark.postgres
def test_one_page_with_a_wrong_vector_count_is_skipped_by_name_and_the_others_are_stored(gateway_db):
    urls, out = _ingest(gateway_db, "short")
    assert "stopped" not in out, "a page-level refusal is a normal tool result, not an exception"
    assert sorted(out["saved"]) == sorted([urls[0], urls[2]])
    assert out["embedded"] == ["first", "bad", "last"], "the page after the bad one was read and embedded"
    row = out["result"]
    assert row["state"] == "partial" and row["pages_read"] == 3 and row["chunks"] == 2
    assert row["pages_skipped"] == [{"source": urls[1], "reason": "embedding-count-mismatch"}]


@pytest.mark.postgres
def test_a_refusal_about_the_whole_job_still_stops_it_before_the_next_page_is_paid_for(gateway_db):
    urls, out = _ingest(gateway_db, "job")
    assert out["stopped"] == "Knowledge index model changed"
    assert out["saved"] == [urls[0]], "the page before it stays stored"
    assert out["embedded"] == ["first", "bad"], "no later page was embedded"
    row = out["row"]
    assert row["state"] == "partial"
    assert row["pages_skipped"] == [{"source": urls[1], "reason": "GuardViolation"}, {"source": urls[2], "reason": "GuardViolation"}]
