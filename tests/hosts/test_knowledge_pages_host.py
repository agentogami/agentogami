"""R2 through the knowledge host (docs/refactor/rag/STUDY-2026-11.md 4.1): `_document` keeps today's text as the
hash and chunking input and, beside it, carries the pages of a second reading when they agree with it.

Whatever the reader does (disagree, time out, fail, refuse), the ingest goes on exactly as before with no pages and refuses nothing.
No database: `_document` runs on fakes for the store, the artifacts and the run fence (the rest is covered by the Postgres tests
of the knowledge host, which are unchanged).
"""
import asyncio
import hashlib
import io
import zipfile
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from agentogami.contracts import BlobRef
from agentogami.capabilities.knowledge.ingest import extract_document
from agentogami.hosts import knowledge as host
from agentogami.kernel.dispatch import attachment_conversion as conversion

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
PERSIAN = "سلام"
PLAIN = ["Alpha page one has enough text", "Beta page two has enough text", "Gamma page three has enough text"]
TEXT_PLAIN = "\n".join(PLAIN)
NOTE = ["Readable report content here.", "", "", ""]


def _pdf(texts, *, password=None, outline=()):
    writer = PdfWriter()
    for page_text in texts:
        page = writer.add_blank_page(width=200, height=200)
        if page_text:
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 20 100 Td ({page_text}) Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(stream)
    for title, number in outline:
        writer.add_outline_item(title, number)
    if password is not None:
        writer.encrypt(password, owner_password="owner")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _docx(body, styles):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>')
        archive.writestr("word/styles.xml", f'<w:styles xmlns:w="{W}">{styles}</w:styles>')
    return output.getvalue()


STYLES = ('<w:style w:type="paragraph" w:styleId="H1"><w:name w:val="heading 1"/></w:style>'
          '<w:style w:type="paragraph" w:styleId="Cap"><w:name w:val="Caption"/><w:basedOn w:val="H1"/></w:style>')


def _para(text, style=None):
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"


def _run(coro):
    return asyncio.run(coro)


def _ingestion(raw, media_type="application/pdf"):
    """A KnowledgeIngestion whose `_document` reads `raw` as a non-attachment artifact; every collaborator is a stand-in."""
    @asynccontextmanager
    async def units(scope):
        yield SimpleNamespace(session=None, scope=scope)
    class Repository:
        def __init__(self, session, scope):
            pass
        async def get(self, ref):
            return SimpleNamespace(size=len(raw), media_type=media_type, name="x", sha256="0" * 64, owner="u")
    class Artifacts:
        async def open(self, blob):
            return raw
    async def resolve(**kwargs):
        return None
    async def no_attachment(*args):
        return None
    async def current(uow, deps):
        return SimpleNamespace(principal=SimpleNamespace(subject_id="u"), session_id="s")
    ingestion = host.KnowledgeIngestion(None, units=units, fetcher=None, fence=None, authority=None, currency="USD",
                                        artifacts=Artifacts(), registry=object())
    ingestion._current = current
    deps = SimpleNamespace(identity=SimpleNamespace(principal=SimpleNamespace(subject_id="u")))
    return ingestion, deps, (resolve, Repository, no_attachment)


def _document(monkeypatch, raw, media_type="application/pdf", internal_columns=()):
    ingestion, deps, (resolve, repository, no_attachment) = _ingestion(raw, media_type)
    monkeypatch.setattr(host, "resolve_artifact", resolve)
    monkeypatch.setattr(host, "ArtifactRepository", repository)
    monkeypatch.setattr(host, "attachment_source", no_attachment)
    monkeypatch.setattr(host, "scope_of", lambda principal: "scope")
    name, text, pages, blob = _run(ingestion._document(deps, "ref", internal_columns))
    # The original file's blob comes beside them, for the OCR job of a PDF
    assert isinstance(blob, BlobRef) and blob.size == len(raw)
    return name, text, pages


def _digest(title, text):
    return hashlib.sha256((title + "\n" + text).encode("utf-8")).hexdigest()


# ---- the hash input is today's text ------------------------------------------------------------------------------------

def test_document_text_and_digest_are_todays_and_the_pages_come_beside_them(monkeypatch):
    raw = _pdf(PLAIN, outline=[("Intro", 0), ("Details", 2)])
    name, text, pages = _document(monkeypatch, raw)
    assert (name, text) == ("artifact.pdf", TEXT_PLAIN)
    assert text == _run(extract_document(raw, "artifact.pdf"))
    assert _digest(name, text) == _digest("artifact.pdf", "\n".join(PLAIN)), "the content hash is over the same text as before R2"
    assert pages.pages == tuple(PLAIN) and pages.bookmarks == (("Intro", 1, 1), ("Details", 1, 3))


def test_the_coverage_note_does_not_stop_the_pages_and_stays_in_the_text(monkeypatch):
    name, text, pages = _document(monkeypatch, _pdf(NOTE))
    assert text.startswith(conversion._PDF_COVERAGE_PREFIX) and pages is not None
    assert pages.lead + "\n".join(pages.pages) == text and pages.pages[0] == "Readable report content here."


def test_an_empty_page_keeps_its_place(monkeypatch):
    texts = PLAIN[:1] + [""] + PLAIN[1:] + ["Delta page four has enough text", "Epsilon page five has enough text"]
    name, text, pages = _document(monkeypatch, _pdf(texts))
    assert len(pages.pages) == 6 and pages.pages[1] == "" and text == "\n".join(pages.pages)


def test_persian_u0000_word_spaces_agree_in_the_products_order(monkeypatch):
    """pypdf gives some Persian PDFs a U+0000 word space, even at a page's edge. extract_document strips each page in the converter,
    then reads U+0000 as a space on the whole text; the pages carry the same text, U+0000 gone, whole-text equality holding."""
    from pypdf._page import PageObject
    scripted = [f"\0{PERSIAN}\0دنیا\0 with enough text here\0", f"{PERSIAN}\0{PERSIAN} more than enough text on this page",
                "  third page with enough text to read in full  "]
    monkeypatch.setattr(PageObject, "extract_text", lambda self, *a, **k: scripted[self.page_number])
    name, text, pages = _document(monkeypatch, _pdf(["x", "x", "x"]))
    assert "\0" not in text and "\0" not in "".join(pages.pages)
    assert pages.lead + "\n".join(pages.pages) == text
    assert text.startswith(" " + PERSIAN + " "), "a boundary U+0000 became a space: replacing it before the strip would have dropped it"


def test_the_nul_share_is_measured_before_the_replacement_and_reaches_the_anatomy(monkeypatch):
    """Review fix: `_agreeing` replaces U+0000 before anatomy sees the pages, so the share read there was always 0. R2 measures it on the
    pages as read (a Persian PDF with 16% U+0000 word spaces) and R3 takes it for `signals.nul_share`."""
    from pypdf._page import PageObject
    from agentogami.capabilities.knowledge.anatomy import analyse_document
    word = "\0".join(["فناوری"] * 6)                       # 5 of 41 characters
    scripted = [f"{word} {word} {word}", f"{word} {word}", f"{word} {word} {word}"]
    monkeypatch.setattr(PageObject, "extract_text", lambda self, *a, **k: scripted[self.page_number])
    name, text, pages = _document(monkeypatch, _pdf(["x", "x", "x"]))
    assert "\0" not in text and "\0" not in "".join(pages.pages)
    expected = sum(page.count("\0") for page in scripted) / sum(map(len, scripted))
    assert expected > 0.1 and pages.nul_share == pytest.approx(expected)
    anatomy = analyse_document(pages.pages, kind="pdf", bookmarks=pages.bookmarks, nul_share=pages.nul_share).anatomy
    assert anatomy["signals"]["nul_share"] == pytest.approx(expected, abs=1e-4) and anatomy["signals"]["nul_share"] > 0.1
    assert analyse_document(pages.pages, kind="pdf").anatomy["signals"]["nul_share"] == 0.0, "the pages alone cannot show it"


def test_a_held_reader_slot_makes_the_next_ingest_go_on_without_pages_quickly(monkeypatch):
    """Review fix: a timed-out re-read keeps the single slot; the next ingest must not wait the read timeout for it."""
    import time
    raw = _pdf(PLAIN)

    async def check():
        semaphore = conversion._pages_semaphore()
        await semaphore.acquire()
        monkeypatch.setattr(conversion, "_EXTRACTION_TIMEOUT_SECONDS", 30.0)
        monkeypatch.setattr(conversion, "_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS", 0.1)
        started = time.perf_counter()
        try:
            return await host._document_pages(raw, "artifact.pdf", TEXT_PLAIN), time.perf_counter() - started
        finally:
            semaphore.release()
    pages, elapsed = _run(check())
    assert pages is None and elapsed < 5


# ---- the reader never makes the ingest worse ---------------------------------------------------------------------------

def _same_as_before(monkeypatch, raw):
    name, text, pages = _document(monkeypatch, raw)
    assert (name, text) == ("artifact.pdf", _run(extract_document(raw, "artifact.pdf")))
    assert pages is None
    return text


def test_pages_that_do_not_agree_are_dropped_and_the_ingest_goes_on(monkeypatch):
    async def different(raw, name):
        return conversion.KnowledgePages("pdf", pages=("Alpha page one has enough text", "something else", "Gamma"))
    monkeypatch.setattr(host, "knowledge_pages", different)
    assert _same_as_before(monkeypatch, _pdf(PLAIN)) == TEXT_PLAIN


@pytest.mark.parametrize("failure", [RuntimeError("private document text"), ValueError("x"), conversion.AttachmentConversionError("slow"),
                                     asyncio.TimeoutError()])
def test_a_reader_failure_or_timeout_is_not_a_refusal_and_carries_nothing(monkeypatch, failure):
    async def broken(raw, name):
        raise failure
    monkeypatch.setattr(host, "knowledge_pages", broken)
    _same_as_before(monkeypatch, _pdf(PLAIN))


def test_a_real_timeout_of_the_reader_goes_on_without_pages(monkeypatch):
    import threading
    release = threading.Event()
    monkeypatch.setattr(conversion, "_knowledge_pages_sync", lambda raw, format: release.wait(5) and None)
    monkeypatch.setattr(conversion, "_EXTRACTION_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(conversion, "_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS", 0.05)
    try:
        _same_as_before(monkeypatch, _pdf(PLAIN))
    finally:
        release.set()


def test_a_reader_that_returns_something_odd_goes_on_without_pages(monkeypatch):
    async def odd(raw, name):
        return object()
    monkeypatch.setattr(host, "knowledge_pages", odd)
    _same_as_before(monkeypatch, _pdf(PLAIN))


def test_cancellation_still_propagates(monkeypatch):
    async def cancelled(raw, name):
        raise asyncio.CancelledError()
    monkeypatch.setattr(host, "knowledge_pages", cancelled)
    with pytest.raises(asyncio.CancelledError):
        _run(host._document_pages(b"x", "a.pdf", "x"))


@pytest.mark.parametrize("kind", ["pages", "output", "encrypted"])
def test_when_only_the_reader_refuses_the_ingest_goes_on_without_pages(monkeypatch, kind):
    """The converter's text is faked to pass, so the refusal (page limit, output limit, encryption) is the READER's alone:
    `_document` returns today's text with no pages and raises nothing."""
    raw = _pdf(PLAIN, password="secret" if kind == "encrypted" else None)
    monkeypatch.setattr(host, "extract_document", lambda r, n, c=None: _awaitable(TEXT_PLAIN))
    if kind == "pages":
        monkeypatch.setattr(conversion, "MAX_PDF_PAGES", 2)
    if kind == "output":
        monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", 40)
    name, text, pages = _document(monkeypatch, raw)
    assert text == TEXT_PLAIN and pages is None


async def _awaitable(value):
    return value


def test_encrypted_pdf_the_converter_cannot_read_has_no_pages_and_the_ingest_refuses_as_today(monkeypatch):
    raw = _pdf(PLAIN, password="secret")
    with pytest.raises(conversion.AttachmentConversionError, match="encrypted"):
        _document(monkeypatch, raw)         # today's refusal, from extract_document, unchanged and not hidden by the reader


def test_a_pdf_over_the_output_limit_refuses_as_today(monkeypatch):
    monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", 40)
    with pytest.raises(conversion.AttachmentConversionError, match="output limit"):
        _document(monkeypatch, _pdf(PLAIN))


def test_other_formats_have_no_pages_and_internal_columns_skip_the_reader(monkeypatch):
    async def never(raw, name):
        raise AssertionError("the reader must not run for a CSV")
    csv = b"SKU,Name\n1,Switch\n"
    name, text, pages = _document(monkeypatch, csv, "text/csv")
    assert (name, text, pages) == ("artifact.csv", csv.decode(), None)
    monkeypatch.setattr(host, "knowledge_pages", never)
    name, text, pages = _document(monkeypatch, csv, "text/csv", internal_columns=("Name",))
    assert pages is None and "Name" not in text


# ---- DOCX --------------------------------------------------------------------------------------------------------------

DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def test_docx_headings_come_beside_an_unchanged_text(monkeypatch):
    body = _para("Intro", "H1") + _para("Body text") + _para("Table 1: prices", "Cap") + _para(PERSIAN + " دنیا", "H1")
    raw = _docx(body, STYLES)
    name, text, pages = _document(monkeypatch, raw, DOCX_MEDIA)
    assert text == _run(extract_document(raw, "artifact.docx")) == "Intro\nBody text\nTable 1: prices\n" + PERSIAN + " دنیا\n"
    assert pages.headings == ((1, "Intro"), (1, PERSIAN + " دنیا")), "the caption based on heading 1 is not a heading"


def test_a_docx_heading_that_is_not_in_the_text_drops_the_pages(monkeypatch):
    async def invented(raw, name):
        return conversion.KnowledgePages("docx", headings=((1, "Not in the document"),))
    monkeypatch.setattr(host, "knowledge_pages", invented)
    name, text, pages = _document(monkeypatch, _docx(_para("Intro", "H1"), STYLES), DOCX_MEDIA)
    assert pages is None and text == "Intro\n"
    async def reordered(raw, name):
        return conversion.KnowledgePages("docx", headings=((1, "Two"), (1, "One")))
    monkeypatch.setattr(host, "knowledge_pages", reordered)
    name, text, pages = _document(monkeypatch, _docx(_para("One", "H1") + _para("Two", "H1"), STYLES), DOCX_MEDIA)
    assert pages is None, "headings out of the text's order do not agree"
