"""A reading of the client's chosen pages stores a page built by JavaScript from the WaterCrawl scrape, and
the reading says how many pages went to that paid service. Without a WaterCrawl key the page keeps its honest reason.

The site is the scripted fetcher of test_knowledge_ingest_budget; WaterCrawl is an `httpx.MockTransport` behind the host's real
`WaterCrawlPages` (its HTTP seam, as tests/capabilities/test_web_fallback.py does). Nothing leaves the machine."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from gateway_harness import gateway, run_deps
from budget_harness import fence_check
from test_embeddings import guarded_embedding
from test_knowledge_ingest_budget import ClientAuthority, Pages, gateway_db, host_api  # noqa: F401  (the fixture is imported)
from test_sweep1_ingest import FakeEmbedder

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "capabilities"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "adapters"))
from test_web_tools import Secrets  # noqa: E402

from agentogami.capabilities.knowledge.store import KnowledgeStore, chunk_rows, sources
from agentogami.contracts import SecretErrorKind, SecretUnavailable, TenantScope
from agentogami.hosts.knowledge_wiring import WaterCrawlPages
from agentogami.kernel.state import SqlUnitOfWorkFactory

KEY = "synthetic-watercrawl-key"
UUID = "9b494ef0-a619-4df4-9782-98c8db4a46e5"


class NoKey(Secrets):
    async def resolve(self, ref):
        if ref.secret == "WATERCRAWL_API_KEY":
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        return await super().resolve(ref)


def watercrawl(requests):
    def answer(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(201, json={"uuid": UUID})
        events = [{"type": "result", "data": {"result": {"markdown": "Opening hours: 9 to 17, Monday to Friday.",
                                                         "metadata": {"title": "Hours"}}}},
                  {"type": "state", "data": {"status": "finished"}}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="".join("data: " + json.dumps(e) + "\n\n" for e in events).encode())
    return answer


def _ingest(gateway_db, secrets):
    run = gateway_db.seed_run(spend=10_000_000)

    async def read(uow):
        return await uow.runs.get(run.run_id)
    actual = gateway_db.in_uow(read, run.scope)
    deps = run_deps(run).model_copy(update={"identity": run.identity, "scope": actual.scope})
    scope = TenantScope(client_id="c1", tenant_id="t1")
    urls = ["https://public.example/manual", "https://public.example/script"]
    out, requests = {}, []

    async def scenario(engine):
        store, units = KnowledgeStore(engine), SqlUnitOfWorkFactory(engine)
        await store.create_index(run.run_id, scope=scope, model_id="embed-test", dimensions=768)
        client = httpx.AsyncClient(transport=httpx.MockTransport(watercrawl(requests)))
        scraper = WaterCrawlPages(client, secret=secrets.resolve, env="test", timeout_s=5.0)
        service = host_api().KnowledgeIngestion(store, units=units, fetcher=Pages(), fence=fence_check,
            authority=ClientAuthority(deps.identity.principal), currency="USD", page_scraper=scraper)
        selection = await service.select_pages(deps.identity.principal, run.run_id, run.run_id, urls)

        class Job:
            async def embed(self, ignored):
                out["result"] = await service.ingest_pages(run.run_id, urls, selection=selection, deps=deps,
                                                           embedder=FakeEmbedder("none", "short"))
                return []
        await guarded_embedding(gateway("openai", [], units), run, Job(), ["start"], deps=deps, as_tool=True)
        out["row"] = await store.job(selection, scope=scope, owner_subject_id="u1", run_id=run.run_id)
        async with engine.connect() as conn:
            out["saved"] = sorted((await conn.execute(select(sources.c.source).where(
                sources.c.index_name == run.run_id))).scalars().all())
            out["texts"] = (await conn.execute(select(chunk_rows.c.text).where(
                chunk_rows.c.index_name == run.run_id))).scalars().all()
    gateway_db.run(scenario)
    return urls, out, requests


@pytest.mark.postgres
def test_a_chosen_page_built_by_javascript_is_stored_from_the_rendering_service_and_the_reading_counts_it(gateway_db):
    urls, out, requests = _ingest(gateway_db, Secrets(origin="https://provider.example", credential=KEY))
    row = out["row"]
    assert row["state"] == "complete" and row["pages_read"] == 2 and row["pages_skipped"] == []
    assert row["cost"]["rendered_pages"] == 1, "the paid page is on the reading the client sees"
    assert out["saved"] == urls
    assert any("Opening hours: 9 to 17" in text for text in out["texts"])
    assert requests == [("POST", "/api/v1/core/crawl-requests/"), ("GET", f"/api/v1/core/crawl-requests/{UUID}/status/")]


@pytest.mark.postgres
def test_without_a_watercrawl_key_the_page_is_skipped_as_needing_a_browser_and_nothing_is_counted(gateway_db):
    urls, out, requests = _ingest(gateway_db, NoKey(origin="https://provider.example"))
    row = out["row"]
    assert row["state"] == "partial" and row["pages_read"] == 1
    assert row["pages_skipped"] == [{"source": urls[1], "reason": "renderer-unavailable"}]
    assert "rendered_pages" not in row["cost"] and requests == []
    assert out["saved"] == [urls[0]]
