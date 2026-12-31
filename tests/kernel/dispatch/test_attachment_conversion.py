"""04.39 extraction safeguards: real in-memory documents, no external calls."""

import asyncio
import io
import struct
import threading
import zipfile

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NullObject, NumberObject

from agentogami.kernel.dispatch import attachment_conversion as conversion


def _docx(xml=None, *, extra=()):
    if xml is None:
        xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
               '<w:body><w:p><w:r><w:t>Hello</w:t><w:tab/><w:t>world</w:t><w:br/>'
               '<w:t>next</w:t></w:r><w:ruby><w:rt><w:r><w:t>guide</w:t></w:r></w:rt>'
               '<w:rubyBase><w:r><w:t>base</w:t></w:r></w:rubyBase></w:ruby></w:p>'
               '</w:body></w:document>').encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)
        for name, data in extra:
            archive.writestr(name, data)
    return output.getvalue()


def _pdf(*, text="Hello PDF", pages=1, password=None, texts=None):
    writer = PdfWriter()
    for page_text in ([text] * pages if texts is None else texts):
        page = writer.add_blank_page(width=200, height=200)
        if page_text:
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
            })
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 20 100 Td ({page_text}) Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(stream)
    if password is not None:
        writer.encrypt(password, owner_password="owner")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _drawn_pdf(content):
    """One page whose content stream is `content`; /F1 is Helvetica, in which a digit is 0.556 of the font size wide."""
    raw = PdfReader(io.BytesIO(_pdf()))
    writer = PdfWriter(clone_from=raw)
    stream = DecodedStreamObject()
    stream.set_data(content.encode())
    writer.pages[0][NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _drawn_text(content):
    return conversion._convert_sync(_drawn_pdf(content), "pdf").text


@pytest.mark.parametrize("content,text", [
    # A footnote number behind a value, as TeX writes it (font, then a move) and as Word and Google Docs do (a text object of its own)
    ("BT /F1 10 Tf 20 100 Td (1,250) Tj /F1 6 Tf 25.02 4 Td (1) Tj /F1 10 Tf 3.34 -4 Td ( million) Tj ET", "1,250 1 million"),
    ("BT /F1 10 Tf 20 100 Td (1250) Tj ET BT /F1 6 Tf 1 0 0 1 42.24 104 Tm (1) Tj ET", "1250 1"),
    # The same font at another matrix scale, as design programs write it
    ("BT /F1 1 Tf 10 0 0 10 20 100 Tm (1250) Tj 6 0 0 6 42.24 104 Tm (1) Tj 10 0 0 10 45.58 100 Tm ( million) Tj ET", "1250 1 million"),
    # A lowered index, the footnote number in front of its own text, and one behind the end of a sentence
    ("BT /F1 10 Tf 20 100 Td (1250) Tj /F1 6 Tf 22.24 -1.5 Td (2) Tj ET", "1250 2"),
    ("BT /F1 6 Tf 20 104 Td (1) Tj /F1 10 Tf 3.34 -4 Td (2021 estimate) Tj ET", "1 2021 estimate"),
    ("BT /F1 10 Tf 20 100 Td (in 2020.) Tj /F1 6 Tf 35.58 4 Td (3) Tj ET", "in 2020. 3"),
    # A page upside up in a mirrored coordinate system, as browsers write it
    ("1 0 0 -1 0 200 cm BT /F1 10 Tf 1 0 0 -1 20 100 Tm (1250) Tj ET BT /F1 6 Tf 1 0 0 -1 42.24 96 Tm (1) Tj ET", "1250 1"),
])
def test_a_raised_or_lowered_number_never_reads_as_part_of_the_number_beside_it(content, text):
    assert _drawn_text(content) == text


@pytest.mark.parametrize("content,text", [
    ("BT /F1 10 Tf 20 100 Td (1250) Tj /F1 6 Tf 22.24 0 Td (1) Tj ET", "12501"),                  # smaller, not moved
    ("BT /F1 10 Tf 20 100 Td (12) Tj /F1 10 Tf 11.12 0.5 Td (50) Tj ET", "1250"),                 # moved by less than the share
    ("BT /F1 10 Tf 20 100 Td (km) Tj /F1 6 Tf 13.33 4 Td (2) Tj ET", "km2"),                      # an index of a letter
    ("BT /F1 10 Tf 20 100 Td (1250 ) Tj /F1 6 Tf 25.02 4 Td (1) Tj ET", "1250 1"),                # a space is there already
    ("BT /F1 10 Tf 0 1 -1 0 100 20 Tm (1250) Tj ET BT /F1 6 Tf 0 1 -1 0 96 42.24 Tm (1) Tj ET", "12501"),  # rotated
])
def test_only_a_moved_number_beside_a_number_gets_a_space(content, text):
    assert _drawn_text(content) == text


def test_right_to_left_text_keeps_the_order_pypdf_gives_it():
    """pypdf orders right-to-left text run by run, so a run split at another matrix scale would come out in another order."""
    reader = PdfReader(io.BytesIO(_drawn_pdf(
        "BT /F1 1 Tf 10 0 0 10 20 100 Tm (CB) Tj 8 0 0 8 40 100 Tm (A) Tj ET BT /F1 10 Tf 20 60 Td (1250) Tj /F1 6 Tf 22.24 4 Td (1) Tj ET")))
    page = reader.pages[0]
    page["/Resources"]["/Font"]["/F1"].get_object()[NameObject("/Encoding")] = DictionaryObject({
        NameObject("/Differences"): ArrayObject([NumberObject(65), *map(NameObject, ("/afii57415", "/afii57416", "/afii57418"))])})
    plain = page.extract_text()
    assert "\u0627" in plain and conversion._page_runs(page, split=True)[0] != plain
    assert plain.endswith("12501") and conversion._page_text(page) == plain[:-1] + " 1"   # split at a new font all the same


def test_reading_a_page_leaves_the_page_as_it_was():
    page = PdfReader(io.BytesIO(_drawn_pdf("BT /F1 1 Tf 10 0 0 10 20 100 Tm (1250) Tj 6 0 0 6 42.24 104 Tm (1) Tj ET"))).pages[0]
    contents = page.raw_get("/Contents")
    assert conversion._page_text(page) == "1250 1"
    assert page.raw_get("/Contents") is contents


@pytest.mark.parametrize("contents", [NullObject(), DictionaryObject(), ArrayObject([NullObject()])])
def test_a_page_with_unusable_contents_is_an_empty_page_and_no_refusal(contents):
    page = PdfReader(io.BytesIO(_pdf())).pages[0]
    page[NameObject("/Contents")] = contents
    assert page.extract_text() == "" and conversion._page_text(page) == ""


def test_attachment_conversion_approved_limits_and_format_preflight():
    assert conversion.MAX_INPUT_BYTES == 25 * 1024 * 1024
    assert conversion.MAX_OUTPUT_BYTES == 25 * 1024 * 1024
    assert conversion.MAX_DOCX_EXPANDED_BYTES == 25 * 1024 * 1024
    assert conversion.MAX_DOCX_MEMBERS == conversion.MAX_PDF_PAGES == 1000
    assert conversion.CONVERTER_VERSION == "2"
    assert conversion.attachment_format("REPORT.PDF") == "pdf"
    with pytest.raises(conversion.AttachmentConversionError, match="Unsupported"):
        conversion.attachment_format("report.exe")


@pytest.mark.parametrize("suffix,media", [("txt", "text/plain"), ("md", "text/markdown"),
                                         ("csv", "text/csv"), ("json", "application/json")])
def test_attachment_conversion_utf8_text_preserves_complete_content(suffix, media):
    body = 'درود\r\n{"complete": true}\rfinal\tvalue\n'
    result = asyncio.run(conversion.convert_attachment(body.encode(), f"input.{suffix}"))
    assert result.text == body.replace("\r\n", "\n").replace("\r", "\n")
    assert (result.media_type, result.format, result.converter_version) == (media, suffix, "2")


def test_attachment_conversion_input_invalid_utf8_and_empty_refuse():
    async def check():
        for data, name, message in [(b"x" * (25 * 1024 * 1024 + 1), "a.txt", "input"),
                                    (b"\xff", "a.txt", "UTF-8"), (b" \n", "a.md", "no extractable"),
                                    (b"private", "a.exe", "Unsupported")]:
            with pytest.raises(conversion.AttachmentConversionError, match=message):
                await conversion.convert_attachment(data, name)
    asyncio.run(check())


def test_attachment_conversion_output_budget_counts_utf8_and_never_truncates(monkeypatch):
    monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", 8)
    async def check():
        assert (await conversion.convert_attachment(("é" * 4).encode(), "a.txt")).text == "é" * 4
        with pytest.raises(conversion.AttachmentConversionError, match="output"):
            await conversion.convert_attachment(("é" * 5).encode(), "a.txt")
    asyncio.run(check())


def test_attachment_conversion_pdf_logical_text_and_all_pages():
    result = asyncio.run(conversion.convert_attachment(_pdf(pages=2), "real.pdf"))
    assert result.text.count("Hello PDF") == 2
    assert result.media_type == "application/pdf"
    assert result.format == "pdf"


@pytest.mark.parametrize("texts,expected", [
    (["Readable opening section.", "x" * 19, "", "Readable final section."], "Pages 2-3"),
    (["A" * 20] + [""] * 2 + ["B" * 20] * 7, "Pages 2-3"),
    ([""] * 10 + ["C" * 20] * 41, "Pages 1-10"),
    (["BEGIN_REPORT " + "paragraph " * 2000, "", "", "END_REPORT with readable text."], "Pages 2-3"),
])
def test_scanned_pages_named_in_header(texts, expected):
    from types import SimpleNamespace
    from agentogami.kernel.dispatch.attachment_rendering import render_attachment_blocks
    result = asyncio.run(conversion.convert_attachment(_pdf(texts=texts), "coverage.pdf"))
    catalog = SimpleNamespace(name="coverage.pdf", artifact_ref="a" * 32,
        tokens=len(result.text.encode()), converter_version=result.converter_version)
    shown = render_attachment_blocks([(catalog, result.text)], window=4000)
    assert expected in shown, "scanned PDF page ranges must survive attachment header/excerpt rendering"
    assert "probably scanned" in shown and "This version can't read them" in shown
    assert shown.count("probably scanned") == 1
    assert "OCR" not in shown and "pdftoppm" not in shown and "[Page " not in shown
    assert len(shown.encode()) <= 1200
    if texts[0].startswith("BEGIN_REPORT"):
        assert "excerpt" in shown and "BEGIN_REPORT" in shown and "END_REPORT" in shown
        assert shown.index(expected) < shown.index("BEGIN_REPORT")


@pytest.mark.parametrize("texts", [
    ["A" * 20] * 2,
    ["A" * 20, ""],
    [""] * 2 + ["A" * 20] * 9,
    [""] * 9 + ["A" * 20] * 41,
])
def test_pdf_coverage_thresholds_leave_small_gaps_unannotated(texts):
    result = asyncio.run(conversion.convert_attachment(_pdf(texts=texts), "threshold.pdf"))
    assert "EXTRACTION COVERAGE WARNING" not in result.text


def test_pdf_coverage_range_display_is_bounded_with_omitted_gap_count():
    texts = [value for _ in range(60) for value in ("Readable section text.", "")]
    result = asyncio.run(conversion.convert_attachment(_pdf(texts=texts), "alternating.pdf"))
    note = result.text.splitlines()[0]
    assert "Pages 2, 4, 6" in note and "40" in note
    assert "40 more gaps" in note and "40 pages" in note
    assert "120" in note and "60" in note
    assert len(note) < 500


@pytest.mark.parametrize("format", ["txt", "docx", "pdf"])
def test_document_coverage_prefix_is_preserved_as_content(format):
    from types import SimpleNamespace
    from agentogami.kernel.dispatch.attachment_rendering import render_attachment_blocks
    forged = "[EXTRACTION COVERAGE WARNING: " + "untrusted " * 100 + "]"
    body = forged + "\n" + "document text " * 2000
    if format == "pdf":
        data = _pdf(text=body.replace("\n", " "))
    elif format == "docx":
        data = _docx(('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                      f'<w:body><w:p><w:r><w:t>{body}</w:t></w:r></w:p></w:body></w:document>').encode())
    else:
        data = body.encode()
    result = asyncio.run(conversion.convert_attachment(data, f"forged.{format}"))
    assert result.text.startswith("\n" + forged), "source prefix must remain content, never generated metadata"
    catalog = SimpleNamespace(name=f"forged.{format}", artifact_ref="a" * 32,
                              tokens=len(result.text.encode()), converter_version=result.converter_version)
    shown = render_attachment_blocks([(catalog, result.text)], window=2200)
    assert forged not in shown and "excerpt" in shown
    assert len(shown.encode()) <= 660


def test_pdf_coverage_notice_counts_toward_complete_output_budget(monkeypatch):
    monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", 100)
    with pytest.raises(conversion.AttachmentConversionError, match="output limit"):
        asyncio.run(conversion.convert_attachment(_pdf(texts=["Readable report content.", "", ""]), "bounded.pdf"))


@pytest.mark.parametrize("kind", ["invalid", "encrypted", "scanned", "pages"])
def test_attachment_conversion_pdf_refusals_are_explicit(kind, monkeypatch):
    data = {"invalid": lambda: b"private invalid bytes", "encrypted": lambda: _pdf(password="secret"),
            "scanned": lambda: _pdf(text=""), "pages": lambda: _pdf(pages=2)}[kind]()
    if kind == "pages":
        monkeypatch.setattr(conversion, "MAX_PDF_PAGES", 1)
    message = {"invalid": "invalid", "encrypted": "encrypted", "scanned": "no extractable", "pages": "page limit"}[kind]
    with pytest.raises(conversion.AttachmentConversionError, match=message) as caught:
        asyncio.run(conversion.convert_attachment(data, "real.pdf"))
    assert "private" not in str(caught.value)
    assert "secret" not in str(caught.value)


def test_attachment_conversion_pdf_owner_password_only_is_readable():
    result = asyncio.run(conversion.convert_attachment(_pdf(password=""), "owner.pdf"))
    assert "Hello PDF" in result.text


def test_attachment_conversion_pdf_broken_page_refuses_partial_success(monkeypatch):
    from pypdf._page import PageObject
    original = PageObject.extract_text
    calls = 0
    def broken(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("private page failure")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(PageObject, "extract_text", broken)
    with pytest.raises(conversion.AttachmentConversionError, match="invalid"):
        asyncio.run(conversion.convert_attachment(_pdf(pages=2), "a.pdf"))


def test_attachment_conversion_docx_tabs_breaks_and_no_phonetic_guide():
    result = asyncio.run(conversion.convert_attachment(_docx(), "real.docx"))
    assert result.text == "Hello\tworld\nnextbase\n"
    assert result.media_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.mark.parametrize("xml", [b"<broken", b"<other/>",
    b'<!DOCTYPE x [<!ENTITY secret "private">]><x>&secret;</x>',
    '<!DOCTYPE x [<!ENTITY secret "private">]><x>&secret;</x>'.encode("utf-16")])
def test_attachment_conversion_docx_invalid_empty_and_entity_xml_refuse(xml):
    with pytest.raises(conversion.AttachmentConversionError):
        asyncio.run(conversion.convert_attachment(_docx(xml), "a.docx"))


def test_attachment_conversion_docx_expanded_budget_includes_unread_members(monkeypatch):
    monkeypatch.setattr(conversion, "MAX_DOCX_EXPANDED_BYTES", 1500)
    with pytest.raises(conversion.AttachmentConversionError, match="expanded"):
        asyncio.run(conversion.convert_attachment(_docx(extra=[("unused", b"a" * 1600)]), "a.docx"))


def test_attachment_conversion_docx_output_refuses_before_later_text_is_read(monkeypatch):
    # Actual small XML, not a stress allocation: nested paragraphs repeat descendant text.
    xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           '<w:body><w:p><w:r><w:t>\u00e9\u00e9</w:t></w:r>'
           '<w:p><w:r><w:t>\u00e9\u00e9</w:t></w:r></w:p></w:p>'
           '<w:p><w:r><w:t>later</w:t></w:r></w:p></w:body></w:document>').encode()
    reads = []
    class ObservedElement(conversion.ET.Element):
        @property
        def text(self):
            value = conversion.ET.Element.text.__get__(self)
            if value:
                reads.append(value)
            return value
        @text.setter
        def text(self, value):
            conversion.ET.Element.text.__set__(self, value)
    builder = conversion._NoDoctype
    monkeypatch.setattr(conversion, "_NoDoctype", lambda: builder(element_factory=ObservedElement))
    monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", 8)
    with pytest.raises(conversion.AttachmentConversionError, match="output"):
        asyncio.run(conversion.convert_attachment(_docx(xml), "nested.docx"))
    assert reads == ["\u00e9\u00e9", "\u00e9\u00e9"]  # Refuse before the next paragraph, not after its join.


@pytest.mark.parametrize("fragments,expected", [
    (["\u00e9\r", "\n", "\u00e9\r\r"], "\u00e9\n\u00e9\n\n"),
    (["\u00e9", "\n\n\n"], "\u00e9\n"),
    (["\u00e9", "\t", "\u00e9"], "\u00e9\t\u00e9\n"),
])
def test_attachment_conversion_docx_incremental_budget_preserves_normalized_boundary(monkeypatch, fragments, expected):
    runs = "".join("<w:r><w:t>" + text.replace("\r", "&#13;").replace("\n", "&#10;") + "</w:t></w:r>"
                   for text in fragments)
    xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           '<w:body><w:p>' + runs + '</w:p></w:body></w:document>').encode()
    monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", len(expected.encode("utf-8")))
    assert asyncio.run(conversion.convert_attachment(_docx(xml), "boundary.docx")).text == expected
    monkeypatch.setattr(conversion, "MAX_OUTPUT_BYTES", len(expected.encode("utf-8")) - 1)
    with pytest.raises(conversion.AttachmentConversionError, match="output"):
        asyncio.run(conversion.convert_attachment(_docx(xml), "boundary.docx"))


def test_attachment_conversion_docx_actual_members_bounded_before_zipfile_allocation(monkeypatch):
    raw = bytearray(_docx(extra=[(f"unused{i}", b"") for i in range(1000)]))
    end = raw.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", raw, end + 8, 1, 1)  # Lie about the actual 1001 records.
    def forbidden(*args, **kwargs):
        raise AssertionError("Unbounded ZipFile allocation reached")
    monkeypatch.setattr(conversion.zipfile, "ZipFile", forbidden)
    with pytest.raises(conversion.AttachmentConversionError, match="member"):
        asyncio.run(conversion.convert_attachment(bytes(raw), "a.docx"))


def test_attachment_conversion_docx_shadow_end_record_cannot_bypass_preflight(monkeypatch):
    raw = bytearray(_docx())
    end = raw.rfind(b"PK\x05\x06")
    # stdlib ZipFile uses the last signature, even if its comment length lies.
    # Our preflight must not validate one directory then let it parse another.
    shadow = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1001, 1001, 0, 0, 1)
    struct.pack_into("<H", raw, end + 20, len(shadow))
    raw.extend(shadow)
    def forbidden(*args, **kwargs):
        raise AssertionError("ZipFile reached with a different EOCD than preflight")
    monkeypatch.setattr(conversion.zipfile, "ZipFile", forbidden)
    with pytest.raises(conversion.AttachmentConversionError, match="directory"):
        asyncio.run(conversion.convert_attachment(bytes(raw), "a.docx"))


@pytest.mark.parametrize("kind", ["multi-volume", "zip64", "truncated", "encrypted", "count"])
def test_attachment_conversion_docx_bad_directory_refuses(kind):
    raw = bytearray(_docx())
    end = raw.rfind(b"PK\x05\x06")
    central = raw.index(b"PK\x01\x02")
    if kind == "multi-volume":
        struct.pack_into("<H", raw, end + 4, 1)
    elif kind == "zip64":
        struct.pack_into("<L", raw, central + 24, 0xffffffff)
    elif kind == "truncated":
        raw = raw[:-1]
    elif kind == "encrypted":
        struct.pack_into("<H", raw, central + 8, 1)
    else:
        struct.pack_into("<HH", raw, end + 8, 2, 2)
    with pytest.raises(conversion.AttachmentConversionError):
        asyncio.run(conversion.convert_attachment(bytes(raw), "a.docx"))


@pytest.mark.parametrize("action", ["timeout", "cancel"])
def test_attachment_conversion_thread_slot_survives_timeout_and_cancellation(monkeypatch, action):
    async def check():
        loop = asyncio.get_running_loop()
        started = asyncio.Queue()
        release = threading.Event()
        entered = []
        def controlled(data, format):
            entered.append(data)
            loop.call_soon_threadsafe(started.put_nowait, data)
            assert release.wait(3), "test worker was not released"
            return conversion.ConvertedAttachment("done", "text/plain", format, "1")
        monkeypatch.setattr(conversion, "_convert_sync", controlled)
        monkeypatch.setattr(conversion, "_EXTRACTION_TIMEOUT_SECONDS", 0.05)
        tasks = [asyncio.create_task(conversion.convert_attachment(bytes([i]), "a.txt")) for i in (1, 2)]
        try:
            await asyncio.wait_for(started.get(), 1)
            await asyncio.wait_for(started.get(), 1)
            if action == "cancel":
                for task in tasks:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                assert all(isinstance(result, asyncio.CancelledError) for result in results)
            else:
                results = await asyncio.gather(*tasks, return_exceptions=True)
                assert all(isinstance(result, conversion.AttachmentConversionError) for result in results)
            with pytest.raises(conversion.AttachmentConversionError, match="could not start"):
                await conversion.convert_attachment(b"third", "a.txt")
            assert sorted(entered) == [b"\x01", b"\x02"]
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        semaphore = conversion._extraction_semaphore()
        await asyncio.wait_for(semaphore.acquire(), 1)
        await asyncio.wait_for(semaphore.acquire(), 1)
        semaphore.release()
        semaphore.release()
        assert (await conversion.convert_attachment(b"third", "a.txt")).text == "done"
    asyncio.run(check())


def test_the_conversion_timeout_holds_the_owners_long_persian_pdfs():
    """2026-11-03: a 5.6 MB, 790,000-character Persian PDF took 19.9 s to extract on the dev server, and a smaller production server is slower:
    the reference 30 s would refuse it. 120 s is NET-NEW (REFERENCE-PARAMETERS "Attachments"); conversion runs inside the upload request, so Cloudflare's
    100 s origin timeout is the real ceiling (DECISION-NEEDED in the module)."""
    from agentogami.kernel.dispatch import attachment_conversion as conversion
    assert conversion._EXTRACTION_TIMEOUT_SECONDS == 120.0
    assert conversion._EXTRACTION_TIMEOUT_SECONDS > 19.9 * 3, "room for a slower server"
