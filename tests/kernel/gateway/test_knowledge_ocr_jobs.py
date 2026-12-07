"""A PDF with broken Persian pages gets an OCR job at ingest, and the worker replaces only those pages' text, through the real
ingest service, the real store and Postgres. Offline: the OCR service is a local stub (an httpx MockTransport that answers the
service's API), the embedding wire a MockTransport behind the real `OperatorEmbedder` and `OperatorAttempts` (the operator path,
hosts/knowledge_load.py's). No paid or live call.

Attack-style: the job's source replaced or removed while OCR runs is never overwritten; a job naming another workspace writes
nothing; another client's job is never claimed; the service down retries then fails with the text layer kept; Markdown gets no job;
the same file uploaded again keeps the OCR'd text and costs nothing."""
from __future__ import annotations

import asyncio
import io
import json
import random

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import delete, select, text, update

from test_knowledge_internal_columns import SCOPE, deps_of, document_rig, gateway_db  # noqa: F401

from agentogami.capabilities.knowledge.ocr_gate import fa_quality, fa_words
from agentogami.capabilities.knowledge.store import KnowledgeChunk, chunk_rows, ocr_jobs, sources
from agentogami.capabilities.knowledge.text_normal import chunk_id
from agentogami.contracts import Cost, Principal, PrincipalKind, TenantScope
from agentogami.hosts.knowledge_ocr import STEP, KnowledgeOcr, OcrClient, _Routed
from agentogami.kernel.budget import PeriodAllowances
from agentogami.kernel.budget.operator import OperatorAttempts
from agentogami.kernel.gateway.embeddings import EmbeddingVector, OperatorEmbedder
from agentogami.kernel.gateway.pricing import Prices
from agentogami.kernel.state import SqlUnitOfWorkFactory

LETTERS = "ابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهی"
CODES = {letter: chr(0x41 + n) if n < 26 else chr(0x61 + n - 26) for n, letter in enumerate(LETTERS)}
GOOD = sorted(word for word in fa_words() if 3 <= len(word) <= 6 and set(word) <= set(LETTERS))[:400]
_random = random.Random(526)
GARBAGE = []
while len(GARBAGE) < 300:
    word = "".join(_random.choice("ثژظغضذص") for _ in range(4))
    if word not in fa_words():
        GARBAGE.append(word)
ENGLISH = [f"Sentence {n} of the annual report states the figure for item {n} plainly." for n in range(30)]


def persian_lines(words, per_line=8):
    return [" ".join(words[start:start + per_line]) for start in range(0, len(words), per_line)]


def pdf_of(pages):
    """A PDF whose pages hold the given lines. A Persian line is drawn with a font whose ToUnicode map gives our letters, in visual
    order (reversed), so pypdf, which reverses right-to-left text, reads it back in logical order, as real Persian PDFs do."""
    writer = PdfWriter()
    cmap = ("/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /OCRTest def 1 begincodespacerange <00> <FF> "
            f"endcodespacerange\n{len(CODES) + 1} beginbfchar\n<20> <0020>\n"
            + "\n".join(f"<{ord(code):02X}> <{ord(letter):04X}>" for letter, code in CODES.items())
            + "\nendbfchar\nendcmap CMapName currentdict /CMap defineresource pop end end")
    unicode_map = DecodedStreamObject()
    unicode_map.set_data(cmap.encode())

    def font(with_map):
        found = {NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                 NameObject("/BaseFont"): NameObject("/Helvetica")}
        if with_map:
            found[NameObject("/ToUnicode")] = writer._add_object(unicode_map)
        return writer._add_object(DictionaryObject(found))
    latin, persian = font(False), font(True)
    for lines in pages:
        page = writer.add_blank_page(width=600, height=800)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject(
            {NameObject("/F1"): latin, NameObject("/F2"): persian})})
        drawn = []
        for line in lines:
            if any(letter in CODES for letter in line):
                drawn.append("/F2 9 Tf (" + "".join(CODES.get(char, " ") for char in reversed(line)) + ") Tj T*")
            else:
                drawn.append(f"/F1 9 Tf ({line}) Tj T*")
        stream = DecodedStreamObject()
        stream.set_data(("BT 11 TL 20 780 Td " + " ".join(drawn) + " ET").encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


PAGES = [["Annual report", *ENGLISH],                                  # 1: English, never gated
         persian_lines(GARBAGE[:80]),                                  # 2: broken Persian: gated, OCR is better, kept
         persian_lines(GARBAGE[80:160]),                               # 3: broken Persian: gated, OCR no better, not kept
         persian_lines(GOOD[:120])]                                    # 4: good Persian: never gated
PDF = pdf_of(PAGES)
OCR_TEXT = "\n".join(persian_lines(GOOD[200:280]))                     # what the stub reads on page 2
NO_BETTER = "\n".join(persian_lines(GARBAGE[200:280]))                 # ... and on page 3
RESCUED = "\n".join(persian_lines(GOOD[300:380]))                     # page 3 read again with fas+eng, when the stub rescues it


class Ocr:
    """The OCR service's API (deploy/ocr/server.py) as a local stub: records every request; `down` refuses the connection."""

    def __init__(self, during=None, rescue=False, status=None):
        self.calls, self.down, self.during, self.rescue, self.status = [], False, during, rescue, status or {}

    async def __call__(self, request):
        page, lang = int(request.url.params["page"]), request.url.params["lang"]
        assert request.url.path == "/ocr" and request.headers["content-type"] == "application/pdf"
        self.calls.append((page, lang, request.content == PDF))
        if self.during is not None:
            await self.during(page)
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if page in self.status:
            return httpx.Response(self.status[page], json={"error": "x"})
        text = OCR_TEXT if page == 2 else RESCUED if self.rescue and lang == "fas+eng" else NO_BETTER
        return httpx.Response(200, json={"page": page, "lang": lang, "text": text + "\f",
                                         "seconds": 0.1})


def operator_embedders(engine, sent):
    """The production embedder shape (`deploy_embedders`' `_Routed` over `OperatorEmbedder` under `OperatorAttempts`), its wire a
    MockTransport that records every body."""
    def answer(request):
        body = json.loads(request.content)
        sent.append(body)
        return httpx.Response(200, json={"object": "list", "model": body["model"], "data": [
            {"object": "embedding", "index": n, "embedding": [0.2] * 768} for n in range(len(body["input"]))],
            "usage": {"prompt_tokens": 9, "total_tokens": 9}})

    async def make(tenant_id, model_id, dimensions):
        operator = Principal(client_id="c1", tenant_id=tenant_id, subject_id="ocr", kind=PrincipalKind.SERVICE, scopes=frozenset())
        ledger = OperatorAttempts(SqlUnitOfWorkFactory(engine), operator, step=STEP, limit=Cost(amount=5_000_000, currency="USD"),
                                  allowances=PeriodAllowances(deployment_day=None, principal_day=None))
        wire = OperatorEmbedder("https://embedding.test/v1", "sk-test-not-a-key", model_id, ledger=ledger,
                                prices=Prices(currency="USD", input=20_000, output=0, cache_read=0, cache_write=0),
                                http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        return _Routed(wire, model_id, None)
    return make


async def ocr_rig(engine, *args, **kwargs):
    """`document_rig` on a schema where no other test's job waits (the module shares one schema, and the claim takes the oldest)."""
    async with engine.begin() as conn:
        await conn.execute(delete(ocr_jobs))
    return await document_rig(engine, *args, **kwargs)


def worker_of(rig, engine, ocr, sent, embedders=None, **settings):
    return KnowledgeOcr(store=rig.store, artifacts=rig.service.artifacts, client_id="c1",
                        embedders=embedders or operator_embedders(engine, sent),
                        ocr=OcrClient("http://ocr.internal:8090", transport=httpx.MockTransport(ocr)), **settings)


async def state(rig):
    async with rig.store.engine.connect() as conn:
        jobs = [dict(row) for row in (await conn.execute(select(ocr_jobs).where(ocr_jobs.c.index_name == rig.index))).mappings()]
        chunks = [dict(row) for row in (await conn.execute(select(chunk_rows).where(chunk_rows.c.index_name == rig.index)
                                                           .order_by(chunk_rows.c.source_id, chunk_rows.c.position))).mappings()]
        found = [dict(row) for row in (await conn.execute(select(sources).where(sources.c.index_name == rig.index))).mappings()]
    return jobs, chunks, found


def text_of(chunks):
    return "\n".join(chunk["text"] for chunk in chunks)


@pytest.mark.postgres
def test_an_ingest_makes_a_pending_job_and_the_worker_replaces_only_the_better_pages(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        row = await rig.ingest()
        assert row["state"] == "complete" and len(rig.sent) == 1
        [job], before_chunks, [source] = await state(rig)
        assert (job["state"], job["reason"], job["attempts"]) == ("pending", "ocr-off", 0), "recorded even while OCR is off"
        assert [(p["page"], p["lang"]) for p in job["pages"]] == [(2, "fas"), (3, "fas")], "the English and good pages are not gated"
        assert job["content_sha256"] == source["content_sha256"] and job["document"]["name"] == "paper.pdf"
        assert job["document"]["blob"]["sha256"] and job["workspace_id"] == source["workspace_id"]
        assert OCR_TEXT.split()[0] not in text_of(before_chunks)

        ocr, sent = Ocr(), []
        outcome = await worker_of(rig, engine, ocr, sent).run_once()
        assert outcome == {"source_id": source["source_id"], "state": "done", "reason": None}
        assert ocr.calls == [(2, "fas", True), (3, "fas", True), (3, "fas+eng", True)], (
            "worst first, the original bytes, the layer's language; a page not kept is read once more with fas+eng")
        [job], chunks, [after] = await state(rig)
        assert job["state"] == "done" and job["result"]["pages"] == [2] and job["result"]["chunks"] == len(chunks)
        assert {e["page"]: e["kept"] for e in job["result"]["per_page"]} == {2: True, 3: False}
        # the text: page 2 is OCR's, page 3 keeps its layer, pages 1 and 4 are untouched
        body = text_of(chunks)
        assert all(word in body for word in OCR_TEXT.split()[:20]) and GARBAGE[0] not in body
        assert GARBAGE[80] in body and ENGLISH[5] in body and GOOD[10] in body
        assert "\f" not in body
        # the content hash and the citation name never change; the ids are the source's, under its current form
        assert after["content_sha256"] == source["content_sha256"] and after["source"] == "paper.pdf"
        assert [c["chunk_id"] for c in chunks] == [chunk_id(source["source_id"], source["content_sha256"], n, 2)
                                                   for n in range(1, len(chunks) + 1)]
        assert all(c["lexical"] is not None and c["page_from"] is not None for c in chunks), "keyword terms and pages rebuilt"
        assert after["anatomy"]["ocr"]["pages"] == [2] and after["anatomy"]["pages"] == 4
        per_page = {e["page"]: e for e in after["anatomy"]["ocr"]["per_page"]}
        assert per_page[2]["before"] < 0.2 and per_page[2]["after"] == 1.0
        # re-embedded through the operator path, with the index's own model, every chunk once
        assert [body["model"] for body in sent] == ["embed-test"] and len(sent[0]["input"]) == len(chunks)
        async with engine.connect() as conn:
            reservations = (await conn.execute(text(
                "SELECT run_id, role, model, status FROM reservations WHERE run_id LIKE 'operator:knowledge-ocr:%'"))).all()
        assert [(r.role, r.model, r.status) for r in reservations] == [("embedding", "embed-test", "settled")]
        # a search finds the new words
        assert any(GOOD[200] in passage.text for passage in await rig.search(GOOD[200]))
        # the same file again: unchanged, nothing embedded, the OCR'd text stays
        again = await rig.ingest()
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == 1
        assert (await state(rig))[1] == chunks
        assert await worker_of(rig, engine, Ocr(), []).run_once() is None, "a done job is never claimed again"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_card_says_improving_only_while_ocr_is_on_then_which_pages_ocr_read(gateway_db, tmp_path):
    from agentogami.capabilities.retrieval.render_structure import render_card
    from agentogami.capabilities.knowledge.store import PgvectorRetriever
    from test_knowledge_internal_columns import Query
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        rig.service.ocr_enabled = True
        await rig.ingest()
        retriever = PgvectorRetriever(rig.store, index=rig.index, embedder=Query(), floor=0)
        [card] = (await retriever.catalog(scope=SCOPE, offset=0)).cards
        assert card.anatomy["ocr"] == {"state": "pending", "pages": []}
        assert "Improving text" in render_card(card)
        await worker_of(rig, engine, Ocr(), []).run_once()
        [card] = (await retriever.catalog(scope=SCOPE, offset=0)).cards
        assert card.anatomy["ocr"] == {"state": "done", "pages": [2]}
        shown = render_card(card)
        assert "OCR used on pages 2" in shown and "Improving text" not in shown
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_card_never_says_improving_on_a_server_without_ocr(gateway_db, tmp_path):
    """Review I3: without AGENTOGAMI_OCR_URL nothing will ever improve the text; the card says so instead of promising it forever."""
    from agentogami.capabilities.retrieval.render_structure import render_card
    from agentogami.capabilities.knowledge.store import PgvectorRetriever
    from test_knowledge_internal_columns import Query
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()                                       # ocr_enabled is off by default: the job waits, reason ocr-off
        retriever = PgvectorRetriever(rig.store, index=rig.index, embedder=Query(), floor=0)
        [card] = (await retriever.catalog(scope=SCOPE, offset=0)).cards
        assert card.anatomy["ocr"] == {"state": "off", "pages": []}
        shown = render_card(card)
        assert "Improving text" not in shown and "may be incomplete" in shown
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_service_down_retries_then_fails_and_the_text_layer_is_kept(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        _, before, [source] = await state(rig)
        ocr, sent = Ocr(), []
        ocr.down = True
        worker = worker_of(rig, engine, ocr, sent, retry_after_s=0.0)
        outcomes = [await worker.run_once() for _ in range(3)]
        assert [o["state"] for o in outcomes] == ["pending", "pending", "failed"]
        assert {o["reason"] for o in outcomes} == {"ocr-unreachable"}
        [job], after, [same] = await state(rig)
        assert (job["state"], job["attempts"], job["reason"]) == ("failed", 3, "ocr-unreachable")
        assert after == before and same == source and sent == [], "the text layer stays; nothing was embedded"
        assert await worker.run_once() is None, "a failed job is not tried again"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_source_replaced_or_removed_while_ocr_runs_is_never_overwritten(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def replaced(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        [job], _, [source] = await state(rig)

        async def another_writer(page):   # a newer content lands while page 2 is being read
            if page == 2:
                await rig.store.replace_source(rig.index, source["source_id"], scope=SCOPE, kind="document", source="paper.pdf",
                    content_sha256="f" * 64, workspace_id=source["workspace_id"], chunks=[KnowledgeChunk(
                        "newer-1", "newer text", EmbeddingVector("embed-test", 768, (0.3,) * 768))])
        sent = []
        outcome = await worker_of(rig, engine, Ocr(during=another_writer), sent).run_once()
        assert outcome["state"] == "skipped" and outcome["reason"] == "source-changed"
        [job], chunks, [after] = await state(rig)
        assert after["content_sha256"] == "f" * 64 and [c["text"] for c in chunks] == ["newer text"], "the newer content stays"
        assert job["state"] == "skipped"
    gateway_db.run(replaced)

    run2 = gateway_db.seed_run()
    deps2 = deps_of(gateway_db, run2)

    async def removed(engine):
        rig = await ocr_rig(engine, run2, deps2, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        [job], _, [source] = await state(rig)

        async def remover(page):
            if page == 2:
                assert await rig.store.remove_source(rig.index, source["source_id"], scope=SCOPE,
                                                     workspace_id=source["workspace_id"]) >= 1
        ocr = Ocr(during=remover)
        outcome = await worker_of(rig, engine, ocr, []).run_once()
        assert outcome["state"] == "skipped" and [call[0] for call in ocr.calls] == [2], "it stops at the next page"
        assert await state(rig) == ([], [], []), "the job went with its source (ON DELETE CASCADE)"
    gateway_db.run(removed)


@pytest.mark.postgres
def test_a_new_upload_without_broken_pages_deletes_the_old_job_and_markdown_gets_none(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        assert len((await state(rig))[0]) == 1
        clean = await rig.upload(pdf_of([["Annual report", *ENGLISH]]), "clean.pdf")
        row = await rig.ingest(artifact=clean, replaces="paper.pdf")
        assert row["state"] == "complete"
        assert (await state(rig))[0] == [], "the replaced content's job is gone"
        notes = await rig.upload(("# Notes\n\n" + "\n".join(persian_lines(GARBAGE[:80]))).encode(), "notes.md")
        await rig.ingest(artifact=notes)
        jobs, _, found = await state(rig)
        assert jobs == [] and len(found) == 2, "Markdown, however broken its Persian, is never OCR'd"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_an_identical_re_upload_of_a_document_ingested_before_ocr_gets_its_job_once_and_embeds_nothing(gateway_db, tmp_path):
    """Gap 1 of Issue #80: the skip of an unchanged document came before the OCR job, so a PDF ingested before OCR went live could
    never get one through Studio. The same file again, with no job and pages failing the word check, now records the job (and
    nothing else: no embedding, no chunk rewritten); a source that has a job in any state, or no failing page, is untouched."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        async with engine.begin() as conn:   # the state of a source ingested before the OCR gate existed: no job row
            await conn.execute(delete(ocr_jobs).where(ocr_jobs.c.index_name == rig.index))
        _, chunks_before, [source_before] = await state(rig)
        sent_before = len(rig.sent)

        again = await rig.ingest()
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}], "still reported as unchanged"
        [job], chunks, [source] = await state(rig)
        assert (job["state"], job["attempts"], job["content_sha256"]) == ("pending", 0, source["content_sha256"])
        assert [(p["page"], p["lang"]) for p in job["pages"]] == [(2, "fas"), (3, "fas")]
        assert job["document"]["name"] == "paper.pdf" and job["document"]["blob"]["sha256"]
        assert job["workspace_id"] == source["workspace_id"]
        assert len(rig.sent) == sent_before and chunks == chunks_before and source == source_before, "nothing embedded or rewritten"

        # a third upload creates no second job and does not touch the first (a pending job keeps its row as it is)
        await rig.ingest()
        [same], _, _ = await state(rig)
        assert same == job and len(rig.sent) == sent_before

        # the worker takes it and finishes; the same file once more neither queues it again nor undoes the OCR'd text
        outcome = await worker_of(rig, engine, Ocr(), []).run_once()
        assert outcome["state"] == "done"
        [done], ocr_chunks, _ = await state(rig)
        await rig.ingest()
        [still], after_chunks, _ = await state(rig)
        assert still == done and still["state"] == "done" and after_chunks == ocr_chunks
        assert await worker_of(rig, engine, Ocr(), []).run_once() is None

        # the failed job's restart on a deliberate re-upload is the next test's; here only that a done job is never touched
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_re_upload_job_refuses_a_wrong_hash_workspace_kind_tenant_or_missing_source_and_a_cancelled_run(gateway_db, tmp_path, monkeypatch):
    """Issue #80 review: `add_missing_ocr_job` writes only for a source that holds exactly this content, as a document, in this
    workspace and tenant, and the skip path's own write runs under the run's guards. Each predicate is attacked on its own."""
    from agentogami.contracts import GuardViolation, TenantScope
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        [source] = await rig.source_rows()
        async with engine.begin() as conn:
            await conn.execute(delete(ocr_jobs).where(ocr_jobs.c.index_name == rig.index))
        pages = [{"page": 2, "lang": "fas", "quality": 0.0, "words": 80}]
        document = {"name": "paper.pdf", "format": "pdf", "blob": {"name": "b", "sha256": "0" * 64, "size": 1}}
        sid, digest, workspace = source["source_id"], source["content_sha256"], source["workspace_id"]
        scope = TenantScope(client_id="c1", tenant_id="t1")

        async def add(**over):
            args = dict(scope=scope, workspace_id=workspace, content_sha256=digest, document=document, pages=pages)
            index, source_id = over.pop("index", rig.index), over.pop("source_id", sid)
            return await rig.store.add_missing_ocr_job(index, source_id, **{**args, **over})

        async def jobs():
            return (await state(rig))[0]
        assert await add(content_sha256="f" * 64) is False, "another content's hash"
        assert await add(workspace_id="another-workspace") is False and await add(workspace_id=None if workspace else "w") is False
        assert await add(scope=TenantScope(client_id="c1", tenant_id="t2")) is False, "another tenant's scope"
        assert await add(source_id="e" * 64) is False and await add(index="no-such-index") is False, "a source that is not there"
        assert await add(pages=[]) is False, "no failing page, no job"
        assert await jobs() == []
        async with engine.begin() as conn:
            await conn.execute(delete(ocr_jobs).where(ocr_jobs.c.index_name == rig.index))
            await conn.execute(update(sources).where(sources.c.index_name == rig.index).values(kind="page"))
        assert await add() is False, "a page source is never OCR'd"
        assert await jobs() == []
        async with engine.begin() as conn:
            await conn.execute(update(sources).where(sources.c.index_name == rig.index).values(kind="document"))
        assert await add() is True and len(await jobs()) == 1, "the control: the same call with every predicate true writes"
        async with engine.begin() as conn:
            await conn.execute(delete(ocr_jobs).where(ocr_jobs.c.index_name == rig.index))
        # a cancelled run never writes: the skip path's own transaction asks the run's guards first
        armed = {"on": False}
        original, queue = rig.service._current, rig.service._queue_missing_ocr

        async def current(uow, deps_):
            if armed["on"]:
                raise GuardViolation("Knowledge run owner, scope or cancellation changed")
            return await original(uow, deps_)

        async def guarded_queue(*args, **kwargs):
            armed["on"] = True
            return await queue(*args, **kwargs)
        monkeypatch.setattr(rig.service, "_current", current)
        monkeypatch.setattr(rig.service, "_queue_missing_ocr", guarded_queue)
        with pytest.raises(GuardViolation):
            await rig.ingest()
        assert await jobs() == [], "a cancelled run left no job"
        monkeypatch.undo()
        async with engine.begin() as conn:
            assert (await conn.execute(select(ocr_jobs.c.state).where(ocr_jobs.c.index_name == rig.index))).all() == []
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("old, restarted", [("failed", True), ("done", False), ("skipped", False), ("pending", False), ("running", False)])
def test_a_failed_job_starts_again_on_an_explicit_re_upload_and_no_other_state_is_touched(gateway_db, tmp_path, old, restarted):
    """Issue #80 review: a job that failed (the service was down, three tries) is restarted once by the person's own identical re-upload,
    with attempts back to 0 and the fresh pages. Done, skipped, pending and running jobs are exactly as they were; the upload alone
    never loops (the worker's MAX_ATTEMPTS and the wait between tries end it, nothing starts it by itself)."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        async with engine.begin() as conn:
            await conn.execute(update(ocr_jobs).where(ocr_jobs.c.index_name == rig.index).values(
                state=old, reason="service-down" if old == "failed" else None, attempts=3, result={"pages": []}, pages=[]))
        sent = len(rig.sent)
        await rig.ingest()
        [job], _, _ = await state(rig)
        if restarted:
            assert (job["state"], job["attempts"], job["reason"], job["result"]) == ("pending", 0, "ocr-off", None)
            assert [p["page"] for p in job["pages"]] == [2, 3], "the fresh gate's pages"
        else:
            assert (job["state"], job["attempts"], job["pages"], job["result"]) == (old, 3, [], {"pages": []}), "left as it was"
        assert len(rig.sent) == sent, "an upload alone embeds nothing"
        await rig.ingest()                          # a second identical upload: the pending job is not restarted again
        [again], _, _ = await state(rig)
        assert again == job
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_an_identical_re_upload_of_a_pdf_with_no_failing_page_or_of_markdown_creates_no_job(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=pdf_of([["Annual report", *ENGLISH], persian_lines(GOOD[:120])]),
                            name="clean.pdf")
        await rig.ingest()
        again = await rig.ingest()
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}]
        notes = await rig.upload(("# Notes\n\n" + "\n".join(persian_lines(GARBAGE[:80]))).encode(), "notes.md")
        await rig.ingest(artifact=notes)
        await rig.ingest(artifact=notes)
        jobs, _, found = await state(rig)
        assert jobs == [] and len(found) == 2
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_job_naming_another_workspace_writes_nothing_and_another_clients_job_is_never_claimed(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        [job], before, [source] = await state(rig)
        async with engine.begin() as conn:   # a corrupt job row: it names a workspace the source is not in
            await conn.execute(update(ocr_jobs).where(ocr_jobs.c.source_id == source["source_id"]).values(workspace_id="ws-other"))
        sent = []
        outcome = await worker_of(rig, engine, Ocr(), sent).run_once()
        assert outcome["state"] == "skipped" and outcome["reason"] == "source-changed"
        _, after, [same] = await state(rig)
        assert after == before and same["anatomy"] == source["anatomy"]

        # another client's source and pending job, in the same database: the c1 worker never sees it
        other = TenantScope(client_id="c2", tenant_id="t1")
        await rig.store.create_index(rig.index, scope=other, model_id="embed-test", dimensions=768)
        await rig.store.replace_source(rig.index, "s-c2", scope=other, kind="document", source="theirs.pdf", content_sha256="a" * 64,
            chunks=[KnowledgeChunk("c2-1", "theirs", EmbeddingVector("embed-test", 768, (0.3,) * 768))])
        await rig.store.set_ocr_job(rig.index, "s-c2", scope=other, workspace_id=None, content_sha256="a" * 64,
            document={"name": "theirs.pdf", "blob": job["document"]["blob"]}, pages=[{"page": 2, "lang": "fas"}])
        assert await worker_of(rig, engine, Ocr(), []).run_once() is None
        async with engine.connect() as conn:
            assert (await conn.execute(select(ocr_jobs.c.state).where(ocr_jobs.c.client_id == "c2"))).scalar_one() == "pending"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_crashed_claim_is_taken_again_after_its_lease_and_gives_up_after_the_attempts(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        for attempt in range(1, 4):   # three workers die holding it; the lease runs out each time
            claimed = await rig.store.claim_ocr_job(client_id="c1", lease_s=0)
            assert claimed["attempts"] == attempt and claimed["state"] == "running"
        outcome = await worker_of(rig, engine, Ocr(), []).run_once()
        assert outcome == {"source_id": claimed["source_id"], "state": "failed", "reason": "too-many-attempts"}
    gateway_db.run(scenario)


def test_the_stub_pages_score_as_designed():
    """The fixture's own premise, checked: the broken pages are below the gate, the good page and the OCR text are words."""
    assert fa_quality(" ".join(GARBAGE[:80])) == (0.0, 80)
    assert fa_quality(OCR_TEXT)[0] == 1.0 and fa_quality(" ".join(GOOD[:120]))[0] == 1.0


@pytest.mark.postgres
def test_a_page_whose_first_reading_is_not_better_is_read_once_more_with_fas_plus_eng(gateway_db, tmp_path):
    """BUILD-2026-11: a broken layer can hide a page's English (Paper_39 p30), so a page not kept is read again with fas+eng."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        ocr = Ocr(rescue=True)
        assert (await worker_of(rig, engine, ocr, []).run_once())["state"] == "done"
        assert ocr.calls == [(2, "fas", True), (3, "fas", True), (3, "fas+eng", True)], "page 2 was kept at once: one pass"
        [job], chunks, [source] = await state(rig)
        assert job["result"]["pages"] == [2, 3] and source["anatomy"]["ocr"]["pages"] == [2, 3]
        third = {e["page"]: e for e in job["result"]["per_page"]}[3]
        assert (third["lang"], third["kept"], third["second"]) == ("fas+eng", True, True)
        assert GOOD[300] in text_of(chunks) and GARBAGE[80] not in text_of(chunks)
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("status", [500, 504, 422])
def test_one_page_the_service_cannot_read_keeps_its_layer_and_the_document_goes_on(gateway_db, tmp_path, status):
    """Review I2: a page's own failure never fails the document or repeats its OCR."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        ocr = Ocr(status={3: status})
        outcome = await worker_of(rig, engine, ocr, []).run_once()
        assert outcome["state"] == "done" and [call[:2] for call in ocr.calls] == [(2, "fas"), (3, "fas")], "no job retry, no second reading"
        [job], chunks, _ = await state(rig)
        pages = {e["page"]: e for e in job["result"]["per_page"]}
        assert job["attempts"] == 1 and job["result"]["pages"] == [2] and pages[3]["refused"] == f"ocr-refused-{status}"
        assert GARBAGE[80] in text_of(chunks), "page 3 keeps its text layer"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_no_embedding_route_fails_at_once_before_any_page_is_read(gateway_db, tmp_path):
    """Review I2: the route and the cap are checked first, and their absence is final (another try would meet the same deploy file)."""
    from agentogami.hosts.knowledge_ocr import EmbeddingUnavailable
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        _, before, _ = await state(rig)

        async def no_route(tenant_id, model_id, dimensions):
            raise EmbeddingUnavailable("no-embedding-route")
        ocr = Ocr()
        outcome = await worker_of(rig, engine, ocr, [], embedders=no_route, retry_after_s=0.0).run_once()
        assert outcome == {"source_id": before[0]["source_id"], "state": "failed", "reason": "no-embedding-route"}
        assert ocr.calls == [], "no CPU spent on a job that could never be written"
        [job], after, _ = await state(rig)
        assert (job["state"], job["attempts"]) == ("failed", 1) and after == before
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_an_embedding_failure_after_the_pages_still_retries(gateway_db, tmp_path):
    """Review I2's other side: a refused embedding is transient (a budget, a provider): the job waits and the text layer stays."""
    from agentogami.kernel.gateway.embeddings import EmbeddingRefused
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        _, before, _ = await state(rig)

        class Refusing:
            model_id = "embed-test"

            async def embed(self, texts):
                raise EmbeddingRefused("the embedding route could not be reached")

            async def close(self):
                pass

        async def refusing(tenant_id, model_id, dimensions):
            return Refusing()
        outcome = await worker_of(rig, engine, Ocr(), [], embedders=refusing, retry_after_s=0.0).run_once()
        assert (outcome["state"], outcome["reason"]) == ("pending", "error-EmbeddingRefused")
        assert (await state(rig))[1] == before
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_workers_page_read_never_takes_the_ingests_slot(gateway_db, tmp_path):
    """Review I4: with an ingest holding its one page-reading slot, the worker still reads (its own slot), and the other way round."""
    from agentogami.kernel.dispatch.attachment_conversion import _pages_semaphore, knowledge_pages
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        ingest_slot = _pages_semaphore()
        await ingest_slot.acquire()
        try:
            outcome = await worker_of(rig, engine, Ocr(), []).run_once()
        finally:
            ingest_slot.release()
        assert outcome["state"] == "done", "the ingest's busy slot did not hold up the worker"
        worker_slot = _pages_semaphore(background=True)
        await worker_slot.acquire()
        try:
            found = await knowledge_pages(PDF, "paper.pdf")      # an ingest's read, while the worker holds its slot
        finally:
            worker_slot.release()
        assert found is not None and len(found.pages) == 4
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_host_stop_gives_the_claim_back_at_once_without_costing_a_try(gateway_db, tmp_path):
    """Review M1: the host's stop cancels the worker's task; the job is pending again, not `running` for a lease, and its try refunded."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        reading, forever = asyncio.Event(), asyncio.Event()

        async def hold(page):
            reading.set()
            await forever.wait()
        worker = worker_of(rig, engine, Ocr(during=hold), [])
        task = asyncio.create_task(worker.run_once())
        await asyncio.wait_for(reading.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        [job], _, _ = await state(rig)
        assert (job["state"], job["attempts"], job["reason"]) == ("pending", 0, "host-stopped") and job["lease_until"] is None
        assert (await rig.store.claim_ocr_job(client_id="c1", lease_s=60))["attempts"] == 1, "due at once"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_when_the_structure_step_fails_on_the_new_pages_the_ocr_text_is_kept_and_a_re_upload_does_not_undo_it(gateway_db, tmp_path, monkeypatch):
    """Review M6: `_rebuild` falls back to plain chunks (form 1, no anatomy); the record stays on the job, and the same file again is
    unchanged, not re-chunked from its broken layer."""
    from agentogami.hosts import knowledge_ocr
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        sent_before = len(rig.sent)
        monkeypatch.setattr(knowledge_ocr, "structured_document", lambda *a, **k: None)
        outcome = await worker_of(rig, engine, Ocr(), []).run_once()
        assert outcome["state"] == "done"
        [job], chunks, [source] = await state(rig)
        assert source["anatomy"] is None and all(c["start_char"] is None for c in chunks)
        assert chunks[0]["chunk_id"] == chunk_id(source["source_id"], source["content_sha256"], 1, 1)
        assert job["result"]["pages"] == [2] and OCR_TEXT.split()[0] in text_of(chunks)
        monkeypatch.undo()
        again = await rig.ingest()
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == sent_before
        assert (await state(rig))[1] == chunks, "the OCR'd text is not replaced by the broken layer"
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("status", [500, 504])
def test_when_every_checked_page_is_refused_the_job_is_tried_again_and_then_fails_never_done(gateway_db, tmp_path, status):
    """Review N1: `done` would end OCR for good (the same file is unchanged on upload); the service read nothing."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        _, before, _ = await state(rig)
        worker = worker_of(rig, engine, Ocr(status={2: status, 3: status}), [], retry_after_s=0.0)
        outcomes = [await worker.run_once() for _ in range(3)]
        assert [(o["state"], o["reason"]) for o in outcomes] == [("pending", "ocr-all-pages-refused")] * 2 + [
            ("failed", "ocr-all-pages-refused")]
        [job], after, _ = await state(rig)
        assert job["state"] == "failed" and after == before and not await rig.store.ocr_done(
            rig.index, job["source_id"], scope=SCOPE, content_sha256=job["content_sha256"])
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_host_without_the_ocr_address_stops_promising_improvement_for_a_job_recorded_while_it_was_set(gateway_db, tmp_path):
    """Review I3: a job with no reason, left waiting after the address was removed; a claim clears the mark once OCR is back."""
    from types import SimpleNamespace
    from agentogami.capabilities.knowledge.store import PgvectorRetriever
    from agentogami.capabilities.retrieval.render_structure import render_card
    from agentogami.hosts.__main__ import _note_ocr_off
    from test_knowledge_internal_columns import Query
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        rig.service.ocr_enabled = True
        await rig.ingest()
        retriever = PgvectorRetriever(rig.store, index=rig.index, embedder=Query(), floor=0)
        [card] = (await retriever.catalog(scope=SCOPE, offset=0)).cards
        assert "Improving text" in render_card(card)
        await _note_ocr_off(SimpleNamespace(knowledge=None))     # no knowledge ingest: nothing to do, no store touched
        await _note_ocr_off(SimpleNamespace(knowledge=object(), host=SimpleNamespace(engine=engine, settings=SimpleNamespace(client_id="c1"))))
        [job], _, _ = await state(rig)
        assert (job["state"], job["reason"]) == ("pending", "ocr-off")
        [card] = (await retriever.catalog(scope=SCOPE, offset=0)).cards
        shown = render_card(card)
        assert card.anatomy["ocr"]["state"] == "off" and "Improving text" not in shown and "may be incomplete" in shown
        assert (await worker_of(rig, engine, Ocr(), []).run_once())["state"] == "done", "the job still runs once OCR is back"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_lease_is_renewed_while_embedding_so_a_slow_batch_is_not_claimed_again(gateway_db, tmp_path):
    """Review (lease): one embedding request longer than the lease must not let a second worker take the job and pay twice."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        taken = []

        class Slow:
            model_id = "embed-test"

            async def embed(self, texts):
                await asyncio.sleep(1.2)                         # four times the lease below
                taken.append(await rig.store.claim_ocr_job(client_id="c1", lease_s=30))
                return [[0.2] * 768 for _ in texts]

            async def close(self):
                pass

        async def slow(tenant_id, model_id, dimensions):
            return Slow()
        outcome = await worker_of(rig, engine, Ocr(), [], embedders=slow, lease_s=0.3).run_once()
        assert taken == [None] and outcome["state"] == "done", "the lease held all through the batch"
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_lost_claim_stops_the_next_batch_and_the_final_write_refuses_it(gateway_db, tmp_path, monkeypatch):
    """Review (lease): the other job holder pays; this one sends no further batch and writes nothing."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def takeover(engine):
        async with engine.begin() as conn:
            await conn.execute(update(ocr_jobs).values(attempts=ocr_jobs.c.attempts + 1))     # what a second claim does to the row

    def embedder_of(engine, wait_s, batches, window=None):
        class Stolen:
            model_id = "embed-test"

            async def embed(self, texts):
                batches.append(len(texts))
                await takeover(engine)
                await asyncio.sleep(wait_s)
                return [[0.2] * 768 for _ in texts]

            async def close(self):
                pass
        Stolen.window = window     # The re-embedding's requests follow the model's window

        async def make(tenant_id, model_id, dimensions):
            return Stolen()
        return make

    async def stops(engine):
        rig = await ocr_rig(engine, run, deps, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        _, before, _ = await state(rig)
        from agentogami.kernel.gateway.model import FRAMING_TOKENS
        batches = []      # a window of one token beyond the framing: every text is a request of its own
        outcome = await worker_of(rig, engine, Ocr(), [], embedders=embedder_of(engine, 0.5, batches, window=FRAMING_TOKENS + 1),
                                  lease_s=0.3).run_once()
        assert outcome["state"] == "skipped" and batches == [1], "no further batch is paid for"
        assert (await state(rig))[1] == before
    gateway_db.run(stops)

    run2 = gateway_db.seed_run()
    deps2 = deps_of(gateway_db, run2)

    async def refuses(engine):
        rig = await ocr_rig(engine, run2, deps2, tmp_path, content=PDF, name="paper.pdf")
        await rig.ingest()
        _, before, _ = await state(rig)
        batches = []
        outcome = await worker_of(rig, engine, Ocr(), [], embedders=embedder_of(engine, 0.0, batches)).run_once()   # no renewal fires
        assert (outcome["state"], outcome["reason"]) == ("skipped", "source-changed") and len(batches) == 1
        assert (await state(rig))[1] == before, "the final write checks the attempt and refuses a lost claim"
    gateway_db.run(refuses)
