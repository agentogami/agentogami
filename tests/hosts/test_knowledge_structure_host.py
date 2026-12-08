"""R4 through the knowledge host (STUDY-2026-11 4.5, 11): which sources are cut by section, what falls back to today's
chunker byte for byte, and which text form each source's chunk ids carry (so an unchanged re-ingest still skips).

No database: `_chunk_and_analyse` is pure, and `_publish` runs on a store that answers only the two questions the skip asks.
"""
from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from agentogami.capabilities.knowledge import ingest
from agentogami.capabilities.knowledge.ingest import chunk_body, chunk_document
from agentogami.capabilities.knowledge.lexical import lexical_literals
from agentogami.capabilities.knowledge.text_normal import KNOWLEDGE_TEXT_FORM, STRUCTURED_TEXT_FORM, chunk_id
from agentogami.hosts import knowledge as host
from agentogami.kernel.dispatch.attachment_conversion import KnowledgePages

LINES = [f"Sentence number {n} of the report says something distinct about topic {n}." for n in range(60)]
PAGES = ("\n".join(["Chapter 1 Overview", *LINES[:30]]), "\n".join(["Chapter 2 Methods", *LINES[30:]]))
PDF_TEXT = "\n".join(PAGES)
BOOKMARKS = (("Chapter 1 Overview", 1, 1), ("Chapter 2 Methods", 1, 2))
MD_TEXT = "# Alpha\n" + "\n".join(LINES[:30]) + "\n# Beta\n" + "\n".join(LINES[30:])


def found(pages=PAGES, bookmarks=BOOKMARKS):
    return KnowledgePages("pdf", pages=pages, bookmarks=bookmarks)


def plan_of(title, text, name, pages):
    return host._chunk_and_analyse(title, text, host._structure_input(name, text, pages))


# -- which sources are cut by section -----------------------------------------------------------------------------------

def test_a_pdf_with_agreeing_pages_a_docx_markdown_and_text_are_cut_by_section_and_get_form_2():
    cases = [("a.pdf", PDF_TEXT, found()), ("a.docx", MD_TEXT, KnowledgePages("docx", headings=((1, "Alpha"), (1, "Beta")))),
             ("a.md", MD_TEXT, None), ("a.txt", MD_TEXT, None)]
    for name, text, pages in cases:
        plan = plan_of(name, text, name, pages)
        assert plan.form == STRUCTURED_TEXT_FORM == 2, name
        assert plan.anatomy and plan.places and len(plan.places) == len(plan.texts) == len(plan.lexicals)
        assert plan.lexicals == lexical_literals(plan.texts), "the keyword channel sees the header too"
        for text_, (section, start, end, first, last) in zip(plan.texts, plan.places):
            assert chunk_body(text_, start, end) and section and 1 <= first <= last


def test_a_csv_and_a_pdf_without_agreeing_pages_are_not_cut_by_section():
    assert host._structure_input("catalog.csv", "a,b\n1,2\n", None) is None
    assert host._structure_input("a.pdf", PDF_TEXT, None) is None            # R2 found no agreeing pages
    assert host._structure_input("a.docx", MD_TEXT, None) is None            # no headings agreed
    assert host._structure_input("a.json", "{}", None) is None


# -- the fallbacks equal today's chunker byte for byte ---------------------------------------------------------------------

@pytest.mark.parametrize("name,text,pages", [
    ("catalog.csv", "sku,name\nA1,Switch\nA2,Socket\n" * 30, None),
    ("a.pdf", PDF_TEXT, None),
    ("a.docx", MD_TEXT, None),
    ("page title", "A web page body.\n" + "\n".join(LINES), None),
])
def test_without_a_structure_input_the_chunks_are_chunk_documents_and_keep_form_1(name, text, pages):
    plan = plan_of(name, text, name, pages)
    assert plan.texts == chunk_document(name, text) and plan.form == KNOWLEDGE_TEXT_FORM == 1
    assert plan.places is None and plan.anatomy is None and plan.lexicals == lexical_literals(plan.texts)
    assert [chunk_id("s", "d" * 64, n, plan.form) for n in (1, 2)] == [chunk_id("s", "d" * 64, n) for n in (1, 2)]


def test_a_failing_anatomy_falls_back_to_chunk_document_without_refusing(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("secret document text must not leak")
    monkeypatch.setattr(ingest, "analyse_document", broken)
    plan = plan_of("a.pdf", PDF_TEXT, "a.pdf", found())
    assert plan.texts == chunk_document("a.pdf", PDF_TEXT) and plan.form == 1 and plan.anatomy is None and plan.places is None


def test_a_degraded_anatomy_and_a_broken_invariant_fall_back_too(monkeypatch):
    real = ingest.analyse_document
    monkeypatch.setattr(ingest, "analyse_document", lambda *a, **k: real(*a, **k)._replace(
        anatomy={**real(*a, **k).anatomy, "degraded": "ValueError"}))
    assert plan_of("a.md", MD_TEXT, "a.md", None).texts == chunk_document("a.md", MD_TEXT)
    monkeypatch.setattr(ingest, "analyse_document", real)
    monkeypatch.setattr(ingest, "_pack_section", lambda text, first, last: [(first, last + 5)])     # a span past its section
    plan = plan_of("a.md", MD_TEXT, "a.md", None)
    assert plan.texts == chunk_document("a.md", MD_TEXT) and plan.form == 1 and plan.anatomy is None


def test_a_document_with_no_text_still_refuses_as_before():
    with pytest.raises(ValueError, match="no text"):
        plan_of("a.md", "  \n ", "a.md", None)


# -- the coverage note ----------------------------------------------------------------------------------------------------

def test_the_converters_coverage_note_rides_on_the_first_chunk_and_is_kept_in_the_anatomy():
    pages = ("Readable report content here, with enough words to count as text.", "", "", "")
    note = "[EXTRACTION COVERAGE WARNING: 3 of 4 pages have little or no readable text. Pages 2-4 are probably scanned. This version can't read them.]"
    pdf = KnowledgePages("pdf", pages=pages)
    assert pdf.lead.strip() == note
    plan = plan_of("scan.pdf", pdf.text, "scan.pdf", pdf)
    assert plan.form == 2 and plan.texts[0].startswith("scan.pdf › ") and note in plan.texts[0].split("\n", 1)[0]
    assert plan.anatomy["coverage_note"] == note
    assert all("COVERAGE" not in text.split("\n", 1)[0] for text in plan.texts[1:])


# -- the skip check compares the form this source would get now ---------------------------------------------------------------

class _Stop(Exception):
    """Raised by the fake `units`: the ingest got past the skip check and meant to chunk and embed."""


def _publisher(stored_hash, first_id):
    store = SimpleNamespace()

    async def source_hash(index, source_id, scope):
        return stored_hash

    async def first_chunk_id(index, source_id, scope):
        return first_id
    store.source_hash, store.first_chunk_id = source_hash, first_chunk_id

    async def ocr_done(index, source_id, scope, content_sha256):   # No OCR job here; a form-1 first chunk is out of date
        return False
    store.ocr_done = ocr_done

    @asynccontextmanager
    async def units(scope):
        raise _Stop()
        yield
    ingestion = host.KnowledgeIngestion(store, units=units, fetcher=None, fence=None, authority=None, currency="USD")
    deps = SimpleNamespace(identity=SimpleNamespace(principal=SimpleNamespace(client_id="c", tenant_id="t", subject_id="u")))
    return ingestion, deps


def publish(title, text, stored_first, structure, *, source="https://example.test/page", kind="pages"):
    digest = hashlib.sha256((title + "\n" + text).encode()).hexdigest()
    sid = host.selected_source_id({"kind": kind}, source)
    ingestion, deps = _publisher(digest, stored_first(sid, digest))
    choice = {"index": "idx", "kind": kind, "model_id": "m", "dimensions": 768, "workspace_id": None}
    return asyncio.run(ingestion._publish(deps, choice, source, title, text, embedder=None, structure=structure)), sid, digest


def test_an_unchanged_web_page_still_skips_on_its_form_1_ids():
    result, _, _ = publish("A page", "Body text of the page.", lambda sid, digest: chunk_id(sid, digest, 1, 1), None)
    assert result == 0


def test_an_unchanged_csv_still_skips_on_its_form_1_ids():
    text = "sku,name\nA1,Switch\n"
    structure = host._structure_input("catalog.csv", text, None)
    assert structure is None
    result, _, _ = publish("catalog.csv", text, lambda sid, digest: chunk_id(sid, digest, 1, 1), structure, kind="document", source="catalog.csv")
    assert result == 0


def test_an_unchanged_pdf_with_form_2_ids_skips_and_one_with_form_1_ids_is_chunked_again():
    structure = host._structure_input("a.pdf", PDF_TEXT, found())
    result, _, _ = publish("a.pdf", PDF_TEXT, lambda sid, digest: chunk_id(sid, digest, 1, 2), structure, kind="document", source="a.pdf")
    assert result == 0
    with pytest.raises(_Stop):           # form-1 ids (a PDF ingested before R4): not skipped, it goes on to chunk and embed
        publish("a.pdf", PDF_TEXT, lambda sid, digest: chunk_id(sid, digest, 1, 1), structure, kind="document", source="a.pdf")


def test_a_pdf_that_falls_back_keeps_form_1_and_skips_on_form_1_ids(monkeypatch):
    monkeypatch.setattr(ingest, "analyse_document", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    structure = host._structure_input("a.pdf", PDF_TEXT, found())
    result, _, _ = publish("a.pdf", PDF_TEXT, lambda sid, digest: chunk_id(sid, digest, 1, 1), structure, kind="document", source="a.pdf")
    assert result == 0, "a fallback is form 1, so it must not be re-chunked and re-embedded on every ingest"
