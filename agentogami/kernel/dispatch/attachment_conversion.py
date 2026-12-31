"""Private, bounded attachment conversion (D100; no storage or publication).

Limits: D100/reference's 25 MiB input, 1,000 PDF pages, 30 seconds and two
workers. Manager-approved NET-NEW working bounds are 25 MiB complete normalized
UTF-8 output, 25 MiB total expanded DOCX members, and 1,000 DOCX members.
Excess refuses the entire conversion; no preview is presented as complete text.

R2: `knowledge_pages` is a knowledge-only second reading of the original
bytes (PDF pages and bookmarks, DOCX heading styles) with the same limits and its own one-slot semaphore. It changes nothing a chat
attachment, `read_artifact` or the stored upload text shows; CONVERTER_VERSION stays "2".
"""

from __future__ import annotations

import asyncio
import io
import itertools
import re
import struct
import weakref
import zipfile
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any
from xml.etree import ElementTree as ET

CONVERTER_VERSION = "2"
MAX_INPUT_BYTES = 25 * 1024 * 1024
MAX_OUTPUT_BYTES = 25 * 1024 * 1024
MAX_DOCX_EXPANDED_BYTES = 25 * 1024 * 1024
MAX_DOCX_MEMBERS = 1000
MAX_PDF_PAGES = 1000
# 120 s is NET-NEW (docs/REFERENCE-PARAMETERS.md "Attachments"). The value it replaces, 30 s, was OBSERVED in reference (the same timeout for queue
# acquisition and for extraction). Measured on this server, 2026-11-03: a 5.6 MB Persian PDF of 790,000 characters took 19.9 s to extract, and
# a smaller production server is slower, so 30 s would refuse long Persian PDFs.
# DECISION-NEEDED: conversion runs INSIDE the upload request (`AttachmentService.ingest` -> `convert_attachment`, called by the route in
# `hosts/attachments.py`), and Cloudflare cuts a request unanswered after 100 s (error 524) before this 120 s limit fires. A long Persian PDF takes
# 15 to 20 s here (19.9 s for 5.6 MB and 790,000 characters) and more on production's smaller server, so one file can approach 90 s there. Studio
# therefore sends ONE file per request (eight documents, about 51 MB, would otherwise add up to well over 100 s); other API clients may
# still send up to 4 or 8 files in one request and add their times. Moving conversion out of the request (accept the bytes, convert later, poll)
# is a design change beyond this timeout.
_EXTRACTION_TIMEOUT_SECONDS = 120.0
_EXTRACTION_CONCURRENCY = 2
_EXTRACTION_SEMAPHORES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# R2, NET-NEW (docs/REFERENCE-PARAMETERS.md "Knowledge page reader"): the ingest's re-read has ONE slot of its own, so it never
# takes one of the two an upload converts in (an upload request is cut by Cloudflare at 100 s); the read's timeout is the converter's.
_KNOWLEDGE_PAGES_CONCURRENCY = 1
# R2, NET-NEW: how long an ingest waits for that one slot. A re-read that timed out keeps the slot until its thread ends, so a long
# wait would hold up every later ingest of the process by up to the read timeout; the pages are optional, so the ingest gives up
# after this and goes on without them.
_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS = 5.0
_KNOWLEDGE_PAGES_SEMAPHORES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# The background OCR worker's re-read of an original (hosts/knowledge_ocr.py) has ONE slot of its OWN, so a client's
# ingest never waits on it (a 400-page PDF read for OCR would otherwise make every upload meanwhile lose its pages and sections).
_OCR_PAGES_SEMAPHORES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# R2, NET-NEW: most bookmarks (PDF) or headings (DOCX) one document gives; more gives none, never a cut-off outline.
MAX_KNOWLEDGE_OUTLINE_ENTRIES = 5000
# NET-NEW (docs/REFERENCE-PARAMETERS.md "Knowledge page reader"): a run of PDF text whose baseline lies this share of the font size above or below
# the run before it is raised or lowered against it (a footnote number is about 0.35, the smallest index TeX writes about 0.11).
_MOVED_BASELINE_SHARE = 0.1
_RIGHT_TO_LEFT = re.compile("[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]")
_MEDIA_TYPES = {
    "txt": "text/plain", "md": "text/markdown", "csv": "text/csv",
    "json": "application/json", "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_PDF_COVERAGE_PREFIX = "[EXTRACTION COVERAGE WARNING: "


class AttachmentConversionError(ValueError):
    """A complete, supported extraction could not be produced."""


class AttachmentHasNoText(AttachmentConversionError):
    """The file was read and holds no text (the knowledge ingest records it as `blank`)."""


class PdfProbablyScanned(AttachmentHasNoText):
    """A PDF none of whose pages has a text layer: a scan (recorded as `scanned-no-text`)."""


@dataclass(frozen=True, slots=True)
class ConvertedAttachment:
    text: str
    media_type: str
    format: str
    converter_version: str


@dataclass(frozen=True, slots=True)
class KnowledgePages:
    """What the knowledge ingest learns from a second reading of a document (R2). `pages` and `bookmarks` are PDF only,
    `headings` DOCX only. Page texts are the converter's own (`_pdf_pages`), still holding pypdf's U+0000 word spaces.

    R4 DECISION: `pages` leave out `lead`, the converter's coverage note ("[EXTRACTION COVERAGE WARNING: ...]" for pages with no text,
    i.e. a scan), which the stored text and today's first chunk carry. The cleaned text R3 returns is built from `pages` alone, so it has
    no scan warning, and no offset shifts. The ingest keeps the note in the anatomy (`coverage_note`, capped) and shows it on the first
    chunk's header line (`hosts/knowledge._structure_input`, `ingest.chunk_structured`), so a search still tells that pages were unreadable.

    `nul_share` is the share of U+0000 in the pages as read, set by the ingest (`hosts/knowledge._agreeing`) just before it replaces
    them by spaces; R3 takes it for `signals.nul_share`, since the pages it sees no longer hold any."""
    format: str
    pages: tuple[str, ...] = ()
    bookmarks: tuple[tuple[str, int, int], ...] = ()    # (title, level from 1, 1-based page)
    headings: tuple[tuple[int, str], ...] = ()          # (level 1 to 3, text), in document order
    nul_share: float = 0.0

    @property
    def lead(self) -> str:
        """What `_convert_sync` puts before the joined pages: the coverage note, and one LF when the first page itself starts
        like a note (version 2 reserves that prefix for the converter)."""
        body = "\n".join(self.pages)
        return _pdf_coverage_note(list(self.pages)) + ("\n" if body.startswith(_PDF_COVERAGE_PREFIX) else "")

    @property
    def text(self) -> str:
        """The PDF text exactly as `convert_attachment` makes it, before the ingest reads U+0000 as a space."""
        return self.lead + "\n".join(self.pages)


def attachment_format(filename: str) -> str:
    """Return the stable format before conversion, for the source dedup key."""
    suffix = PurePath(filename).suffix.lower().lstrip(".")
    if suffix not in _MEDIA_TYPES:
        raise AttachmentConversionError("Unsupported attachment format")
    return suffix


# What a file's first bytes must say for its name (`check_content`). A PDF's header may follow a few bytes of junk, and readers look
# for it in the first 1,024 bytes (PROPOSED, docs/REFERENCE-PARAMETERS.md "Attachments": the window the PDF reference's
# implementation notes give for Acrobat); a DOCX is a ZIP, whose first local file header starts the file.
_PDF_MAGIC = b"%PDF-"
PDF_HEADER_WINDOW = 1024
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_UTF8_BOM = b"\xef\xbb\xbf"


def check_content(data: bytes, format: str) -> None:
    """The file's bytes match the format its name gives, before any parser reads them: a PDF holds the PDF header in its first
    `PDF_HEADER_WINDOW` bytes, a DOCX starts as a ZIP, and a text format (txt, md, csv, json) is valid UTF-8 that does not start as a
    PDF or a ZIP (a document renamed to a text name would reach the model as its raw bytes). A program or any other file under a
    document's name is refused here; no file is ever run. The message names the format only, never a byte of the file."""
    if format == "pdf":
        if _PDF_MAGIC not in data[:PDF_HEADER_WINDOW]:
            raise AttachmentConversionError("PDF is corrupt or invalid")
    elif format == "docx":
        if not data.startswith(_ZIP_MAGICS[0]):
            raise AttachmentConversionError("DOCX is corrupt or invalid")
    else:
        head = data[len(_UTF8_BOM):] if data.startswith(_UTF8_BOM) else data
        if head.lstrip()[:len(_PDF_MAGIC)] == _PDF_MAGIC or head.startswith(_ZIP_MAGICS):
            raise AttachmentConversionError("The file is a PDF or ZIP under a text name")
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AttachmentConversionError("Attachment text is not valid UTF-8") from exc


def _normalized(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _complete_text(text: str) -> str:
    text = _normalized(text)
    if len(text.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise AttachmentConversionError("Attachment exceeds normalized UTF-8 output limit")
    if not text.strip():
        raise AttachmentHasNoText("Attachment contains no extractable text")
    return text



def _decrypt_with_empty_password(reader: object) -> bool:
    from pypdf import PasswordType

    try:
        return getattr(reader, "decrypt")("") != PasswordType.NOT_DECRYPTED
    except Exception:
        return False



def _name_fonts_again(operations: list) -> list:
    """The page's drawing operations, with the current font named again before a text matrix of another scale. Naming a font again draws
    nothing else, but pypdf gives its text callback a new run there: many reports set a footnote number by the matrix alone."""
    named, font, scale, saved = [], None, None, []
    for operands, operator in operations:
        if operator == b"Tf":
            font = operands
        elif operator == b"q":
            saved.append(font)
        elif operator == b"Q" and saved:
            font = saved.pop()
        elif operator == b"Tm":
            if font is not None and scale not in (None, operands[:4]):
                named.append((font, b"Tf"))
            scale = operands[:4]
        named.append((operands, operator))
    return named


def _page_runs(page: Any, *, split: bool) -> tuple[str, list[tuple[str, float, float]]]:
    """The page's text as pypdf reads it, and its runs: text, baseline, font size on the page (0: not upright)."""
    from pypdf.generic import ContentStream, NameObject

    runs: list[tuple[str, float, float]] = []

    def run(part, cm, tm, _font, size):
        if part:
            across, height = tm[0] * cm[1] + tm[1] * cm[3], tm[2] * cm[1] + tm[3] * cm[3]
            runs.append((part, tm[4] * cm[1] + tm[5] * cm[3] + cm[5], size * height if abs(across) < 1e-3 * height else 0.0))

    def text() -> str:
        return page.extract_text(extraction_mode="plain", visitor_text=run) or ""

    if not split or "/Contents" not in page:
        return text(), runs
    key, original = NameObject("/Contents"), page.raw_get("/Contents")
    try:
        content = ContentStream(original.get_object(), page.pdf, "bytes")
    except (AttributeError, KeyError):   # pypdf reads such a page as an empty one
        return text(), runs
    content.operations = _name_fonts_again(content.operations)
    page[key] = content
    try:
        return text(), runs
    finally:
        page[key] = original   # the reader keeps its pages: a parsed content stream must not stay with each


def _page_text(page: Any) -> str:
    """The page's text as pypdf reads it, with one space between two numbers that stand on different baselines.

    pypdf joins a raised or lowered number to the number beside it when no gap lies between them, so a value with a footnote number read
    as another value (1,250 with footnote 1 as 1,2501). Only digits get the space: an index of a letter or a unit (x1, km2) reads right
    joined. Left as pypdf reads them: rotated text, and a number of the same size raised without a new font or matrix scale."""
    text, runs = _page_runs(page, split=True)
    if _RIGHT_TO_LEFT.search(text):
        text, runs = _page_runs(page, split=False)   # pypdf puts right-to-left text in order run by run, so a run is not split there
    if "".join(part for part, _, _ in runs) != text:
        return text
    spaced = []
    for (before, line, size), (after, next_line, next_size) in itertools.pairwise([("", 0.0, 0.0), *runs]):
        if (size > 0 and next_size > 0 and abs(next_line - line) >= _MOVED_BASELINE_SHARE * max(size, next_size)
                and re.search(r"\d[.,]?\Z", before) and re.match(r"\d", after)):
            spaced.append(" ")
        spaced.append(after)
    return "".join(spaced)


def _pdf_pages(raw: bytes, *, bookmarks: bool = False) -> tuple[list[str], tuple[tuple[str, int, int], ...]]:
    """The per-page texts of a PDF, and with `bookmarks` its outline. ONE reading of the page loop for the converter and for the
    knowledge page reader (R2), so the reader's pages cannot drift from the text the converter joins from them."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted and not _decrypt_with_empty_password(reader):
            raise AttachmentConversionError("PDF is encrypted or password protected")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise AttachmentConversionError("PDF exceeds page limit")
        parts: list[str] = []
        size = 0
        for page in reader.pages:
            # Plain mode retains logical RTL order. Unlike
            # its preview path, any broken page refuses a partial success.
            text = _normalized(_page_text(page)).strip()
            size += len(text.encode("utf-8")) + (1 if parts else 0)
            if size > MAX_OUTPUT_BYTES:
                raise AttachmentConversionError("Attachment exceeds normalized UTF-8 output limit")
            parts.append(text)
        if not "\n".join(parts).strip():
            raise PdfProbablyScanned(
                "PDF contains no extractable text and is probably scanned. This version can't read it.")
        return parts, (_pdf_bookmarks(reader, len(parts)) if bookmarks else ())
    except AttachmentConversionError:
        raise
    except Exception as exc:
        # Diagnostics never include parser messages or document bytes.
        raise AttachmentConversionError("PDF is corrupt or invalid") from exc


def _pdf_text(raw: bytes) -> tuple[str, str]:
    parts, _ = _pdf_pages(raw)
    return "\n".join(parts), _pdf_coverage_note(parts)


def _pdf_bookmarks(reader: object, page_count: int) -> tuple[tuple[str, int, int], ...]:
    """(title, level, 1-based page) of the PDF's bookmarks in document order; never raises. An outline pypdf cannot read (or that
    ends in its own entry/depth limit), one with more than MAX_KNOWLEDGE_OUTLINE_ENTRIES entries, or any failure gives none: a
    cut-off outline would read as the document's whole structure. pypdf itself breaks a cyclic /Next chain (a visited set)."""
    try:
        found: list[tuple[str, int, int]] = []
        seen = 0
        stack = [(iter(getattr(reader, "outline")), 1)]
        while stack:
            iterator, level = stack[-1]
            item = next(iterator, None)
            if item is None:
                stack.pop()
                continue
            if isinstance(item, list):
                if len(stack) > 100:
                    return ()
                stack.append((iter(item), level + 1))
                continue
            seen += 1
            if seen > MAX_KNOWLEDGE_OUTLINE_ENTRIES:
                return ()
            title = " ".join(str(getattr(item, "title", "") or "").split())
            number = getattr(reader, "get_destination_page_number")(item)
            if title and isinstance(number, int) and 0 <= number < page_count:
                found.append((title, level, number + 1))
        return tuple(found)
    except Exception:
        return ()


# Ported from hermes-agent@0a374d167 tools/read_extract.py:_gap_map;
# retain its 20-range bound and omitted-range/page counts, without context snippets.
def _gap_map(empty: list[int]) -> str:
    runs = [list(g) for _k, g in itertools.groupby(enumerate(empty), lambda e: e[1] - e[0])]
    ranges = [(run[0][1], run[-1][1]) for run in runs]
    shown = [str(start) if start == end else f"{start}-{end}" for start, end in ranges[:20]]
    if len(ranges) > 20:
        pages = sum(end - start + 1 for start, end in ranges[20:])
        shown.append(f"... ({len(ranges) - 20} more gaps, {pages} pages)")
    return ", ".join(shown)


# Adapted from hermes-agent@0a374d167 tools/read_extract.py:_pdf_coverage_note
# and its 20-character / 2-page / 20-percent / 10-page thresholds.
# Page text is already available from bounded pypdf extraction; no OCR advice.
def _pdf_coverage_note(texts: list[str]) -> str:
    empty = [page for page, text in enumerate(texts, 1) if len(text.strip()) < 20]
    count = len(empty)
    if count < 2 or (count / len(texts) < 0.2 and count < 10):
        return ""
    return (f"{_PDF_COVERAGE_PREFIX}{count} of {len(texts)} pages have little or no readable text. "
            f"Pages {_gap_map(empty)} are probably scanned. This version can't read them.]\n")


# Small ZIP-format preflight: ZipFile allocates one ZipInfo per actual central
# record, regardless of EOCD's claimed count. Scan the bounded input first.
# ZIP64, multi-volume, encryption and methods other than store/deflate refuse.
_END = struct.Struct("<4s4H2LH")
_CENTRAL = struct.Struct("<4s6H3L5H2L")


def _docx_preflight(raw: bytes) -> None:
    lower = max(0, len(raw) - 65535 - _END.size)
    end = raw.rfind(b"PK\x05\x06", lower)
    # Match ZipFile's last-signature selection exactly. Falling back to an
    # earlier valid EOCD could validate a different directory than it parses.
    if end < 0 or end + _END.size > len(raw):
        raise AttachmentConversionError("DOCX ZIP directory is invalid")
    fields = _END.unpack_from(raw, end)
    if end + _END.size + fields[7] != len(raw):
        raise AttachmentConversionError("DOCX ZIP directory is invalid")
    _, disk, start_disk, this_count, declared_count, size, offset, _ = fields
    if (disk or start_disk or this_count != declared_count or declared_count == 65535
            or size == 0xffffffff or offset == 0xffffffff
            or raw[max(0, end - 20):end - 16] == b"PK\x06\x07"
            or offset + size != end):
        raise AttachmentConversionError("DOCX ZIP64 or multi-volume directory is unsupported")
    count = expanded = 0
    names: set[str] = set()
    position = offset
    while position < end:
        if position + _CENTRAL.size > end:
            raise AttachmentConversionError("DOCX ZIP directory is invalid")
        record = _CENTRAL.unpack_from(raw, position)
        (signature, _, version, flags, method, _, _, _, compressed, uncompressed,
         name_size, extra_size, comment_size, member_disk, _, _, local_offset) = record
        count += 1
        if count > MAX_DOCX_MEMBERS:
            raise AttachmentConversionError("DOCX exceeds member limit")
        if (signature != b"PK\x01\x02" or version >= 45 or member_disk
                or compressed == 0xffffffff or uncompressed == 0xffffffff
                or local_offset == 0xffffffff or flags & ~0x080e or method not in (0, 8)):
            raise AttachmentConversionError("DOCX ZIP member is invalid or unsupported")
        next_position = position + _CENTRAL.size + name_size + extra_size + comment_size
        if next_position > end or local_offset >= offset:
            raise AttachmentConversionError("DOCX ZIP directory is invalid")
        name_start = position + _CENTRAL.size
        name_bytes = raw[name_start:name_start + name_size]
        name = name_bytes.decode("utf-8" if flags & 0x800 else "cp437")
        if not name or "\0" in name or name in names:
            raise AttachmentConversionError("DOCX ZIP member name is invalid or duplicated")
        names.add(name)
        extra = name_start + name_size
        extra_end = extra + extra_size
        while extra < extra_end:
            if extra + 4 > extra_end:
                raise AttachmentConversionError("DOCX ZIP extra field is invalid")
            kind, length = struct.unpack_from("<HH", raw, extra)
            extra += 4 + length
            if kind == 1 or extra > extra_end:
                raise AttachmentConversionError("DOCX ZIP64 or malformed extra field is unsupported")
        expanded += uncompressed
        if expanded > MAX_DOCX_EXPANDED_BYTES:
            raise AttachmentConversionError("DOCX exceeds expanded member limit")
        position = next_position
    if count != declared_count:
        raise AttachmentConversionError("DOCX ZIP member count is invalid")


class _NoDoctype(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str, system: str) -> None:
        # Parser callback handles UTF-16 too; a byte substring guard does not.
        raise AttachmentConversionError("DOCX XML document types and entities are unsupported")


def _docx_parts(raw: bytes, wanted: tuple[str, ...]) -> dict[str, bytes]:
    """The named members of a DOCX after the ZIP preflight, every member counted against the expanded-size limit (read or not).
    ONE reading for the converter and for the knowledge page reader (R2), so neither can take a looser limit."""
    _docx_preflight(raw)
    found: dict[str, list[bytes]] = {}
    total = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for member in archive.infolist():
            pieces: list[bytes] = []
            with archive.open(member) as stream:
                while True:
                    chunk = stream.read(min(1024 * 1024, MAX_DOCX_EXPANDED_BYTES - total + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOCX_EXPANDED_BYTES:
                        raise AttachmentConversionError("DOCX exceeds expanded member limit")
                    if member.filename in wanted:
                        pieces.append(chunk)
            if member.filename in wanted:
                found[member.filename] = pieces
    return {name: b"".join(pieces) for name, pieces in found.items()}


def _docx_text(raw: bytes) -> str:
    try:
        xml = _docx_parts(raw, ("word/document.xml",)).get("word/document.xml")
        if xml is None:
            raise AttachmentConversionError("DOCX required document XML is missing")
        root = ET.fromstring(xml, parser=ET.XMLParser(target=_NoDoctype()))
        # Ported from hermes-agent@0a374d167 tools/read_extract.py:_extract_docx.
        w = f"{{{_NS_W}}}"
        breaks = {f"{w}tab": "\t", f"{w}br": "\n", f"{w}cr": "\n"}
        parts: list[str] = []
        size = pending_newlines = 0
        previous_cr = False

        def append(fragment: str) -> None:
            nonlocal size, pending_newlines, previous_cr
            # Defer raw trailing LFs, matching Hermes's final rstrip before
            # normalization. Count CRLF across runs as one normalized byte.
            content = fragment.rstrip("\n")
            if content:
                newlines = pending_newlines - int(previous_cr and pending_newlines > 0)
                normalized = _normalized(content)
                if not pending_newlines and previous_cr and content.startswith("\n"):
                    normalized = normalized[1:]
                ends_cr = content.endswith("\r")
                added = newlines + len(normalized.encode("utf-8"))
                # Reserve the final LF unless it will pair with a trailing CR.
                if size + added + int(not ends_cr) > MAX_OUTPUT_BYTES:
                    raise AttachmentConversionError("Attachment exceeds normalized UTF-8 output limit")
                if newlines:
                    parts.append("\n" * newlines)
                parts.append(normalized)
                size += added
                pending_newlines = 0
                previous_cr = ends_cr
            pending_newlines += len(fragment) - len(content)

        for para in root.iter(f"{w}p"):
            # w:rt is the ruby (phonetic) guide, not document text.
            guide = {n for rt in para.iter(f"{w}rt") for n in rt.iter()}
            for node in para.iter():
                if node not in guide:
                    append((node.text or "") if node.tag == f"{w}t" else breaks.get(node.tag, ""))
            append("\n")
        return "".join(parts) + ("" if previous_cr else "\n")
    except AttachmentConversionError:
        raise
    except Exception as exc:
        raise AttachmentConversionError("DOCX is corrupt or invalid") from exc


# Style NAMES decide, never basedOn inheritance (spec agentic-rag 3.2: a table-caption style based on Heading 3 would otherwise make
# hundreds of captions headings). Word stores its built-in names in English whatever the interface language.
_HEADING_STYLES = {"title": 1, "heading 1": 1, "heading 2": 2, "heading 3": 3}


def _docx_headings(raw: bytes) -> tuple[tuple[int, str], ...]:
    try:
        parts = _docx_parts(raw, ("word/document.xml", "word/styles.xml"))
        xml, styles = parts.get("word/document.xml"), parts.get("word/styles.xml")
        if xml is None:
            raise AttachmentConversionError("DOCX required document XML is missing")
        w = f"{{{_NS_W}}}"
        levels: dict[str, int] = {}
        if styles is not None:
            for style in ET.fromstring(styles, parser=ET.XMLParser(target=_NoDoctype())).iter(f"{w}style"):
                name, style_id = style.find(f"{w}name"), style.get(f"{w}styleId")
                level = None if name is None else _HEADING_STYLES.get((name.get(f"{w}val") or "").strip().casefold())
                if level and style_id:
                    levels[style_id] = level
        if not levels:
            return ()
        root = ET.fromstring(xml, parser=ET.XMLParser(target=_NoDoctype()))
        breaks = {f"{w}tab": "\t", f"{w}br": "\n", f"{w}cr": "\n"}
        found: list[tuple[int, str]] = []
        for para in root.iter(f"{w}p"):
            style = para.find(f"{w}pPr/{w}pStyle")
            level = None if style is None else levels.get(style.get(f"{w}val") or "")
            if level is None:
                continue
            guide = {n for rt in para.iter(f"{w}rt") for n in rt.iter()}    # as _docx_text: the ruby guide is not text
            text = " ".join("".join((node.text or "") if node.tag == f"{w}t" else breaks.get(node.tag, "")
                                    for node in para.iter() if node not in guide).split())
            if text:
                found.append((level, text))
                if len(found) > MAX_KNOWLEDGE_OUTLINE_ENTRIES:
                    return ()
        return tuple(found)
    except AttachmentConversionError:
        raise
    except Exception as exc:
        raise AttachmentConversionError("DOCX is corrupt or invalid") from exc


def _convert_sync(data: bytes, format: str) -> ConvertedAttachment:
    check_content(data, format)
    note = ""
    if format == "pdf":
        text, note = _pdf_text(data)
    elif format == "docx":
        text = _docx_text(data)
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AttachmentConversionError("Attachment text is not valid UTF-8") from exc
    text = _complete_text(text)
    # Version 2 reserves the first-line prefix for converter-generated coverage.
    # Preserve a matching document line as content, with one leading LF, before
    # adding any real notice. Rendering must inspect this before removing NULs.
    if text.startswith(_PDF_COVERAGE_PREFIX):
        text = "\n" + text
    return ConvertedAttachment(_complete_text(note + text), _MEDIA_TYPES[format], format, CONVERTER_VERSION)



def _extraction_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _EXTRACTION_SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)
        _EXTRACTION_SEMAPHORES[loop] = semaphore
    return semaphore


async def convert_attachment(data: bytes, filename: str, *, timeout_s: float | None = None) -> ConvertedAttachment:
    """Convert off-loop; a cancelled/timed-out native thread keeps its slot.

    At most two workers per event loop; timeout covers both queue acquisition
    and extraction separately, as in reference. Cancellation never publishes data.
    `timeout_s` may only shorten the timeout (a live agent's visitor has a shorter one, hosts/widget_uploads.py).
    """
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    timeout = _EXTRACTION_TIMEOUT_SECONDS if timeout_s is None else min(float(timeout_s), _EXTRACTION_TIMEOUT_SECONDS)
    format = attachment_format(filename)
    if len(data) > MAX_INPUT_BYTES:
        raise AttachmentConversionError("Attachment exceeds input byte limit")
    semaphore = _extraction_semaphore()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise AttachmentConversionError("Attachment conversion could not start within timeout") from exc
    try:
        task = asyncio.create_task(asyncio.to_thread(_convert_sync, data, format))
    except BaseException:
        semaphore.release()
        raise

    def finished(worker: asyncio.Task) -> None:
        semaphore.release()
        # Observe errors after an abandoned await, avoiding an unhandled-task
        # diagnostic containing parser details. The awaiting caller still gets
        # the same typed exception when it remains attached.
        if not worker.cancelled():
            worker.exception()

    task.add_done_callback(finished)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise AttachmentConversionError("Attachment conversion did not finish within timeout") from exc


def _knowledge_pages_sync(raw: bytes, format: str) -> KnowledgePages:
    check_content(raw, format)   # the converter's own first check, so both refuse a file alike
    if format == "pdf":
        pages, bookmarks = _pdf_pages(raw, bookmarks=True)
        return KnowledgePages(format, pages=tuple(pages), bookmarks=bookmarks)
    return KnowledgePages(format, headings=_docx_headings(raw))


def _pages_semaphore(background: bool = False) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _OCR_PAGES_SEMAPHORES if background else _KNOWLEDGE_PAGES_SEMAPHORES
    semaphore = slots.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_KNOWLEDGE_PAGES_CONCURRENCY)
        slots[loop] = semaphore
    return semaphore


async def knowledge_pages(raw: bytes, filename: str, *, background: bool = False) -> KnowledgePages | None:
    """R2: the pages, bookmarks (PDF) or headings (DOCX) of a document for the knowledge ingest; None for any other format.

    Refuses exactly as the converter does (encryption, page limit, output bytes, corrupt files, input size) with a typed
    AttachmentConversionError that holds no document text. Off the event loop with the converter's timeout for the read, but on its
    own one-slot semaphore: an ingest's re-read never takes a slot an upload converts in, and a timed-out native thread keeps its
    slot until it ends, as in `convert_attachment`; the wait for that slot is short (`_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS`), so a
    stuck read costs the next ingests seconds, not minutes. The caller treats every failure as "no pages", never as a refusal.
    `background`: the OCR worker's read, on a slot of its own, so it never holds up an ingest's.
    """
    if not isinstance(raw, bytes):
        raise TypeError("data must be bytes")
    format = PurePath(filename).suffix.lower().lstrip(".")
    if format not in ("pdf", "docx"):
        return None
    if len(raw) > MAX_INPUT_BYTES:
        raise AttachmentConversionError("Attachment exceeds input byte limit")
    semaphore = _pages_semaphore(background)
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise AttachmentConversionError("Knowledge page read could not start within timeout") from exc
    try:
        task = asyncio.create_task(asyncio.to_thread(_knowledge_pages_sync, raw, format))
    except BaseException:
        semaphore.release()
        raise

    def finished(worker: asyncio.Task) -> None:
        semaphore.release()
        if not worker.cancelled():
            worker.exception()      # observed, so an abandoned read leaves no unhandled-task diagnostic with parser details

    task.add_done_callback(finished)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=_EXTRACTION_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise AttachmentConversionError("Knowledge page read did not finish within timeout") from exc
