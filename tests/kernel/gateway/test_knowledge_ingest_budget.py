"""04.85 job truth uses the real embedding budget and durable usage, offline."""
from __future__ import annotations

import importlib
import importlib.util
import json
import asyncio

import httpx
import pytest
from sqlalchemy import select

from gateway_harness import FAKE_KEY, gateway, run_deps
from budget_harness import BudgetDb, RecordingEmit, make_budget, fence_check
from test_embeddings import guarded_embedding

from agentogami.contracts import Secret, TenantScope
from agentogami.kernel.gateway import ProviderModel, build_embedder
from agentogami.kernel.gateway.pricing import Prices
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.capabilities.knowledge.store import KnowledgeStore, ingest_results, sources, chunk_rows


@pytest.fixture(scope="module")
def gateway_db(pg_schema):
    """The actual canonical forward chain, including PR/RPC and ingestion jobs. 0030 is a contract step,
    so the chain crosses it explicitly, as the budget harness does (tests/kernel/budget/budget_harness.py)."""
    from agentogami.kernel.state.migrate import upgrade
    from agentogami.testing.db import isolated_schema
    with isolated_schema(pg_schema.url) as schema:
        db = BudgetDb(schema)
        db.run(lambda engine: upgrade(engine, contract=True))
        yield db


@pytest.mark.postgres
@pytest.mark.parametrize("outcome", ["success", "error", "cancelled"])
def test_knowledge_embedding_receipt_has_only_exact_call_attempts_and_survives_failure(gateway_db, outcome):
    import agentogami.kernel.gateway.embeddings as embedding_api
    assert hasattr(embedding_api, "_collect_embedding_attempts"), "04.85 needs exact gateway-produced attempts per job"
    run = gateway_db.seed_run()
    receipts = []
    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        calls = []
        unrelated_entered, release_unrelated = asyncio.Event(), asyncio.Event()
        async def answer(request):
            calls.append(request.headers["x-agentogami-attempt-id"])
            owned = json.loads(request.content)["input"] == ["owned job"]
            if not owned:
                unrelated_entered.set()
                await release_unrelated.wait()
            else:
                release_unrelated.set()
            if owned and outcome == "error":
                return httpx.Response(400, json={"error": {"message": "synthetic error"}})   # Not transient, so one attempt
            if owned and outcome == "cancelled":
                raise asyncio.CancelledError()
            return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                {"object": "embedding", "index": 0, "embedding": [0.1] * 768}], "usage": {"prompt_tokens": 7, "total_tokens": 7}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            embedder = build_embedder(ProviderModel(wire="openai", base_url="https://embedding.test/v1", model_name="embed-test",
                api_key=Secret(FAKE_KEY), max_output_tokens=1), budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0), http_client=client)
            class Tracked:
                async def embed(self, texts):
                    unrelated = asyncio.create_task(embedder.embed(["unrelated retrieval"]))
                    await unrelated_entered.wait()
                    with embedding_api._collect_embedding_attempts() as receipt:
                        receipts.append(receipt)
                        async def copied_child():
                            with pytest.raises(Exception, match="receipt|task"):
                                await embedder.embed(["copied task"])
                        await asyncio.create_task(copied_child())
                        with pytest.raises(Exception, match="nested"):
                            with embedding_api._collect_embedding_attempts():
                                pass
                        if outcome == "success":
                            await embedder.embed(["owned job"])
                        elif outcome == "error":
                            with pytest.raises(embedding_api.EmbeddingRefused):
                                await embedder.embed(["owned job"])
                        else:
                            with pytest.raises(asyncio.CancelledError):
                                await embedder.embed(["owned job"])
                        await unrelated
                    return []
            await guarded_embedding(gateway("openai", [], units), run, Tracked(), ["start"], as_tool=True)
        assert receipts[0].attempt_ids == (calls[1],)
        assert len(calls) == 2
    gateway_db.run(scenario)
    [own] = [row for row in gateway_db.reservations(run) if row["attempt_id"] in receipts[0].attempt_ids]
    assert own["status"] == ("settled" if outcome == "success" else "held")


@pytest.mark.postgres
def test_knowledge_picker_backend_only_accepts_authenticated_client_and_exact_choice(gateway_db):
    assert importlib.util.find_spec("agentogami.hosts.knowledge_routes") is not None, "04.85 needs an authenticated picker backend"
    from hashlib import sha256
    from fastapi import FastAPI
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.knowledge_routes import knowledge_router
    api = host_api()
    run = gateway_db.seed_run()
    principal = run.identity.principal
    token = "synthetic-knowledge-client-token"
    auth = Authenticator([(sha256(token.encode()).digest(), principal)], identities=[CurrentIdentity(principal, frozenset())])
    pages = Pages()
    async def scenario(engine):
        units, store = SqlUnitOfWorkFactory(engine), KnowledgeStore(engine)
        await store.create_index(run.run_id, scope=TenantScope(client_id="c1", tenant_id="t1"), model_id="offline", dimensions=768)
        service = api.KnowledgeIngestion(store, units=units, fetcher=pages, fence=fence_check, authority=auth, currency="USD")
        app = FastAPI()
        app.include_router(knowledge_router(auth, service))
        body = {"index": run.run_id, "run_id": run.run_id, "urls": ["https://public.example/chosen"]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post("/api/knowledge/selections/pages", json=body)).status_code == 401
            client.headers["Authorization"] = "Bearer " + token
            assert (await client.post("/api/knowledge/selections/pages", json={**body, "confirm": True})).status_code == 422
            assert (await client.post("/api/knowledge/selections/pages", json={**body,
                "urls": [f"https://public.example/{n}" for n in range(201)]})).status_code == 422
            chosen = await client.post("/api/knowledge/selections/pages", json=body)
            assert chosen.status_code == 200
            selection = chosen.json()["job_id"]
            report = await client.get("/api/knowledge/jobs/" + selection, params={"run_id": run.run_id})
            assert report.status_code == 200
            assert "selection" not in report.json() and report.json()["state"] == "selected"
        async with units(run.scope) as uow:
            recorded = await uow.runs.get(run.run_id)
        deps = run_deps(run).model_copy(update={"identity": run.identity, "scope": recorded.scope})
        for index, urls, altered in ((run.run_id, ["https://public.example/other"], deps),
                ("other-index", body["urls"], deps),
                (run.run_id, body["urls"], deps.model_copy(update={"identity": deps.identity.model_copy(update={
                    "principal": principal.model_copy(update={"subject_id": "attacker"})})}))):
            from agentogami.contracts import GuardViolation
            with pytest.raises(GuardViolation, match="client selection"):
                await service.ingest_pages(index, urls, selection=selection, deps=altered, embedder=None)
        assert pages.read == []
        from agentogami.contracts import GuardViolation
        with pytest.raises(GuardViolation, match="governed tool"):
            await service.ingest_pages(run.run_id, body["urls"], selection=selection, deps=deps, embedder=None)
        row = await store.job(selection, scope=TenantScope(client_id="c1", tenant_id="t1"), owner_subject_id="u1", run_id=run.run_id)
        assert row["state"] == "failed" and row["cost"]["amount"] == 0
        assert pages.read == []
        second = await service.select_pages(principal, run.run_id, run.run_id, body["urls"])
        owner = {"scope": TenantScope(client_id="c1", tenant_id="t1"), "owner_subject_id": "u1", "run_id": run.run_id}
        claims = await asyncio.gather(store.claim_job(second, **owner), store.claim_job(second, **owner))
        assert sorted(claims) == [False, True]
        unresolved = await service.ingest_pages(run.run_id, body["urls"], selection=second, deps=deps, embedder=None)
        assert unresolved["state"] == "running" and unresolved["cost"]["amount"] is None
        assert pages.read == [], "a claimed or interrupted job is never resent"
    gateway_db.run(scenario)


def host_api():
    assert importlib.util.find_spec("agentogami.hosts.knowledge") is not None, (
        "04.85 requires host-authenticated selection and durable ingest jobs")
    return importlib.import_module("agentogami.hosts.knowledge")


class Pages:
    def __init__(self):
        self.read = []

    async def fetch_raw(self, url, *, before_request=None):
        from agentogami.adapters.http.web import WebRequestRefused
        if before_request:
            before_request(url)
        self.read.append(url)
        if url.endswith("robots.txt"):
            return dict(url=url, status=200, body=b"User-agent: *\nDisallow: /private", content_type="text/plain")
        if url.endswith("/fail"):
            raise WebRequestRefused("Synthetic failed page")
        if url.endswith("/script"):
            return dict(url=url, status=200, body=b'<div id="root"></div><script src="app.js"></script>', content_type="text/html")
        return dict(url=url, status=200, body=b"<title>Manual</title><p>Useful untrusted words</p>", content_type="text/html")


class ClientAuthority:
    def __init__(self, principal):
        self.principal = principal

    async def current(self, client_id, tenant_id, subject_id):
        if (client_id, tenant_id, subject_id) == (self.principal.client_id, self.principal.tenant_id, self.principal.subject_id):
            return CurrentIdentity(self.principal, frozenset())
        return None


@pytest.mark.postgres
def test_knowledge_stop_preserves_published_and_earlier_failed_source_truth(gateway_db):
    from agentogami.contracts import LimitReached
    run = gateway_db.seed_run(spend=14)
    async def read(uow):
        return await uow.runs.get(run.run_id)
    actual = gateway_db.in_uow(read, run.scope)
    deps = run_deps(run).model_copy(update={"identity": run.identity, "scope": actual.scope})
    scope = TenantScope(client_id="c1", tenant_id="t1")
    urls = ["https://public.example/" + path for path in ("fail", "first", "second", "pending")]
    async def scenario(engine):
        store, units, pages, sent = KnowledgeStore(engine), SqlUnitOfWorkFactory(engine), Pages(), []
        await store.create_index(run.run_id, scope=scope, model_id="embed-test", dimensions=768)
        service = host_api().KnowledgeIngestion(store, units=units, fetcher=pages, fence=fence_check,
            authority=ClientAuthority(deps.identity.principal), currency="USD")
        selection = await service.select_pages(deps.identity.principal, run.run_id, run.run_id, urls)
        def answer(request):
            sent.append(request.headers["x-agentogami-attempt-id"])
            return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                {"object": "embedding", "index": 0, "embedding": [0.1] * 768}],
                "usage": {"prompt_tokens": 7, "total_tokens": 7}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            embedder = build_embedder(ProviderModel(wire="openai", base_url="https://embedding.test/v1",
                model_name="embed-test", api_key=Secret(FAKE_KEY), max_output_tokens=1),
                budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0),
                http_client=client, dimensions=768)
            class Job:
                async def embed(self, ignored):
                    await service.ingest_pages(run.run_id, urls, selection=selection, deps=deps, embedder=embedder)
                    return []
            with pytest.raises(LimitReached):
                await guarded_embedding(gateway("openai", [], units), run, Job(), ["start"], deps=deps, as_tool=True)
        row = await store.job(selection, scope=scope, owner_subject_id="u1", run_id=run.run_id)
        async with engine.connect() as conn:
            saved = (await conn.execute(select(sources.c.source).where(sources.c.index_name == run.run_id))).scalars().all()
        assert saved == [urls[1]] and len(sent) == 1
        assert row["state"] == "partial", "a stopped job must retain its completed publication"
        assert row["pages_skipped"] == [{"source": urls[0], "reason": "WebRequestRefused"},
            {"source": urls[2], "reason": "LimitReached"}, {"source": urls[3], "reason": "LimitReached"}]
        assert (row["pages_read"], row["chunks"], row["tokens"], row["cost"]["amount"]) == (2, 1, 7, 14)
        assert len(row["attempt_ids"]) == len(set(row["attempt_ids"])) == 2
        assert row["attempt_ids"][0] == sent[0]  # second attempt is refused before provider I/O
        assert pages.read == ["https://public.example/robots.txt", *urls[:3]]
    gateway_db.run(scenario)


class LongPostPages(Pages):
    """P64: the G6 site's long Persian blog post (over 100 chunks, so more than one request) among two short pages."""
    LONG = "سلام دنیا، این یک نوشته بسیار طولانی است. " * 2400

    async def fetch_raw(self, url, *, before_request=None):
        if not url.endswith("/long"):
            return await super().fetch_raw(url, before_request=before_request)
        if before_request:
            before_request(url)
        self.read.append(url)
        return dict(url=url, status=200, content_type="text/html",
                    body=f"<title>Long</title><p>{self.LONG}</p>".encode())


@pytest.mark.postgres
@pytest.mark.parametrize("window, state, skipped", [
    (8192, "complete", []),                                             # the long page is split into requests that fit
    (1300, "partial", [("long", "too-long-for-embedding-window")]),     # one chunk alone cannot fit: only that page is skipped
])
def test_one_long_page_never_stops_the_other_pages_of_ingest_pages(gateway_db, window, state, skipped):
    """P64 (G6 run 1): LimitReached(CONTEXT) from one page's embedding request ended the whole tool as "outcome uncertain"."""
    run = gateway_db.seed_run(spend=10_000_000)
    async def read(uow):
        return await uow.runs.get(run.run_id)
    actual = gateway_db.in_uow(read, run.scope)
    deps = run_deps(run).model_copy(update={"identity": run.identity, "scope": actual.scope})
    scope = TenantScope(client_id="c1", tenant_id="t1")
    urls = ["https://public.example/" + path for path in ("first", "long", "last")]
    sent, results = [], []
    async def scenario(engine):
        store, units, pages = KnowledgeStore(engine), SqlUnitOfWorkFactory(engine), LongPostPages()
        await store.create_index(run.run_id, scope=scope, model_id="embed-test", dimensions=768)
        service = host_api().KnowledgeIngestion(store, units=units, fetcher=pages, fence=fence_check,
            authority=ClientAuthority(deps.identity.principal), currency="USD")
        selection = await service.select_pages(deps.identity.principal, run.run_id, run.run_id, urls)
        def answer(request):
            sent.append(json.loads(request.content)["input"])
            return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                {"object": "embedding", "index": n, "embedding": [0.1] * 768} for n in range(len(sent[-1]))],
                "usage": {"prompt_tokens": 7 * len(sent[-1]), "total_tokens": 7 * len(sent[-1])}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            embedder = build_embedder(ProviderModel(wire="openai", base_url="https://embedding.test/v1",
                model_name="embed-test", api_key=Secret(FAKE_KEY), max_output_tokens=1, window=window),
                budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0),
                http_client=client, dimensions=768)
            class Job:
                async def embed(self, ignored):
                    results.append(await service.ingest_pages(run.run_id, urls, selection=selection, deps=deps, embedder=embedder))
                    return []
            await guarded_embedding(gateway("openai", [], units), run, Job(), ["start"], deps=deps, as_tool=True)
        async with engine.connect() as conn:
            saved = (await conn.execute(select(sources.c.source).where(sources.c.index_name == run.run_id))).scalars().all()
        assert pages.read[1:] == urls, "every selected page was read, none after the long one was dropped"
        assert sorted(saved) == sorted(url for url in urls if not any(url.endswith("/" + name) for name, _ in skipped))
    gateway_db.run(scenario)
    [row] = results       # a normal tool result, not an exception, and it names what was skipped and why
    assert row["state"] == state and row["pages_read"] == 3
    assert row["pages_skipped"] == [{"source": "https://public.example/" + name, "reason": reason} for name, reason in skipped]
    if not skipped:
        assert len(sent) > 2 and all(len(request) <= 100 for request in sent) and row["chunks"] > 60
    assert row["outline"]["sources"] == 3, "the brain gets what was read (05.59 b)"


@pytest.mark.postgres
def test_knowledge_descriptor_native_worker_dispatch_publishes_and_presents_exact_job(gateway_db, monkeypatch):
    from pathlib import Path
    import sys
    from types import ModuleType
    # Reuse the existing offline streamed-provider and runtime read harnesses.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "runtime"))
    from execute_harness import Call, Rig, Turn, spec, FixedRootScope
    from runtime_harness import RuntimeDb, CORE_RELEASE
    from compose_harness import DictSecrets, EXAMPLE, fixed_ceiling
    from test_embedding_role import embedding_composition
    from agentogami.contracts import AgentSpec, RunStatus
    from agentogami.hosts.worker import Worker
    from agentogami.hosts.requirements import act_requirements
    from agentogami.capabilities.knowledge.descriptor import KnowledgeDescriptor
    from agentogami.kernel.budget import Budget
    from agentogami.kernel.compose import Composer, DeploySpec
    from agentogami.kernel.dispatch.pending_actions import PendingActions
    from agentogami.kernel.policy.revisions import current_revision
    from agentogami.kernel.runtime import Runtime
    from agentogami.kernel.state import tables
    from pydantic_ai.messages import ToolReturnPart

    raw = spec(tools=(), profile="act").model_dump(mode="json")
    _, deploy = embedding_composition()
    raw["capabilities"] = {"knowledge": {}}
    raw["audience"] = "internal"  # Only internal agents ingest
    raw["models"]["embedding"] = {"model": "embedding-test:embed-test", "max_output_tokens": 1}
    selected = {}
    async def ingest_turn(request):
        return Turn(calls=(Call("ingest_pages", selected, id="native-knowledge-ingest"),))
    db = RuntimeDb(gateway_db.schema)
    rig = Rig(db, [ingest_turn, Turn(text="Knowledge indexed")], tools=(), scopes=frozenset(),
        allowed_tools=frozenset({"ingest_pages"}), agent=AgentSpec.model_validate(raw),
        deploy=DeploySpec.model_validate(deploy))
    sent, pages = [], Pages()
    async def scenario(engine):
        units, store = SqlUnitOfWorkFactory(engine), KnowledgeStore(engine)
        runtime = None
        async def fence(uow, value):
            return await runtime.fence(uow, value)
        authority = ClientAuthority(rig.principal())
        service = host_api().KnowledgeIngestion(store, units=units, fetcher=pages, fence=fence,
            authority=authority, currency="USD")
        module = ModuleType("knowledge_native_test_catalog")
        module.descriptor = KnowledgeDescriptor(service=service, discovery=None)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        budget = Budget(emit=rig.emit, fence=fence, clock=rig.clock)
        async def answer(request):
            if not request.url.path.endswith("/embeddings"):
                return await rig.census.handle_async_request(request)
            sent.append(request.headers["x-agentogami-attempt-id"])
            payload = json.loads(request.content)
            assert payload["input"] == ["Manual\nChunk 1 of 1\n\nManual Useful untrusted words"]
            return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                {"object": "embedding", "index": 0, "embedding": [0.1] * 768}],
                "usage": {"prompt_tokens": 7, "total_tokens": 7}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            made = Composer(client_id=rig.client_id, deploy=rig.deploy, units=units, budget=budget,
                secrets=DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY, "embedding/test-key": FAKE_KEY}),
                ceiling=fixed_ceiling(rig.allowed_tools), http_client=client, fence=fence, clock=rig.clock,
                authority=authority, catalog={"knowledge": module.__name__ + ":descriptor"}, client_root=EXAMPLE,
                act_requirements=act_requirements())
            reference = await made.register(rig.agent)
            await made.assemble(reference)
            async def root(uow, principal, now, *, mode="work"):
                scope, _ = await FixedRootScope(rig.allowed_tools, rig.limits, rig.deadline)(uow, principal, now, mode=mode)
                revision = await current_revision(uow)
                return scope, revision.revision if revision is not None else 0
            runtime = Runtime(units=units, spec_ref=reference, core_release=CORE_RELEASE, root_scope=root,
                reject_pending=rig.rejector, currency="USD", emit=rig.emit, clock=rig.clock, assembler=made,
                budget=budget, deltas=rig.deltas, agent_check=made.check, polling_tools=made.polling_tools,
                run_end=made.end_run, approval_binding=made.approval_binding,
                _close_refused=PendingActions().close_refused, _render_attachments=made._render_attachments)
            run_id = await runtime.start(rig.principal(), rig.session_id, "Index selected help", "knowledge-request", mode="work")
            scope = TenantScope(client_id=rig.client_id, tenant_id="t1")
            await store.create_index(run_id, scope=scope, model_id="embed-test", dimensions=768)
            urls = ["https://public.example/chosen"]
            selection = await service.select_pages(rig.principal(), run_id, run_id, urls)
            selected.update(index=run_id, selection=selection, urls=urls)
            worker = Worker(runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.05, drain_s=0)
            worker.start()
            try:
                async def ended():
                    while True:
                        result = await runtime.result(run_id, rig.principal())
                        if result.status.value in {"completed", "failed", "limit_reached", "cancelled", "needs_reconciliation"} and not worker.running:
                            return result
                        await asyncio.sleep(.02)
                result = await asyncio.wait_for(ended(), 15)
            finally:
                await worker.stop()
            assert result.status is RunStatus.COMPLETED and result.output == "Knowledge indexed", (rig.emit.drafts[-4:],
                await store.job(selection, scope=scope, owner_subject_id="u1", run_id=run_id))
        job = await store.job(selection, scope=scope, owner_subject_id="u1", run_id=run_id)
        async with engine.connect() as conn:
            [operation] = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()
            chunks = (await conn.execute(select(chunk_rows).where(chunk_rows.c.index_name == run_id))).mappings().all()
            attempts = (await conn.execute(select(tables.reservations).where(tables.reservations.c.run_id == run_id,
                tables.reservations.c.role == "embedding"))).mappings().all()
        assert operation["tool"] == "ingest_pages" and operation["status"] == "succeeded"
        assert operation["effect"] == "write_unsafe" and operation["resource_key"] == "knowledge:index:" + run_id
        assert operation["args"] == selected
        assert job["state"] == "complete" and job["pages_skipped"] == []
        assert (job["pages_read"], job["chunks"], job["tokens"], job["cost"]["amount"]) == (1, 1, 7, 14)
        assert len(chunks) == len(attempts) == len(sent) == 1
        assert job["attempt_ids"] == sent == [attempts[0]["attempt_id"]]
        assert attempts[0]["actual"] == 14 and attempts[0]["status"] == "settled"
        assert len(rig.census.requests) == 2 and pages.read == ["https://public.example/robots.txt", *urls]
        return run_id, selection
    run_id, selection = gateway_db.run(scenario)
    returns = [part for message in rig.stored(run_id) for part in message.parts if isinstance(part, ToolReturnPart)]
    [presented] = [part for part in returns if part.tool_name == "ingest_pages"]
    assert '<untrusted_tool_result source="ingest_pages">' in str(json.loads(rig.census.requests[-1].body))
    assert selection in str(presented.content) and '"chunks": 1' in str(presented.content)
    assert "attempt_ids" not in str(presented.content) and "selection" not in str(presented.content)


@pytest.mark.postgres
@pytest.mark.parametrize("tool", ["ingest_pages", "ingest_document", "remove_source"])
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("dimension_selection", [False, True])
def test_knowledge_exact_native_fixture_loses_ack_after_commit_without_replay(
        gateway_db, monkeypatch, tool, cancel, dimension_selection):
    assert importlib.util.find_spec("agentogami.testing.knowledge_lost_response") is not None, (
        "04.85 needs genuine async-native lost-response certification for both ingestion writes")
    from pathlib import Path
    from uuid import uuid4
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "compose"))
    from compose_harness import DictSecrets, EXAMPLE, fixed_ceiling
    from test_embedding_role import embedding_composition
    from test_capability_assembly import _catalog, _spec
    from agentogami.capabilities.knowledge.descriptor import KnowledgeDescriptor
    from agentogami.contracts import AgentSpec, Principal
    from agentogami.hosts.client import ClientFiles
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import Composer, DeploySpec
    from agentogami.testing.census.models import CensusTransport
    from agentogami.testing.conformance.composition import ClientComposition
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    async def assemble(engine):
        units = SqlUnitOfWorkFactory(engine)
        principal = Principal(client_id="knowledge-" + uuid4().hex, tenant_id="t1", subject_id="u1", kind="user", scopes=set())
        service = host_api().KnowledgeIngestion(KnowledgeStore(engine), units=units, fetcher=Pages(),
            fence=fence_check, authority=ClientAuthority(principal), currency="USD")
        descriptor = KnowledgeDescriptor(service=service, discovery=None)
        raw = _spec("knowledge").model_dump(mode="json")
        raw["profile"] = "act"
        raw["audience"] = "internal"  # Only internal agents ingest
        raw["models"]["embedding"] = {"model": "embedding-test:embed-test", "max_output_tokens": 1}
        spec = AgentSpec.model_validate(raw)
        _, deployment = embedding_composition()
        deployment["providers"]["embedding-test"]["models"]["embed-test"]["embedding_dimensions_supported"] = dimension_selection
        deploy = DeploySpec.model_validate(deployment)
        census = CensusTransport("anthropic", [])
        async with httpx.AsyncClient(transport=census) as client:
            secrets = DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY, "embedding/test-key": FAKE_KEY})
            made = Composer(client_id=principal.client_id, deploy=deploy, units=units,
                budget=make_budget(RecordingEmit()), secrets=secrets,
                ceiling=fixed_ceiling({"ingest_pages", "ingest_document", "remove_source"}), http_client=client,
                fence=fence_check, authority=ClientAuthority(principal), catalog=_catalog(monkeypatch, knowledge=descriptor),
                client_root=EXAMPLE, act_requirements=act_requirements())
            ref = await made.register(spec)
            agent = await made.assemble(ref)
            declarations, owners = made._assembled_tools(ref, engine=agent.engine)
            return ClientComposition(ClientFiles(EXAMPLE, "dev", spec, deploy), declarations, owners,
                made, ref, agent, census, secrets)
    composition = gateway_db.run(assemble)
    fixtures = registered_fixtures(composition)
    assert {item.spec.name for item in fixtures} == {"ingest_pages", "ingest_document", "remove_source"}
    fixture = next(item for item in fixtures if item.spec.name == tool)
    service, embedder = fixture.service, fixture.embedder
    assert embedder._dimensions_supported is dimension_selection
    assert embedder._dimensions == (1536 if dimension_selection else None)
    original = (service.store, service.units, service.fence, service.authority, service.fetcher,
        service.artifacts, service.registry, embedder._units, embedder._budget, embedder._http_client)
    proof = lost_response(composition, gateway_db.schema, fixture, cancel=cancel)
    assert checked_evidence(proof)
    assert (proof.status, proof.result_status, proof.calls, proof.effects, proof.cancelled) == (
        "unknown", "needs_reconciliation", ("send",), 1, cancel)
    assert len(proof.attempt_ids) == 1
    restored = (service.store, service.units, service.fence, service.authority, service.fetcher,
        service.artifacts, service.registry, embedder._units, embedder._budget, embedder._http_client)
    assert all(before is after for before, after in zip(original, restored)), "fixture leaked runtime constructor ports"


@pytest.mark.postgres
def test_knowledge_ingestion_fixture_uses_canonical_head(gateway_db):
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text
    # The packaged revision graph names the head; a copied literal goes stale with every new migration.
    config = Config()
    config.set_main_option("script_location", "agentogami.kernel.state:migrations")
    head = ScriptDirectory.from_config(config).get_current_head()
    async def scenario(engine):
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == head
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["partial", "provider-error", "exhausted", "changed-scope", "wrong-model", "cancelled",
    "renderer-unknown", "renderer-cancelled", "renderer-cleanup-remove", "renderer-cleanup-timeout",
    "renderer-cleanup-wait", "renderer-cleanup-close", "renderer-cleanup-cancel",
    "renderer-cleanup-unknown", "renderer-cleanup-cancel-error", "renderer-cleanup-prior-cancel"])
def test_ingest_result_recorded_and_reingest_noop(gateway_db, mode, monkeypatch):
    api = host_api()
    run = gateway_db.seed_run(spend=0 if mode == "exhausted" else 10_000_000)
    async def read_run(uow):
        return await uow.runs.get(run.run_id)
    actual = gateway_db.in_uow(read_run, run.scope)
    deps = run_deps(run).model_copy(update={"identity": run.identity, "scope": actual.scope})
    scope = TenantScope(client_id="c1", tenant_id="t1")
    pages, sent = Pages(), []

    async def scenario(engine):
        store = KnowledgeStore(engine)
        index = run.run_id
        await store.create_index(index, scope=scope, model_id="embed-test", dimensions=768)
        units = SqlUnitOfWorkFactory(engine)
        async def answer(request):
            sent.append(json.loads(request.content))
            async with engine.connect() as conn:
                checkpoint = (await conn.execute(select(ingest_results.c.attempt_ids).where(
                    ingest_results.c.job_id == selection))).scalar_one()
            assert request.headers["x-agentogami-attempt-id"] in checkpoint, "job must retain the attempt before provider I/O"
            if mode == "provider-error":
                return httpx.Response(503, json={"error": {"message": FAKE_KEY}})
            if mode == "cancelled":
                raise asyncio.CancelledError()
            if mode == "changed-scope":
                from sqlalchemy import update
                from agentogami.kernel.state.tables import runs
                async with engine.begin() as conn:
                    await conn.execute(update(runs).where(runs.c.run_id == run.run_id).values(
                        scope={**deps.scope.model_dump(mode="json"), "allowed_tools": []}))
            return httpx.Response(200, json={"object": "list", "model": "replacement" if mode == "wrong-model" else "embed-test", "data": [
                {"object": "embedding", "index": n, "embedding": [0.1] * 768}
                for n in range(len(sent[-1]["input"]))], "usage": {"prompt_tokens": 7, "total_tokens": 7}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            embedder = build_embedder(ProviderModel(wire="openai", base_url="https://embedding.test/v1",
                model_name="embed-test", api_key=Secret(FAKE_KEY), max_output_tokens=1, window=8192),
                budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0),
                http_client=client, dimensions=768)
            service = api.KnowledgeIngestion(store, units=units, fetcher=pages, fence=fence_check,
                authority=ClientAuthority(deps.identity.principal), currency="USD")
            urls = ["https://public.example/page", "https://public.example/fail", "https://public.example/script"]
            if mode.startswith("renderer-cleanup-"):
                urls.append("https://public.example/later")
            selection = await service.select_pages(deps.identity.principal, deps.identity.run_id, index, urls)
            if mode.startswith("renderer-"):
                from agentogami.adapters.renderer_policy import RenderOutcomeUnknown, RenderCancelledUnknown
                class FixedRendererTransport:
                    def bind(self, *, documents, current, stop, job_id, owner_id, generation):
                        assert documents == tuple(urls) and job_id == selection
                        assert len(owner_id) == 64 and generation == deps.identity.generation
                        self.current = current
                        return self
                    async def render(self, url, *, before_request):
                        assert url == urls[2]
                        await self.current()
                        before_request(url)
                        raise (RenderCancelledUnknown() if mode == "renderer-cancelled" else RenderOutcomeUnknown())
                service._renderer_factory = FixedRendererTransport()
            if mode.startswith("renderer-cleanup-"):
                # Exercise _BoundRenderer's actual finally, not direct uncertainty injection.
                import io
                import subprocess
                import threading
                from types import SimpleNamespace
                from agentogami.adapters import renderer as renderer_api
                from agentogami.adapters.renderer_egress import RendererEgress
                loop, task = asyncio.get_running_loop(), asyncio.current_task()
                cleaned = []
                class Session:
                    def __init__(self, name):
                        self.mount = f"type=volume,src={name}-egress,dst=/egress,readonly"
                        self.stopped = threading.Event()
                    def alive(self):
                        return True
                    def revoke(self):
                        self.stopped.set()
                    def close(self):
                        cleaned.append("session")
                        if mode == "renderer-cleanup-close":
                            raise subprocess.TimeoutExpired("broker wait", 10)
                def start(egress, name, policy):
                    return Session(name)
                def remove(docker, name):
                    cleaned.append("worker")
                    if mode in ("renderer-cleanup-cancel", "renderer-cleanup-cancel-error"):
                        cancelled = threading.Event()
                        def cancel():
                            task.cancel()
                            cancelled.set()
                        loop.call_soon_threadsafe(cancel)
                        assert cancelled.wait(1), "cancel before retained cleanup returns"
                    if mode in ("renderer-cleanup-remove", "renderer-cleanup-unknown", "renderer-cleanup-cancel-error",
                            "renderer-cleanup-prior-cancel"):
                        raise RuntimeError("synthetic Docker removal failed")
                    if mode == "renderer-cleanup-timeout":
                        raise subprocess.TimeoutExpired("docker rm", 15)
                class Input(io.BytesIO):
                    def flush(self):
                        if mode == "renderer-cleanup-prior-cancel":
                            raise asyncio.CancelledError()
                class Process:
                    def __init__(self, *args, **kwargs):
                        self.stdin = Input()
                        output = {"url": urls[2], "html": "<p>Rendered page</p>"}
                        self.stdout = io.BytesIO(b"invalid\n" if mode == "renderer-cleanup-unknown"
                            else (json.dumps(output)+"\n").encode())
                    def wait(self, timeout):
                        cleaned.append("wait")
                        if mode == "renderer-cleanup-wait":
                            raise subprocess.TimeoutExpired("worker wait", timeout)
                        return 0
                monkeypatch.setattr(RendererEgress, "start", start)
                monkeypatch.setattr(renderer_api, "_remove_container", remove)
                monkeypatch.setattr(renderer_api, "subprocess", SimpleNamespace(Popen=Process,
                    PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL))
                monkeypatch.setattr(renderer_api.DockerRenderer, "_check_configuration", lambda self: None)
                service._renderer_factory = renderer_api.DockerRenderer(image="sha256:"+"1"*64,
                    egress=RendererEgress(image="sha256:"+"2"*64))
            jobs = []
            class JobEmbedding:
                async def embed(self, ignored):
                    jobs.append(await service.ingest_pages(index, urls, selection=selection,
                        deps=deps, embedder=embedder))
                    return []
            if mode in ("cancelled", "exhausted", "changed-scope") or mode.startswith("renderer-"):
                from agentogami.contracts import GuardViolation, LimitReached
                from agentogami.adapters.renderer_policy import RenderOutcomeUnknown, RenderCancelledUnknown
                error_type = {"cancelled": asyncio.CancelledError, "exhausted": LimitReached, "changed-scope": GuardViolation,
                    "renderer-unknown": RenderOutcomeUnknown, "renderer-cancelled": RenderCancelledUnknown}.get(mode,
                        RenderCancelledUnknown if mode in ("renderer-cleanup-cancel", "renderer-cleanup-cancel-error",
                            "renderer-cleanup-prior-cancel")
                        else RenderOutcomeUnknown)
                with pytest.raises(error_type):
                    await guarded_embedding(gateway("openai", [], units), run, JobEmbedding(), ["start"], deps=deps, as_tool=True)
                result = {"job_id": selection}
                if not mode.startswith("renderer-"):
                    assert pages.read == ["https://public.example/robots.txt", urls[0]], "kernel stops must prevent subsequent fetches"
            else:
                await guarded_embedding(gateway("openai", [], units), run, JobEmbedding(), ["start"], deps=deps, as_tool=True)
                [result] = jobs
            async with engine.connect() as conn:
                row = (await conn.execute(select(ingest_results).where(ingest_results.c.job_id == selection))).mappings().one()
                persisted = (await conn.execute(select(chunk_rows).where(chunk_rows.c.index_name == index))).mappings().all()
            assert row["job_id"] == result["job_id"]
            assert len(row["pages_skipped"]) >= 2
            assert row["state"] == ("unresolved" if mode.startswith("renderer-") else "partial" if mode == "partial" else "failed")
            if mode == "partial":
                assert (row["pages_read"], row["chunks"], row["tokens"], row["cost"]["amount"]) == (1, 1, 7, 14)
                assert persisted[0]["text"].startswith("Manual\nChunk 1 of 1\n\n")
                again = await service.select_pages(deps.identity.principal, run.run_id, index, [urls[0]])
                class Reingest:
                    async def embed(self, ignored):
                        jobs.append(await service.ingest_pages(index, [urls[0]], selection=again, deps=deps, embedder=embedder))
                        return []
                await guarded_embedding(gateway("openai", [], units), run, Reingest(), ["start"], deps=deps, as_tool=True)
                assert jobs[-1]["pages_skipped"] == [{"source": urls[0], "reason": "unchanged"}]
                assert len(sent) == 1
                assert jobs[-1]["cost"]["amount"] == 0  # no new provider request
                assert jobs[-1]["pages_read"] == 1, "unchanged pages were still fetched and read"
            elif mode.startswith("renderer-"):
                assert len(persisted) == 1
                assert (row["pages_read"], row["chunks"], row["tokens"], row["cost"]["amount"]) == (1, 1, 7, 14)
                if mode.startswith("renderer-cleanup-"):
                    assert cleaned == ["worker", "wait", "session"]
                    assert urls[3] not in pages.read, "uncertain teardown must stop later pages"
            else:
                assert persisted == []
                assert row["cost"]["amount"] == (14 if mode in ("changed-scope", "wrong-model") else None if mode in ("provider-error", "cancelled") else 0)
                assert row["tokens"] == (7 if mode in ("changed-scope", "wrong-model") else 0)
            before = list(pages.read)
            sent_before = len(sent)
            replay = await service.ingest_pages(index, urls, selection=selection, deps=deps, embedder=embedder)
            assert replay["job_id"] == selection and pages.read == before
            assert len(sent) == sent_before, "claimed replay is read-only"
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("case", ["text", "binary", "foreign", "oversize"])
def test_knowledge_document_job_uses_owned_original_artifact_and_checks_size_before_open(gateway_db, tmp_path, case):
    api = host_api()
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.kernel.dispatch.attachments import AttachmentService
    from agentogami.kernel.dispatch.registry import ToolRegistry
    from agentogami.kernel.state.repositories import artifact_names
    from agentogami.kernel.dispatch.attachment_conversion import MAX_INPUT_BYTES
    run = gateway_db.seed_run()
    other = gateway_db.seed_run(subject_id="other") if case == "foreign" else run
    async def read(uow):
        return await uow.runs.get(run.run_id)
    actual = gateway_db.in_uow(read, run.scope)
    deps = run_deps(run).model_copy(update={"identity": run.identity, "scope": actual.scope})
    sent, opened = [], []
    async def scenario(engine):
        units, store = SqlUnitOfWorkFactory(engine), KnowledgeStore(engine)
        scope = TenantScope(client_id="c1", tenant_id="t1")
        await store.create_index(run.run_id, scope=scope, model_id="embed-test", dimensions=768)
        class CountingStore(FilesystemArtifactStore):
            async def open(self, ref):
                opened.append(ref.name)
                return await super().open(ref)
        blobs = CountingStore(tmp_path, client_id="c1", referenced=artifact_names(units, "c1"))
        attachment = await AttachmentService(units=units, store=blobs).ingest(other.identity.principal, other.session_id,
            b"harmless preview\0binary bytes" if case == "binary" else b"Knowledge source words", "manual.txt")
        if case == "oversize":
            from sqlalchemy import update
            from agentogami.kernel.state.tables import artifacts
            async with engine.begin() as conn:
                await conn.execute(update(artifacts).where(artifacts.c.artifact_id == attachment.artifact_ref).values(size=MAX_INPUT_BYTES + 1))
        service = api.KnowledgeIngestion(store, units=units, fetcher=Pages(), fence=fence_check,
            authority=ClientAuthority(deps.identity.principal), currency="USD", artifacts=blobs, registry=ToolRegistry())
        selection = await service.select_document(deps.identity.principal, run.run_id, run.run_id, attachment.artifact_ref)
        def answer(request):
            sent.append(request)
            return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                {"object": "embedding", "index": 0, "embedding": [0.1] * 768}], "usage": {"prompt_tokens": 7, "total_tokens": 7}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            embedder = build_embedder(ProviderModel(wire="openai", base_url="https://embedding.test/v1", model_name="embed-test",
                api_key=Secret(FAKE_KEY), max_output_tokens=1), budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0), http_client=client, dimensions=768)
            result = []
            class DocumentJob:
                async def embed(self, ignored):
                    result.append(await service.ingest_document(run.run_id, attachment.artifact_ref,
                        selection=selection, deps=deps, embedder=embedder))
                    return []
            await guarded_embedding(gateway("openai", [], units), run, DocumentJob(), ["start"], deps=deps, as_tool=True)
        [row] = result
        async with engine.connect() as conn:
            saved = (await conn.execute(select(sources.c.source).where(sources.c.index_name == run.run_id))).scalars().all()
        if case == "text":
            assert row["state"] == "complete" and row["cost"]["amount"] == 14
            assert saved == ["manual.txt"] and len(sent) == 1
        else:
            assert row["state"] == "failed" and row["cost"]["amount"] == 0
            assert saved == [] and sent == []
            if case in ("foreign", "oversize"):
                assert opened == [], "unowned or oversized artifact bytes must never be opened"
    gateway_db.run(scenario)
