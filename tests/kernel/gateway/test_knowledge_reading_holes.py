"""Three holes in how knowledge is read, through the real ingest service and store.

1. A web page's chunks start with their heading path; a CSV's chunks hold whole records under their column names.
3. A skipped or empty source carries a fixed reason the engine recorded; a source that gave no real text is never ready.

Offline: the pages come from a fake fetcher, one mocked embedding wire records every request body.
"""
from __future__ import annotations

import csv
import io

import pytest
from sqlalchemy import select

from gateway_harness import gateway
from test_embeddings import guarded_embedding
from test_knowledge_internal_columns import SCOPE, deps_of, document_rig, gateway_db  # noqa: F401
from test_knowledge_structure_ingest import pdf_of

from agentogami.capabilities.knowledge.store import chunk_rows
from agentogami.capabilities.knowledge.text_normal import chunk_id
from agentogami.kernel.state import SqlUnitOfWorkFactory

FILLER = "".join(f"<p>Paragraph {n} about paying by card, with enough words in it to fill the chunk budget quickly.</p>"
                 for n in range(30))
HELP = ("<html><head><title>Help</title></head><body><h1>Payments</h1>" + FILLER
        + "<h2>Error codes</h2><h3>Error 201</h3><table><tr><td>Code 201</td><td>The card was declined by the bank.</td></tr></table>"
        + "<h2>Refunds</h2><p>Refunds take five days.</p></body></html>")


class Site:
    """The fake web: robots.txt refuses /private; each other path answers as `PAGES` says (status, content type, body)."""
    PAGES = {
        "/help": (200, "text/html", HELP),
        "/plain": (200, "text/html", "<title>Plain</title><p>Just one paragraph.</p>"),
        "/private": (200, "text/html", "<title>Hidden</title><p>Not for crawlers.</p>"),
        "/gone": (404, "", ""),
        "/blank": (200, "text/html", "<title>Empty page</title><div></div>"),
        "/file": (200, "text/html", "PDF\0binary"),
    }

    def __init__(self):
        self.read = []

    async def fetch_raw(self, url, *, before_request=None):
        if before_request:
            before_request(url)
        self.read.append(url)
        path = "/" + url.split("/", 3)[3]
        if path == "/robots.txt":
            return dict(url=url, status=200, body=b"User-agent: *\nDisallow: /private", content_type="text/plain")
        if path == "/refused":
            from agentogami.adapters.http.web import WebRequestBlocked
            raise WebRequestBlocked("Web request was refused by the site")
        status, kind, body = self.PAGES[path]
        return dict(url=url, status=status, body=body.encode(), content_type=kind)


def site_url(path):
    return "https://public.example" + path


async def ingest_pages(rig, engine, urls):
    rig.service.fetcher = Site()
    selection = await rig.service.select_pages(rig.run.identity.principal, rig.run.run_id, rig.run.run_id, urls)
    out = []

    class Job:
        async def embed(self, ignored):
            out.append(await rig.service.ingest_pages(rig.run.run_id, urls, selection=selection, deps=rig.deps, embedder=rig.embedder))
            return []
    await guarded_embedding(gateway("openai", [], SqlUnitOfWorkFactory(engine)), rig.run, Job(), ["start"], deps=rig.deps, as_tool=True)
    return out[0]


async def stored_chunks(rig, engine):
    async with engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.source_id, chunk_rows.c.text,
            chunk_rows.c.position).where(chunk_rows.c.index_name == rig.index).order_by(chunk_rows.c.source_id, chunk_rows.c.position))).mappings()]


# -- 1. heading paths ------------------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_a_web_pages_chunks_carry_its_heading_path_and_the_code_under_a_text_less_heading_is_named(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path)
        row = await ingest_pages(rig, engine, [site_url("/help")])
        assert row["state"] == "complete" and row["pages_skipped"] == []
        chunks = await stored_chunks(rig, engine)
        [code] = [chunk for chunk in chunks if "The card was declined" in chunk["text"]]
        assert code["text"].split("\n")[0] == "Help › Payments › Error codes › Error 201"
        assert all(chunk["text"].split("\n")[0].startswith("Help › ") for chunk in chunks)
        [source] = await rig.source_rows()
        assert [c["chunk_id"] for c in chunks] == [chunk_id(source["source_id"], source["content_sha256"], n, 3)
                                                   for n in range(1, len(chunks) + 1)], "the headed form, 3"
        sent = len(rig.sent)
        again = await ingest_pages(rig, engine, [site_url("/help")])
        assert again["pages_skipped"] == [{"source": site_url("/help"), "reason": "unchanged"}] and len(rig.sent) == sent
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_page_without_headings_keeps_todays_chunks_and_form_1(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path)
        await ingest_pages(rig, engine, [site_url("/plain")])
        [chunk] = await stored_chunks(rig, engine)
        [source] = await rig.source_rows()
        assert chunk["text"] == "Plain\nChunk 1 of 1\n\nPlain Just one paragraph."
        assert chunk["chunk_id"] == chunk_id(source["source_id"], source["content_sha256"], 1, 1)
    gateway_db.run(scenario)


QA = [("How do I reset my password?", "Open Settings.\nChoose Security.\nPress Reset and follow the e-mail we send you. " * 10),
      ("Can I pay by card?", "Yes.\nVisa and Mastercard are accepted at the counter and online, for every plan we sell. " * 10),
      ("Where is the shop?", "Tehran.\nValiasr Street, number 12, on the second floor, next to the bank and the pharmacy. " * 10),
      ("When are you open?", "Every day.\nFrom nine in the morning to five in the afternoon, except on public holidays. " * 10),
      ("Do you deliver?", "Yes.\nInside the city in two days; to other cities in five days, with a tracking code. " * 10)]


def squashed(text):
    return " ".join(text.replace(",", " ").replace('"', " ").split())


def qa_csv():
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["question", "answer"])
    writer.writerows(QA)
    return out.getvalue().encode()


@pytest.mark.postgres
def test_a_question_and_answer_csv_keeps_each_question_with_its_answer_in_one_chunk(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=qa_csv(), name="faq.csv")
        row = await rig.ingest()
        assert row["state"] == "complete"
        chunks = await stored_chunks(rig, engine)
        assert len(chunks) >= 2
        for question, answer in QA:
            # the record, however its white space, commas and quotes are written
            assert any(squashed(f"{question} {answer}") in squashed(chunk["text"]) for chunk in chunks), question
        assert all(chunk["text"].split("\n")[0] == "faq.csv › question, answer" for chunk in chunks)
    gateway_db.run(scenario)


# -- 3. a skipped or empty source says why; no text is never ready ---------------------------------------------------------------------

@pytest.mark.postgres
def test_each_skipped_page_carries_the_fixed_reason_the_engine_saw(gateway_db, tmp_path):
    """Before every one of these was `WebRequestRefused` ("could not be opened, or not allowed")."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)
    paths = ["/private", "/gone", "/blank", "/file", "/refused", "/plain"]

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path)
        row = await ingest_pages(rig, engine, [site_url(path) for path in paths])
        assert row["state"] == "partial" and row["pages_read"] == 1
        assert row["pages_skipped"] == [{"source": site_url(path), "reason": reason} for path, reason in (
            ("/private", "robots"), ("/gone", "not-found"), ("/blank", "blank"), ("/file", "binary"), ("/refused", "blocked"))]
        assert [source["source"] for source in await rig.source_rows()] == [site_url("/plain")], "nothing of a skipped page is stored"
    gateway_db.run(scenario)


SCANNED = pdf_of([["1"], ["2"], ["3"]])     # a scan: every page holds a page number and nothing else


@pytest.mark.postgres
def test_a_fully_scanned_pdf_is_skipped_as_scanned_and_its_source_is_never_shown_ready(gateway_db, tmp_path):
    """Before the converter's "probably scanned" note made the text non-empty: the job was `complete` and the source listed
    like any other. Its source is still stored, so OCR can read it later; until then it is not ready."""
    from types import SimpleNamespace
    from agentogami.hosts.brain_knowledge_cards import own_sources
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=SCANNED, name="scan.pdf")
        row = await rig.ingest()
        assert row["state"] == "failed" and row["pages_skipped"] == [{"source": rig.artifact, "reason": "scanned-no-text"}]
        assert row["outline"]["sources"] == 0, "the brain is not told it was read"
        [source] = await rig.source_rows()
        assert source["status"] == "no-text"
        kernel = SimpleNamespace(host=SimpleNamespace(engine=engine))
        [view] = await own_sources(kernel, run.identity.principal, source["workspace_id"], rig.index)
        assert view["ready"] is False and view["ocr"] == "off"     # this deployment runs no OCR
        again = await rig.ingest()                                   # the same file again says the same, not "unchanged"
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "scanned-no-text"}]
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_pdf_with_text_is_ready_and_has_no_ocr_state(gateway_db, tmp_path):
    from types import SimpleNamespace
    from agentogami.hosts.brain_knowledge_cards import own_sources
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=pdf_of([["A page of real words that anyone can read."]]),
                                 name="ok.pdf")
        row = await rig.ingest()
        assert row["state"] == "complete" and row["pages_skipped"] == []
        [source] = await rig.source_rows()
        assert source["status"] == "ready"
        [view] = await own_sources(SimpleNamespace(host=SimpleNamespace(engine=engine)), run.identity.principal,
                                   source["workspace_id"], rig.index)
        assert view["ready"] is True and view["ocr"] is None
    gateway_db.run(scenario)
