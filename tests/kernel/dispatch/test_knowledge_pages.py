"""R2 (docs/refactor/rag/STUDY-2026-11.md 4.1): the knowledge-only page reader.

It gives knowledge ingest a document's pages, PDF bookmarks and DOCX headings from the original bytes, under the converter's
limits and its own one-slot semaphore. It must never change what a chat attachment or the stored upload text looks like.
Real in-memory PDFs (pypdf's writer) and DOCX files; no external calls.
"""

import asyncio
import hashlib
import io
import threading
import time
import zipfile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from agentogami.capabilities.knowledge.ingest import extract_document
from agentogami.kernel.dispatch import attachment_conversion as conversion

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

PLAIN = ["Alpha page one has enough text", "Beta page two has enough text", "Gamma page three has enough text"]
WITH_EMPTY = ["Alpha page one has enough text", "", "Gamma page three has enough text", "Delta page four has enough text",
              "Epsilon page five has enough text", "Zeta page six has enough text"]
NOTE = ["Readable report content here.", "", "", ""]
FORGED = ["[EXTRACTION COVERAGE WARNING: x] real text of the first page", "second page has real enough text"]
PERSIAN = "سلام"

# What the converter produced for these fixtures BEFORE R2 (recorded from the unchanged code, 2026-11-07): chat attachments
# and the stored upload text must stay byte for byte what they were.
BEFORE = {
    "plain": "Alpha page one has enough text\nBeta page two has enough text\nGamma page three has enough text",
    "empty": "Alpha page one has enough text\n\nGamma page three has enough text\nDelta page four has enough text\n"
             "Epsilon page five has enough text\nZeta page six has enough text",
    "note": "[EXTRACTION COVERAGE WARNING: 3 of 4 pages have little or no readable text. Pages 2-4 are probably scanned. "
            "This version can't read them.]\nReadable report content here.\n\n\n",
    "forged": "\n[EXTRACTION COVERAGE WARNING: x] real text of the first page\nsecond page has real enough text",
}
FIXTURES = {"plain": PLAIN, "empty": WITH_EMPTY, "note": NOTE, "forged": FORGED}


def _pdf(texts, *, outline=(), password=None):
    """`outline`: (title, 0-based page, depth) in document order; depth 0 is a top-level bookmark."""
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
    parents = []
    for title, number, depth in outline:
        del parents[depth:]
        item = writer.add_outline_item(title, number, parent=parents[-1] if parents else None)
        parents.append(item)
    if password is not None:
        writer.encrypt(password, owner_password="owner")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _docx(body, styles=None):
    document = f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'.encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", document)
        if styles is not None:
            archive.writestr("word/styles.xml", f'<w:styles xmlns:w="{W}">{styles}</w:styles>')
    return output.getvalue()


def _style(style_id, name, based_on=None):
    base = f'<w:basedOn w:val="{based_on}"/>' if based_on else ""
    return f'<w:style w:type="paragraph" w:styleId="{style_id}"><w:name w:val="{name}"/>{base}</w:style>'


def _para(text, style=None):
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"


STYLES = "".join([_style("Title", "Title"), _style("Heading1", "heading 1"), _style("Heading2", "heading 2"),
                  _style("Heading3", "heading 3"), _style("Heading4", "heading 4"),
                  _style("TableCaption", "Table Caption", based_on="Heading3"), _style("Normal", "Normal")])


def _run(coro):
    return asyncio.run(coro)


def _patch_page_texts(monkeypatch, texts):
    """Scripted pypdf output per page: the Persian-style U+0000 word spaces pypdf returns for some fonts."""
    from pypdf._page import PageObject
    monkeypatch.setattr(PageObject, "extract_text", lambda self, *a, **k: texts[self.page_number])


# ---- the contract: nothing a chat attachment or a stored text shows may change ------------------------------------------

@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_chat_attachment_output_is_byte_identical_to_before(name):
    result = _run(conversion.convert_attachment(_pdf(FIXTURES[name]), f"{name}.pdf"))
    assert result.text == BEFORE[name]
    assert result.converter_version == "2" == conversion.CONVERTER_VERSION


def test_docx_chat_attachment_output_is_byte_identical_to_before():
    body = _para("Report", "Title") + _para("Intro", "Heading1") + _para("Plain text") + _para("Table 1 caption", "TableCaption")
    result = _run(conversion.convert_attachment(_docx(body, STYLES), "r.docx"))
    assert result.text == "Report\nIntro\nPlain text\nTable 1 caption\n"
    assert result.converter_version == "2"


def test_extract_document_text_and_content_digest_are_what_they_were():
    """The ingest's hash input: sha256(title + LF + text). Pins keep matching because this does not move."""
    raw = _pdf(PLAIN)
    text = _run(extract_document(raw, "a.pdf"))
    assert text == BEFORE["plain"]
    assert hashlib.sha256(("a.pdf\n" + text).encode()).hexdigest() == hashlib.sha256(("a.pdf\n" + BEFORE["plain"]).encode()).hexdigest()


# ---- PDF pages ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_pages_join_to_the_converter_text(name):
    raw = _pdf(FIXTURES[name])
    info = _run(conversion.knowledge_pages(raw, f"{name}.pdf"))
    assert info.format == "pdf" and len(info.pages) == len(FIXTURES[name])
    assert info.text == BEFORE[name] == _run(conversion.convert_attachment(raw, "x.pdf")).text
    assert info.text == _run(extract_document(raw, "x.pdf"))


def test_the_coverage_note_and_the_forged_prefix_are_the_lead_not_a_page():
    note = _run(conversion.knowledge_pages(_pdf(NOTE), "n.pdf"))
    assert note.lead.startswith(conversion._PDF_COVERAGE_PREFIX) and note.pages[0] == "Readable report content here."
    assert note.text == note.lead + "\n".join(note.pages)
    forged = _run(conversion.knowledge_pages(_pdf(FORGED), "f.pdf"))
    assert forged.lead == "\n" and forged.pages[0].startswith(conversion._PDF_COVERAGE_PREFIX)


def test_an_empty_page_is_kept_so_page_numbers_stay_true():
    info = _run(conversion.knowledge_pages(_pdf(WITH_EMPTY), "e.pdf"))
    assert info.pages[1] == "" and len(info.pages) == 6


def test_persian_nul_word_spaces_stay_in_the_pages_and_join_as_the_product_does(monkeypatch):
    """pypdf returns U+0000 for the word space of some Persian PDFs. A page may START or END with one: the product strips each page
    first and replaces U+0000 only on the joined text, so the pages hold U+0000 and the join equals the product's text once the
    product's replacement is applied. (A replacement before the strip would drop a boundary space and differ.)"""
    texts = [f"\0{PERSIAN}\0دنیا\0 with enough text here\0", f"{PERSIAN}\0{PERSIAN} more than enough text on this page",
             "  third page with enough text to read in full  "]
    _patch_page_texts(monkeypatch, texts)
    raw = _pdf(["x", "x", "x"])
    info = _run(conversion.knowledge_pages(raw, "fa.pdf"))
    assert all("\0" in page for page in info.pages[:2]) and info.pages[0].startswith("\0")
    assert info.text.replace("\0", " ") == _run(extract_document(raw, "fa.pdf"))
    naive = "\n".join(t.replace("\0", " ").strip() for t in texts)
    assert naive != info.text.replace("\0", " "), "the order matters: a naive replacement is not the product's text"


# ---- refusals are the converter's --------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["invalid", "encrypted", "scanned", "pages", "output"])
def test_pdf_refusals_are_the_converters(kind, monkeypatch):
    data = {"invalid": lambda: b"private invalid bytes", "encrypted": lambda: _pdf(PLAIN, password="secret"),
            "scanned": lambda: _pdf(["", ""]), "pages": lambda: _pdf(PLAIN), "output": lambda: _pdf(PLAIN)}[kind]()
    if kind == "pages":
        monkeypatch.setattr(conversion, "MAX_PDF_PAGES", 2)
    if kind == "output":
        monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", 40)
    with pytest.raises(conversion.AttachmentConversionError) as reader:
        _run(conversion.knowledge_pages(data, "x.pdf"))
    with pytest.raises(conversion.AttachmentConversionError) as converter:
        _run(conversion.convert_attachment(data, "x.pdf"))
    assert str(reader.value) == str(converter.value)
    assert "private" not in str(reader.value) and "secret" not in str(reader.value)


def test_input_over_the_byte_limit_is_refused_and_other_formats_have_no_pages():
    with pytest.raises(conversion.AttachmentConversionError, match="input byte limit"):
        _run(conversion.knowledge_pages(b"0" * (conversion.MAX_INPUT_BYTES + 1), "big.pdf"))
    for name in ("a.txt", "a.md", "a.csv", "a.json", "a.xlsx", "a"):
        assert _run(conversion.knowledge_pages(b"plain, not a document", name)) is None


def test_a_broken_page_refuses_the_whole_read_as_in_the_converter(monkeypatch):
    from pypdf._page import PageObject
    original, calls = PageObject.extract_text, []
    def broken(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("private page failure")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(PageObject, "extract_text", broken)
    with pytest.raises(conversion.AttachmentConversionError, match="invalid") as caught:
        _run(conversion.knowledge_pages(_pdf(PLAIN), "a.pdf"))
    assert "private" not in str(caught.value)


# ---- bookmarks ---------------------------------------------------------------------------------------------------------

OUTLINE = [("Part A", 0, 0), ("Chapter 1", 1, 1), ("Section 1.1", 2, 2), ("Chapter 2", 3, 1), ("Part B", 4, 0)]


def test_a_nested_outline_gives_titles_levels_and_one_based_pages():
    info = _run(conversion.knowledge_pages(_pdf(PLAIN + PLAIN[:2], outline=OUTLINE), "o.pdf"))
    assert info.bookmarks == (("Part A", 1, 1), ("Chapter 1", 2, 2), ("Section 1.1", 3, 3), ("Chapter 2", 2, 4), ("Part B", 1, 5))


def test_a_document_without_bookmarks_has_none():
    assert _run(conversion.knowledge_pages(_pdf(PLAIN), "p.pdf")).bookmarks == ()


def test_the_bookmark_titles_are_cleaned_and_empty_ones_are_dropped():
    info = _run(conversion.knowledge_pages(_pdf(PLAIN, outline=[("  Intro \n to   it ", 0, 0), ("   ", 1, 0), (PERSIAN, 2, 0)]), "t.pdf"))
    assert info.bookmarks == (("Intro to it", 1, 1), (PERSIAN, 1, 3))


def test_an_outline_over_the_entry_cap_gives_no_bookmarks_and_no_error(monkeypatch):
    monkeypatch.setattr(conversion, "MAX_KNOWLEDGE_OUTLINE_ENTRIES", 4)
    info = _run(conversion.knowledge_pages(_pdf(PLAIN + PLAIN[:2], outline=OUTLINE), "o.pdf"))
    assert info.bookmarks == () and len(info.pages) == 5
    monkeypatch.setattr(conversion, "MAX_KNOWLEDGE_OUTLINE_ENTRIES", 5)
    assert len(_run(conversion.knowledge_pages(_pdf(PLAIN + PLAIN[:2], outline=OUTLINE), "o.pdf")).bookmarks) == 5


def test_the_entry_cap_is_a_documented_net_new_value():
    assert conversion.MAX_KNOWLEDGE_OUTLINE_ENTRIES == 5000
    text = open("docs/REFERENCE-PARAMETERS.md", encoding="utf-8").read()
    assert "MAX_KNOWLEDGE_OUTLINE_ENTRIES" in text and "knowledge_pages" in text


def test_an_unreadable_outline_gives_no_bookmarks_and_no_error(monkeypatch):
    from pypdf import PdfReader
    def unreadable(self):
        raise RuntimeError("private outline failure")
    monkeypatch.setattr(PdfReader, "outline", property(unreadable))
    info = _run(conversion.knowledge_pages(_pdf(PLAIN, outline=OUTLINE[:2]), "o.pdf"))
    assert info.bookmarks == () and info.text == BEFORE["plain"]


@pytest.mark.parametrize("damage", ["not-a-dictionary", "first-is-a-number", "cycle", "destination-missing"])
def test_a_malformed_outline_never_raises_and_never_hangs(damage):
    writer = PdfWriter(clone_from=io.BytesIO(_pdf(PLAIN, outline=OUTLINE[:3])))
    root = writer._root_object
    if damage == "not-a-dictionary":
        root[NameObject("/Outlines")] = NumberObject(5)
    elif damage == "first-is-a-number":
        root["/Outlines"][NameObject("/First")] = NumberObject(7)
    elif damage == "cycle":
        outlines = root["/Outlines"].get_object()
        first = outlines.raw_get("/First")
        outlines["/First"].get_object()[NameObject("/Next")] = first       # Part A is its own next
    else:
        for item_ref in (root["/Outlines"].get_object()["/First"],):
            item = item_ref.get_object()
            if "/Dest" in item:
                del item["/Dest"]
    output = io.BytesIO()
    writer.write(output)
    info = _run(asyncio.wait_for(conversion.knowledge_pages(output.getvalue(), "m.pdf"), 20))
    assert info.text == BEFORE["plain"] and isinstance(info.bookmarks, tuple)
    if damage in ("not-a-dictionary", "first-is-a-number"):
        assert info.bookmarks == ()
    assert len(info.bookmarks) <= conversion.MAX_KNOWLEDGE_OUTLINE_ENTRIES


# ---- DOCX headings -----------------------------------------------------------------------------------------------------

def test_docx_headings_come_from_style_names_levels_one_to_three_and_title():
    body = "".join([_para("The Report", "Title"), _para("One", "Heading1"), _para("Body text"), _para("One A", "Heading2"),
                    _para("One A i", "Heading3"), _para("Deeper", "Heading4"), _para("Back", "Heading1"), _para("Normal", "Normal")])
    info = _run(conversion.knowledge_pages(_docx(body, STYLES), "r.docx"))
    assert info.format == "docx" and info.pages == ()
    assert info.headings == ((1, "The Report"), (1, "One"), (2, "One A"), (3, "One A i"), (1, "Back"))


def test_a_caption_style_based_on_heading_3_is_not_a_heading():
    """The spec measured the Germany report: a table-title style based on Heading 3 would make 222 captions into headings."""
    body = _para("Real heading", "Heading3") + "".join(_para(f"Table {n}: prices", "TableCaption") for n in range(300))
    info = _run(conversion.knowledge_pages(_docx(body, STYLES), "c.docx"))
    assert info.headings == ((3, "Real heading"),)


def test_style_names_are_matched_by_name_not_by_id_or_case():
    styles = _style("Heading1", "Not A Heading") + _style("x7", "Heading 2") + _style("x8", "TITLE") + _style("x9", "heading 10")
    body = _para("A", "Heading1") + _para("B", "x7") + _para("C", "x8") + _para("D", "x9") + _para("E", "undeclared")
    assert _run(conversion.knowledge_pages(_docx(body, styles), "n.docx")).headings == ((2, "B"), (1, "C"))


def test_heading_text_is_collapsed_and_empty_headings_dropped_and_ruby_guides_ignored():
    body = ('<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Hello</w:t><w:tab/><w:t>  big </w:t><w:br/><w:t>world</w:t></w:r>'
            '<w:ruby><w:rt><w:r><w:t>guide</w:t></w:r></w:rt><w:rubyBase><w:r><w:t>base</w:t></w:r></w:rubyBase></w:ruby></w:p>'
            + _para("   ", "Heading1") + _para(PERSIAN + " دنیا", "Heading2"))
    info = _run(conversion.knowledge_pages(_docx(body, STYLES), "w.docx"))
    assert info.headings == ((1, "Hello big worldbase"), (2, PERSIAN + " دنیا"))


def test_a_docx_without_styles_has_no_headings_and_its_text_is_unchanged():
    body = _para("Only text", "Heading1")
    raw = _docx(body)
    assert _run(conversion.knowledge_pages(raw, "s.docx")).headings == ()
    assert _run(conversion.convert_attachment(raw, "s.docx")).text == "Only text\n"


def test_docx_heading_text_is_found_in_the_converters_text_and_the_text_is_unchanged():
    """The simplest choice (the study allows either): the reader returns only the heading list and never touches the text, so the
    equality is that the text `_docx_text` makes is the same with or without a heading read, and every heading is in it."""
    body = "".join([_para("The Report", "Title"), _para("One", "Heading1"), _para("Body one"), _para("One A", "Heading2"),
                    _para("Body two")])
    raw = _docx(body, STYLES)
    text = _run(conversion.convert_attachment(raw, "r.docx")).text
    assert text == conversion._docx_text(raw) == "The Report\nOne\nBody one\nOne A\nBody two\n"
    info = _run(conversion.knowledge_pages(raw, "r.docx"))
    assert info.format == "docx" and info.headings
    squashed = " ".join(text.split())
    assert all(title in squashed for _level, title in info.headings)
    assert _run(conversion.convert_attachment(raw, "r.docx")).text == text


@pytest.mark.parametrize("kind", ["truncated", "not-zip", "entities"])
def test_docx_refusals_are_the_converters(kind):
    raw = _docx(_para("x"), STYLES)
    if kind == "truncated":
        raw = raw[:-1]
    elif kind == "not-zip":
        raw = b"not a zip file"
    else:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("word/document.xml", '<!DOCTYPE d [<!ENTITY e "x">]><w:document xmlns:w="%s"><w:body/></w:document>' % W)
            archive.writestr("word/styles.xml", f'<w:styles xmlns:w="{W}">{STYLES}</w:styles>')
        raw = output.getvalue()
    with pytest.raises(conversion.AttachmentConversionError) as reader:
        _run(conversion.knowledge_pages(raw, "bad.docx"))
    with pytest.raises(conversion.AttachmentConversionError) as converter:
        _run(conversion.convert_attachment(raw, "bad.docx"))
    assert str(reader.value) == str(converter.value)


def test_docx_styles_member_obeys_the_expanded_size_limit(monkeypatch):
    raw = _docx(_para("x"), STYLES)
    monkeypatch.setattr(conversion, "MAX_DOCX_EXPANDED_BYTES", 200)
    with pytest.raises(conversion.AttachmentConversionError, match="expanded"):
        _run(conversion.knowledge_pages(raw, "big.docx"))


def test_more_headings_than_the_cap_give_no_headings_and_no_error(monkeypatch):
    monkeypatch.setattr(conversion, "MAX_KNOWLEDGE_OUTLINE_ENTRIES", 3)
    body = "".join(_para(f"H{n}", "Heading1") for n in range(4))
    assert _run(conversion.knowledge_pages(_docx(body, STYLES), "h.docx")).headings == ()
    body = "".join(_para(f"H{n}", "Heading1") for n in range(3))
    assert len(_run(conversion.knowledge_pages(_docx(body, STYLES), "h.docx")).headings) == 3


# ---- its own slot, its own bound ---------------------------------------------------------------------------------------

def test_the_readers_slot_is_one_and_separate_from_the_converters_two(monkeypatch):
    async def check():
        loop = asyncio.get_running_loop()
        started, release = asyncio.Queue(), threading.Event()
        def blocked(raw, format):
            loop.call_soon_threadsafe(started.put_nowait, format)
            assert release.wait(5), "test worker was not released"
            return conversion.KnowledgePages(format=format)
        monkeypatch.setattr(conversion, "_knowledge_pages_sync", blocked)
        monkeypatch.setattr(conversion, "_EXTRACTION_TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(conversion, "_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS", 0.1)
        first = asyncio.create_task(conversion.knowledge_pages(b"%PDF", "a.pdf"))
        try:
            await asyncio.wait_for(started.get(), 2)
            # an ingest re-read holds the reader's slot: an upload converts, both of its slots free
            assert (await conversion.convert_attachment(b"hello", "a.txt")).text == "hello"
            assert (await conversion.convert_attachment(b"hello", "b.txt")).text == "hello"
            # and a second re-read has one slot to wait for: it does not take an upload's
            with pytest.raises(conversion.AttachmentConversionError, match="could not start"):
                await conversion.knowledge_pages(b"%PDF", "b.pdf")
            assert conversion._pages_semaphore() is not conversion._extraction_semaphore()
            assert conversion._KNOWLEDGE_PAGES_CONCURRENCY == 1
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)
    asyncio.run(check())


def test_busy_converter_slots_do_not_block_the_reader(monkeypatch):
    """The other direction: two uploads converting must not stop an ingest from reading its pages."""
    async def check():
        semaphore = conversion._extraction_semaphore()
        await semaphore.acquire()
        await semaphore.acquire()
        try:
            info = await asyncio.wait_for(conversion.knowledge_pages(_pdf(PLAIN), "a.pdf"), 10)
            assert info.text == BEFORE["plain"]
        finally:
            semaphore.release()
            semaphore.release()
    asyncio.run(check())


def test_a_slow_read_times_out_with_a_typed_error_and_keeps_its_slot_until_the_thread_ends(monkeypatch):
    async def check():
        release = threading.Event()
        def slow(raw, format):
            assert release.wait(5)
            return conversion.KnowledgePages(format=format)
        monkeypatch.setattr(conversion, "_knowledge_pages_sync", slow)
        monkeypatch.setattr(conversion, "_EXTRACTION_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(conversion, "_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS", 0.05)
        with pytest.raises(conversion.AttachmentConversionError, match="within timeout"):
            await conversion.knowledge_pages(b"%PDF", "a.pdf")
        with pytest.raises(conversion.AttachmentConversionError, match="could not start"):
            await conversion.knowledge_pages(b"%PDF", "b.pdf")
        release.set()
        await asyncio.sleep(0.1)
        monkeypatch.setattr(conversion, "_knowledge_pages_sync", lambda raw, format: conversion.KnowledgePages(format=format))
        assert (await conversion.knowledge_pages(b"%PDF", "c.pdf")).format == "pdf"
    asyncio.run(check())


def test_a_held_slot_is_waited_for_only_a_few_seconds_not_for_the_read_timeout(monkeypatch):
    """Review fix: a timed-out re-read keeps the one slot, and the wait for it was the converter's 120 s, so every later ingest of
    the process could wait that long. The wait has its own short bound (NET-NEW, 5 s), and the read keeps the converter's."""
    assert 0 < conversion._KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS <= 10
    assert conversion._KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS < conversion._EXTRACTION_TIMEOUT_SECONDS

    async def check():
        semaphore = conversion._pages_semaphore()
        await semaphore.acquire()                                   # the slot is held by a read that timed out
        monkeypatch.setattr(conversion, "_EXTRACTION_TIMEOUT_SECONDS", 30.0)
        monkeypatch.setattr(conversion, "_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS", 0.1)
        started = time.perf_counter()
        try:
            with pytest.raises(conversion.AttachmentConversionError, match="could not start"):
                await conversion.knowledge_pages(_pdf(PLAIN), "a.pdf")
        finally:
            semaphore.release()
        assert time.perf_counter() - started < 5
    asyncio.run(check())
