"""04.85 / connections-knowledge 4-6; design 8.1/10.2: untrusted ingestion.

Discovery is bounded and advisory. Only a host-authenticated selection may feed
the separate ingest writer; no proposal or model-supplied confirm flag grants it.
"""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from bisect import bisect_right
from collections import OrderedDict
from html.parser import HTMLParser
from pathlib import PurePath
from typing import Awaitable, Callable, NamedTuple, Protocol
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree as ET

from agentogami.adapters.http.web import (WebPageMissing, WebRequestBlocked, WebRequestRefused, WebResponseNotText, checked_url,
    _PageText)
from agentogami.capabilities.knowledge.anatomy import (MAX_ANATOMY_BYTES, analyse_document, label_line, one_line,
    presentation_share)
from agentogami.capabilities.knowledge.outline import site_overview
from agentogami.capabilities.knowledge.text_normal import normalize_knowledge_text
from agentogami.kernel.dispatch.attachment_conversion import AttachmentHasNoText, PdfProbablyScanned, convert_attachment


MAX_DISCOVERED = 3000
MAX_ADDRESS = 2048          # the longest address the card and suggest_pages take (the view and the tool's argument limit)
MAX_REMEMBERED_PLANS = 32   # NET-NEW (05.59): runs whose last plan is kept for suggest_pages; 32 x 3,000 addresses of at most 2,048
                            # characters is under 200 MB worst case (about 2 MB for real addresses of ~70 characters)
MAX_SELECTED = 200
MAX_SITEMAPS = 50  # reference-connector-app crawler.py:MAX_SUB_SITEMAPS; global, not per recursion.
SITEMAP_PATHS = ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml", "/wp-sitemap.xml")
# G6: where a proposal's page list came from, in plain words (shown by the page-choice card and handed to the brain). These exact
# sentences are also in the Studio's fixed host sentences (ui/src/components/hostPhrases.ts) so a Persian reader sees Persian.
NOTE_OTHER_SITE = "The site's sitemap points to another site, so the pages were found by following links."
NOTE_UNUSABLE = "The site's sitemap could not be used, so the pages were found by following links."
NOTE_NO_SITEMAP = "The site has no sitemap, so the pages were found by following links."
USER_AGENT = "agentogami-crawler"


# -- why a source was skipped, as a fixed code the engine records (never an error's text, never the model's words) ---------
# Studio shows each code as a sentence (ui/src/components/knowledgeSkipReasons.ts); a code it does not know reads as the general one.
# The code comes from the refusal's TYPE (ours, raised where the engine saw what happened), never from matching its message.

class PageSkipped(WebRequestRefused):
    """A selected page the reader saw and left out, with its fixed `reason`: robots, redirected, not-found, unavailable, binary, blank."""
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


class DocumentRefused(ValueError):
    """An uploaded document the ingest refuses by its kind, with its fixed `reason`: unsupported-format, binary."""
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


class NoText(ValueError):
    """A source that holds no text once read (`reason` blank)."""
    reason = "blank"


_SKIP_TYPES = ((WebRequestBlocked, "blocked"), (WebPageMissing, "not-found"), (WebResponseNotText, "binary"),
               (PdfProbablyScanned, "scanned-no-text"), (AttachmentHasNoText, "blank"))


def skip_reason(error):
    """The fixed code of a source the ingest skipped because of `error`; an error with none is named by its class, as before ."""
    if isinstance(error, (PageSkipped, DocumentRefused, NoText)):
        return error.reason
    if isinstance(error, RendererUnavailable):
        return "renderer-unavailable"
    return next((reason for kind, reason in _SKIP_TYPES if isinstance(error, kind)), type(error).__name__)


def no_real_text(pages):
    """A document whose every page is under SCANNED_CHARS characters (the converter's own "probably scanned" test): what it
    holds is page numbers at most, and the converter's note, so it is never shown as read."""
    from agentogami.capabilities.knowledge.ocr_gate import scanned
    return bool(pages) and all(scanned(page) for page in pages)


# NET-NEW: a PDF whose text is more than 30% U+0000 is garbage, not a word gap; real Persian PDFs use U+0000 for the space at
# about 16% (Paper_6), so 30% is nearly twice the real case and a mostly-NUL file is still refused as binary.
MAX_NUL_RATIO = 0.30



async def extract_document(raw, filename, converted_text=None):
    """Reuse 's bounded off-loop pypdf/stdlib converters, never raw ZIPs.

    `converted_text`: the text an upload already converted and stored (`AttachmentService.ingest` keeps it as the attachment's
    text artifact, made by this same `convert_attachment`). When given, the document is not converted a second time; every check
    below still runs on it. A 5.6 MB Persian PDF takes about 20 s to convert, inside a tool call bounded at 30 s.

    """
    suffix = PurePath(filename).suffix.lower()
    if suffix not in (".txt", ".md", ".csv", ".docx", ".pdf"):
        raise DocumentRefused("unsupported-format", "Unsupported knowledge document format")
    if suffix in (".txt", ".md", ".csv") and b"\0" in raw:
        raise DocumentRefused("binary", "Knowledge document is binary")
    text = converted_text if converted_text is not None else (await convert_attachment(raw, filename)).text
    if suffix == ".pdf":
        # pypdf returns U+0000 for the word space of some Persian PDFs (the owner's Paper_6 has 11,149 of them, 16%): that is a
        # space, not binary content, so it is read as one here. Every other control character still fails the check below.
        # The converter joins the pages with no boundary left, so the ratio is taken over the whole text, not per page.
        if text and text.count("\0") / len(text) > MAX_NUL_RATIO:
            raise DocumentRefused("binary", "Knowledge document is binary")
        text = text.replace("\0", " ")
    if any(ord(char) < 32 and char not in "\n\t\r" for char in text):
        raise DocumentRefused("binary", "Knowledge document is binary")
    return text


CHUNK_BYTES = 1600     # 400 approximate tokens at 4 bytes per token (04.85): the most a chunk holds
OVERLAP_BYTES = 320    # 80 approximate tokens: the most of the chunk before it that a chunk repeats


def _size(text):
    return len(text.encode("utf-8"))


def _long_line_spans(line):
    """A line longer than a chunk, as (start, end) spans of at most CHUNK_BYTES that each repeat up to OVERLAP_BYTES of the one before.

    The only place text is cut inside a line. A piece ends after a space and the next begins at a word, when the line has one in the
    far half of the window; a line with no space (a long run of letters, a URL) is cut at the byte budget, as it always was.
    """
    spans, start = [], 0
    while True:
        end, used = start, 0
        while end < len(line) and used + _size(line[end]) <= CHUNK_BYTES:
            used += _size(line[end])
            end += 1
        if end < len(line):
            space = line.rfind(" ", start + (end - start) // 2, end)
            if space != -1:
                end = space + 1
        spans.append((start, end))
        if end >= len(line):
            return spans
        following, overlap = end, 0
        while following > start and overlap + _size(line[following - 1]) <= OVERLAP_BYTES:
            following -= 1
            overlap += _size(line[following])
        space = line.find(" ", following, end)
        following = space + 1 if space != -1 and following > start and line[following - 1] != " " else following
        start = max(following, start + 1)


def _long_line_pieces(line):
    """`_long_line_spans` as strings (`chunk_document`'s pieces); R4's structured chunker takes the spans."""
    return [line[start:end] for start, end in _long_line_spans(line)]


# Ported from openclaw@c074824a2 packages/memory-host-sdk/src/host/markdown-chunks.ts:chunkMarkdown, with changes.

def chunk_document(title, text):
    """400/80 approximate tokens, whole lines, with Unicode-safe overlap and no empty tail.

    Round 17 (G3 run 3): the chunk was a plain window of 1,600 bytes over the text, so it began and ended wherever the count ran out,
    in the middle of a table row or a word ("... `unknown`, nev"), and the advisor answered that "that row is cut off" and failed
    its easy case in all three evaluations. Ported from openclaw@c074824a2 markdown-chunks.ts:chunkMarkdown, which this function
    was already marked as: it packs whole LINES into a chunk until the next one would not fit, then carries the last lines (up to
    the overlap) into the next chunk, and cuts inside a line only when the line alone is longer than a chunk (`_long_line_pieces`).
    Changes: a rolling UTF8 byte budget (CHUNK_BYTES 1,600 / OVERLAP_BYTES 320, 4 bytes/token is the provider-independent estimate,
    never billed usage) instead of its weighted character estimate; the carried overlap is whole lines only (openclaw keeps the
    trailing slice of a wide line); no curated-entry mode.
    """
    # Persian search parity: presentation forms, Arabic yeh/kaf and tatweel fold to plain Persian letters BEFORE the text is cut,
    # sized and embedded (text_normal). The source's content hash is still taken over the raw text by the host.
    text, title = normalize_knowledge_text(text), normalize_knowledge_text(title)
    if not text.strip():
        raise NoText("Knowledge source contains no text")
    parts = _pack_lines(text)
    title = " ".join(title.replace("\0", "").split())[:120]
    return [f"{title}\nChunk {position} of {len(parts)}\n\n{part}"
            for position, part in enumerate(parts, 1)]


def _pack_lines(text):
    """`chunk_document`'s packing of an already normalised text: the bodies of its chunks, none empty."""
    parts, current, used, fresh = [], [], 0, False
    for line in text.split("\n"):
        size = _size(line) + 1
        if size > CHUNK_BYTES:
            if fresh:
                parts.append("\n".join(current))
            current, used, fresh = [], 0, False
            parts.extend(_long_line_pieces(line))
            continue
        if used + size > CHUNK_BYTES and fresh:
            parts.append("\n".join(current))
            # the carried lines and the incoming one share one budget
            window, carried, kept = min(OVERLAP_BYTES, CHUNK_BYTES - size), 0, []
            for earlier in reversed(current):
                if carried + _size(earlier) + 1 > window:
                    break
                kept.insert(0, earlier)
                carried += _size(earlier) + 1
            current, used, fresh = kept, carried, False
        if used + size > CHUNK_BYTES and not fresh:
            # nothing in this chunk is new text yet (carried overlap and blank lines only), so the flush above did not run: never grow
            # past the budget. A blank line is dropped; a text line makes room by dropping the oldest carried lines (round-17e)
            if not line.strip():
                continue
            while current and used + size > CHUNK_BYTES:
                used -= _size(current.pop(0)) + 1
        current.append(line)
        used += size
        fresh = fresh or bool(line.strip())    # only text makes a chunk new: a blank line after the last chunk is not one (round-17 review)
    if fresh:
        parts.append("\n".join(current))
    return [part for part in parts if part.strip()]


# -- a web page's chunks carry its heading path, a CSV's chunks hold whole records under its column names ---------------------
# pilot_client (lesson 03, L5): a client's whole section ("error -201") was lost because a heading with no text under it gave no chunk that
# named it. A structured document's chunks already start with `title › section path` (R4, `_header`); a web page and a CSV went
# through `chunk_document`, whose header is the title alone. These two give them the same first line, and pack exactly as
# `chunk_document` does (CHUNK_BYTES, OVERLAP_BYTES, whole lines), inside one section or over whole records. A page without headings
# and a CSV the csv module cannot read return None: the caller keeps `chunk_document` and text form 1, so their chunk ids do not change.
# Benchmark: heading-path chunks -> hermes-agent has no knowledge chunker, and openclaw's markdown-chunks.ts:chunkMarkdown (already
# ported above) and deepagents carry no heading in a chunk (checked by search, read only) -> the rule is the pilot_client lesson's,
# built from our own parts: `chunk_document`'s packing and R4's header line.

def _path_line(title, path):
    return one_line(f"{title} › {' › '.join(path)}", HEADER_CHARS) if path else title


def _headed(title, sections):
    """`[(path, body)]` as chunk texts: the path line, `Chunk n of N`, a blank line, the body (chunk_document's form, a longer first line)."""
    title = one_line(normalize_knowledge_text(title).replace("\0", ""), 120)
    return [f"{_path_line(title, path)}\nChunk {position} of {len(sections)}\n\n{part}"
            for position, (path, part) in enumerate(sections, 1)]


def chunk_page(title, text, heading_lines):
    """The chunks of a web page cut at its h1-h3 headings, each starting with `title › h1 › h2 › h3`, or None for a page without them.

    `heading_lines` are `_SelectedPageText.heading_lines()`: (line, level, heading) over `text`'s lines. A section runs from its
    heading's line to the next heading's; a heading takes the place of every heading of its level or deeper, so a sibling resets the
    path. A section that holds nothing but its heading is not a chunk of its own: its line opens the section after it (a text-less
    heading is named by the path of the one under it, and its words stay in the body), unless it ends the page. Raises ValueError for a
    page with no text, as `chunk_document`."""
    marks = sorted((line, level, " ".join(normalize_knowledge_text(heading).split()))
                   for line, level, heading in heading_lines if type(line) is int and type(level) is int)
    lines = text.split("\n")
    normal = normalize_knowledge_text(text)
    if not normal.strip():
        raise NoText("Knowledge source contains no text")
    marks = [mark for mark in marks if 0 <= mark[0] < len(lines) and mark[2]]
    if not marks or len(normal.split("\n")) != len(lines):
        return None
    lines, heading_at = normal.split("\n"), {line for line, _, _ in marks}
    spans, stack, start, path = [], [], 0, ()
    for line, level, heading in marks:
        if line > start:
            spans.append((path, start, line))
        stack = [(held, words) for held, words in stack if held < level] + [(level, heading)]
        path, start = tuple(words for _, words in stack), line
    spans.append((path, start, len(lines)))
    sections, carried = [], None
    for number, (path, first, last) in enumerate(spans):
        first = first if carried is None else carried
        only_heading = all(place in heading_at or not lines[place].strip() for place in range(first, last))
        if only_heading and number < len(spans) - 1 and any(place in heading_at for place in range(first, last)):
            carried = first
            continue
        carried = None
        sections.extend((path, part) for part in _pack_lines("\n".join(lines[first:last])))
    return _headed(title, sections) or None


def chunk_csv(title, text):
    """The chunks of a CSV, each holding whole records (one record per line, a cell's line breaks read as spaces) and starting with
    `title › <its column names>`, or None when the csv module cannot read it strictly or it has no record under its header row. A
    question and its answer are one record, so they are never cut apart unless the record alone is longer than a chunk."""
    normal = normalize_knowledge_text(text).lstrip("﻿")
    if not normal.strip():
        return None
    delimiter = _csv_delimiter(normal)
    try:
        rows = [row for row in _csv_records(normal, delimiter) if any(cell.strip() for cell in row)]
    except csv.Error:
        return None
    if len(rows) < 2:
        return None
    out = io.StringIO()
    writer = csv.writer(out, delimiter=delimiter, lineterminator="\n")
    for row in rows[1:]:
        writer.writerow([" ".join(cell.split("\n")) for cell in row])
    names = ", ".join(" ".join(cell.split()) for cell in rows[0] if cell.strip())
    path = (names,) if names else ()
    return _headed(title, [(path, part) for part in _pack_lines(out.getvalue().rstrip("\n"))]) or None


# -- R4: structure-based chunks (STUDY-2026-11 4.4-4.5; agentic-rag spec AR.3; design 8.1) --------------------------------------------
# Benchmark: structured chunking -> openclaw@c074824a2 packages/memory-host-sdk/src/host/markdown-chunks.ts:chunkMarkdown (already ported
# in `chunk_document`, whose packing rules this reuses line for line, as spans) and onyx indexing/chunker.py (a title prefix on every
# chunk, which the header line is) -> chunks that are exact spans of the cleaned text, so a section can be read back from its chunks ->
# hermes-agent has no section chunker (checked by search of its tools/ and agent/; read only) -> tests/capabilities/
# test_knowledge_structured_chunks.py. Copied from no one: the packing is `chunk_document`'s, the sections are R3's.
STRUCTURE_LABEL_BYTES = 400   # NET-NEW (STUDY 4.5, "at least a quarter full"): a caption starts a chunk once the chunk holds this much
HEADER_CHARS = 300            # NET-NEW: the header's "title › section path" part, one line; its pages and a coverage note come after
NOTE_CHARS = 300              # NET-NEW: the converter's coverage warning, as kept in the anatomy and on the first chunk's header


class StructuredChunk(NamedTuple):
    text: str          # header line, a blank line, then the body: the body is `text[-(end_char - start_char):]` (`chunk_body`)
    section_id: str
    start_char: int    # half-open span of the body in the CLEANED text (`Analysed.text`): body == cleaned[start_char:end_char]
    end_char: int
    page_from: int     # 1-based
    page_to: int


class StructuredDocument(NamedTuple):
    chunks: list
    anatomy: dict      # `sources.anatomy` (R3's, plus `coverage_note`)
    text: str          # the cleaned text every span indexes into


def chunk_body(text, start_char, end_char):
    """The body of a structured chunk: the last `end_char - start_char` characters of its text. Never parse the header (a title or a
    section path may hold anything); the span records how long the body is. Raises ValueError for a span that cannot be one."""
    if (type(start_char) is not int or type(end_char) is not int or type(text) is not str
            or not 0 <= start_char < end_char or end_char - start_char > len(text)):
        raise ValueError("not a chunk span")
    return text[-(end_char - start_char):]


def stitch_spans(chunks):
    """`[(start, end, text)]`: the bodies of `chunks` `(start_char, end_char, text)` joined where their spans touch or overlap, the
    overlap removed by characters. Each item is exactly the cleaned text at `[start, end)`; two items are separated by blank
    lines only (a chunk start drops them). Raises ValueError for a span that cannot be one. R6's reading tools slice these by
    absolute position (a page, a window) without guessing where text went."""
    items = sorted(((start, end, chunk_body(text, start, end)) for start, end, text in chunks), key=lambda item: item[:2])
    out = []
    for start, end, body in items:
        if out and end <= out[-1][1]:
            continue                                   # wholly inside what is assembled already
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], end, out[-1][2] + body[out[-1][1] - start:])
        else:
            out.append((start, end, body))
    return out


def assemble_section(chunks):
    """The text of a section, assembled from its chunks `(start_char, end_char, text)` by their spans. Overlap is removed by
    characters, so a chunk repeats nothing of the one before it; a gap of one line break is restored as one line break. What a chunk
    start dropped (blank lines only) is the one difference from the section's own text. R6's reading tools call this; the chunks of
    other sections must not be mixed in. Raises ValueError for a span that cannot be one."""
    return "\n".join(text for _, _, text in stitch_spans(chunks))


def _pack_section(text, first, last):
    """Spans of the chunks of `text[first:last]`: `chunk_document`'s packing (whole lines, CHUNK_BYTES, OVERLAP_BYTES of whole lines
    carried, a line longer than a chunk in `_long_line_spans` pieces, no chunk without text) as (start, end) spans, plus two rules:
    a table or figure label starts a chunk once the current one holds STRUCTURE_LABEL_BYTES (no overlap before it, so the caption
    leads), and a chunk's leading blank lines are left out by moving its start. Nothing is carried in from before `first`."""
    spans, current, used, fresh = [], [], 0, False     # current: (start, end, bytes + 1, blank) of consecutive lines

    def emit():
        for line in current:
            if not line[3]:
                spans.append((line[0], current[-1][1]))
                return

    position = first
    while position < last:
        stop = text.find("\n", position, last)
        start, stop, position = position, last if stop < 0 else stop, last if stop < 0 else stop + 1
        line = text[start:stop]
        size, blank = _size(line) + 1, not line.strip()
        if size > CHUNK_BYTES:
            if fresh:
                emit()
            current, used, fresh = [], 0, False
            spans.extend((start + a, start + b) for a, b in _long_line_spans(line) if line[a:b].strip())
            continue
        if fresh and used >= STRUCTURE_LABEL_BYTES and not blank and label_line(line):
            emit()
            current, used, fresh = [], 0, False
        elif used + size > CHUNK_BYTES and fresh:
            emit()
            window, carried, kept = min(OVERLAP_BYTES, CHUNK_BYTES - size), 0, []
            for earlier in reversed(current):
                if carried + earlier[2] > window:
                    break
                kept.insert(0, earlier)
                carried += earlier[2]
            current, used, fresh = kept, carried, False
        if used + size > CHUNK_BYTES and not fresh:
            # only carried overlap in the chunk so far. chunk_document drops the blank line here; a dropped line inside a span
            # would break "body == the text at the span", so the overlap goes with it. A text line makes room (round-17e).
            if blank:
                current, used = [], 0
                continue
            while current and used + size > CHUNK_BYTES:
                used -= current.pop(0)[2]
        current.append((start, stop, size, blank))
        used += size
        fresh = fresh or not blank
    if fresh:
        emit()
    return spans


def _header(title, section, first, last, many_pages, note):
    place = f" · p. {first}" if first == last else f" · p. {first}–{last}"
    return (one_line(f"{title} › {section['path'] or section['title']}", HEADER_CHARS)
            + (place if many_pages else "") + (f" · {note}" if note else ""))


def chunk_structured(title, analysed, coverage_note=""):
    """The chunks of a document whose anatomy exists (`Analysed(anatomy, cleaned text)`), as `StructuredChunk`s, or None when this
    cannot be done soundly: the anatomy is degraded, its sections do not tile the text, or any chunk breaks its invariants (a span
    inside its section, `cleaned[start:end]` is the body, some text). The caller then chunks with `chunk_document`, today's way. Never
    raises and records nothing of the document.

    Per chunk: the section's id, the span, the pages (from the anatomy's `page_starts`) and a header `<title> › <section path> · p. A–B`
    (one line, controls collapsed, capped; no pages for a one-page document). The first chunk's header also carries the converter's
    coverage warning (`coverage_note`), which is not in the cleaned text, so a search still shows that pages could not be read."""
    try:
        anatomy, text = analysed.anatomy, analysed.text
        sections, starts = anatomy.get("sections"), anatomy.get("page_starts")
        if (anatomy.get("degraded") or not text.strip() or not sections or not starts or starts[0] != 0
                or sections[0]["start"] != 0 or sections[-1]["end"] != len(text)
                or any(s["start"] >= s["end"] for s in sections) or any(a["end"] != b["start"] for a, b in zip(sections, sections[1:]))):
            return None
        title = one_line(normalize_knowledge_text(title), 120)
        note = one_line(coverage_note, NOTE_CHARS) if coverage_note else ""
        chunks = []
        for section in sections:
            for start, end in _pack_section(text, section["start"], section["end"]):
                body = text[start:end]
                first, last = bisect_right(starts, start), bisect_right(starts, end - 1)
                if not (section["start"] <= start < end <= section["end"] and body.strip() and first <= last
                        and len(body.encode("utf-8")) <= CHUNK_BYTES):
                    return None
                header = _header(title, section, first, last, len(starts) > 1, note if not chunks else "")
                chunk = StructuredChunk(f"{header}\n\n{body}", section["id"], start, end, first, last)
                if chunk_body(chunk.text, start, end) != body:
                    return None
                chunks.append(chunk)
        return chunks or None
    except Exception:
        return None


def structured_document(title, pages, *, kind, bookmarks=(), headings=(), nul_share=None, coverage_note=""):
    """R4: the anatomy (R3) of a document's `pages` and its structured chunks, or None (the caller falls back to `chunk_document`).

    The pages are normalised page by page BEFORE the analysis, so the cleaned text the spans index is already the text that is
    searched; the share of Arabic presentation forms is measured first, since normalising removes them. `kind` is the document's
    format ('pdf', 'docx', 'md', 'txt'); a CSV and a web page never come here. Never raises."""
    try:
        pages = [page if isinstance(page, str) else "" for page in pages]
        forms = presentation_share("".join(pages))
        analysed = analyse_document([normalize_knowledge_text(page) for page in pages], kind=kind, bookmarks=bookmarks,
                                    headings=headings, nul_share=nul_share)
        note = one_line(coverage_note, NOTE_CHARS) if coverage_note else ""
        chunks = chunk_structured(title, analysed, note)
        if chunks is None:
            return None
        anatomy = {**analysed.anatomy, "signals": {**analysed.anatomy.get("signals", {}), "presentation_forms": forms}}
        if note:
            anatomy["coverage_note"] = note
        if len(json.dumps(anatomy, ensure_ascii=False).encode("utf-8")) > MAX_ANATOMY_BYTES:
            return None
        return StructuredDocument(chunks, anatomy, analysed.text)
    except Exception:
        return None


# P69: the columns the client marked internal (a catalog's cost price, a supplier) never reach a chunk, an embedding, the
# outline or a search result: they are cut out of the CSV text before it is chunked and hashed (hosts/knowledge.py:_document).
# Benchmark: none found. hermes-agent@0a374d16 skills/productivity/xlsx/scripts/xlsx_to_csv.py converts whole sheets,
# agent/redact.py:redact_sensitive_text redacts secret-shaped strings from output (and is pattern based), and deepagents@4394bcd
# libs/deepagents/deepagents/backends/utils.py only lists text/csv as a media type; none drops a named column at load time.
# Built on the stdlib csv module, strict, so a quote that does not close fails closed instead of swallowing the rows after it.
MAX_INTERNAL_COLUMNS = 50   # NET-NEW: a catalog has a handful of private columns; the cap bounds the selection row.


class InternalColumnsRefused(ValueError):
    """The source cannot be read with its internal columns removed, so it is skipped by name and never ingested whole.

    `reason` is a fixed word the job records; `missing` holds the names the client typed that the header does not have (their
    own words, never a header or a value of the file)."""
    def __init__(self, reason, missing=()):
        super().__init__(reason)
        self.reason, self.missing = reason, tuple(missing)


def fold_column_name(name):
    """A header name as the match key: NFKC, the half-space (U+200C, common in Persian headers) read as a space, runs of white
    space as one, case folded. The client's spelling and the header's meet here, never in a regex."""
    return " ".join(unicodedata.normalize("NFKC", name).replace("\u200c", " ").split()).casefold()


def _csv_records(text, delimiter):
    return csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)


def _csv_delimiter(text):
    """The separator of the header row among comma, semicolon and tab (a locale's export): the one that gives it most fields."""
    best, widest = ",", 0
    for candidate in (",", ";", "\t"):
        try:
            header = next((row for row in _csv_records(text, candidate) if row), [])
        except csv.Error:
            continue
        if len(header) > widest:
            best, widest = candidate, len(header)
    return best


def drop_internal_columns(text, names):
    """`text` (a CSV, already decoded) without the columns whose header is one of `names`, re-emitted deterministically.

    A header matches by `fold_column_name`. Refuses with `InternalColumnsRefused` (the caller skips the source) when the text
    is not a CSV the csv module reads strictly, when a name is not in the header (a typo must be seen, not ignored), or when a
    row is wider than the header with content in the extra cells (the row is shifted, so no cell can be told from an internal
    one). Rows with only empty cells are left out. With no names the text is returned as it is."""
    names = [name for name in names if name.strip()]
    if not names:
        return text
    text = text.lstrip("\ufeff")
    delimiter = _csv_delimiter(text)
    try:
        rows = [row for row in _csv_records(text, delimiter) if any(cell.strip() for cell in row)]
    except csv.Error:
        raise InternalColumnsRefused("internal-columns-need-csv") from None
    if not rows:
        raise InternalColumnsRefused("internal-columns-need-csv")
    header = rows[0]
    present = {fold_column_name(cell) for cell in header}
    missing = [name for name in names if fold_column_name(name) not in present]
    if missing:
        raise InternalColumnsRefused("internal-column-not-found", missing)
    wanted = {fold_column_name(name) for name in names}
    drop = {index for index, cell in enumerate(header) if fold_column_name(cell) in wanted}
    out = io.StringIO()
    writer = csv.writer(out, delimiter=delimiter, lineterminator="\n")
    for row in rows:
        if any(cell.strip() for cell in row[len(header):]):
            raise InternalColumnsRefused("internal-columns-misaligned")
        writer.writerow([cell for index, cell in enumerate(row[:len(header)]) if index not in drop])
    return out.getvalue()


# 05.59 (b): what the brain is told about the sources a job read is `outline.py:ingest_outline` (G8's digest, grown).



# with changes: our product token; no crawl-delay scheduling (nonzero refuses).
class RobotsRules:
    def __init__(self, rules=None, crawl_delay=None, sitemaps=None):
        self.rules = rules or []
        self.crawl_delay = crawl_delay
        self.sitemaps = sitemaps or []

    @classmethod
    def parse(cls, text, ua_token=USER_AGENT):
        groups, delays, sitemaps = {}, {}, []
        current, in_header = [], False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            field, _, value = line.partition(":")
            field, value = field.strip().lower(), value.strip()
            if field == "user-agent":
                if not in_header:
                    current, in_header = [], True
                agent = value.lower()
                current.append(agent)
                groups.setdefault(agent, [])
            elif field in ("allow", "disallow"):
                in_header = False
                for agent in current:
                    groups[agent].append((value, field == "allow"))
            elif field == "crawl-delay":
                in_header = False
                try:
                    delay = float(value)
                except ValueError:
                    continue
                for agent in current:
                    delays[agent] = delay
            elif field == "sitemap" and value.startswith(("http://", "https://")) and value not in sitemaps:
                sitemaps.append(value)
        token = ua_token.lower()
        key = token if token in groups else ("*" if "*" in groups else None)
        return cls(sitemaps=sitemaps) if key is None else cls(groups[key], delays.get(key), sitemaps)

    @staticmethod
    def _matches(pattern, path):
        if not pattern:
            return False
        anchored = pattern.endswith("$")
        core = pattern[:-1] if anchored else pattern
        regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in core)
        return re.match(regex + ("$" if anchored else ""), path) is not None

    def allows(self, url):
        parsed = urlsplit(url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        best = None
        for pattern, allowed in self.rules:
            if not self._matches(pattern, path):
                continue
            if best is None or len(pattern) > best[0] or (len(pattern) == best[0] and allowed):
                best = (len(pattern), allowed)
        return best[1] if best else True


def canonical_url(url):
    target = checked_url(url)
    return str(target.copy_with(fragment=None))


def origin(url):
    target = checked_url(url)
    return f"{target.scheme}://{target.netloc.decode()}"


class RendererUnavailable(WebRequestRefused):
    """No renderer with a verified connection-time guard is configured."""


class _Renderer(Protocol):
    """Private host-bound fixed renderer; never a model-provided service/URL."""
    async def render(self, url: str, *, before_request: Callable[[str], None]) -> dict: ...


class _Scraper(Protocol):
    """The deployment's page-rendering service (hosts/knowledge_wiring.WaterCrawlPages), bound by the host, never by a model.
    `scrape(url)` is `(sent, page)`: whether a request left the process (it may have been paid), and {"title", "content", "url"} or
    None. `url` is the address the service says it read, or None when it says none."""
    async def scrape(self, url: str) -> tuple[bool, dict | None]: ...


# The most chosen pages one reading sends to the page-rendering service. Each is a paid call; a page past the cap is skipped as
# `render-limit` and nothing is sent. Reused value: web_fetch and web_search's paid-call cap per run (web/adapter.WEB_SEARCHES_PER_RUN),
# and at the web timeout (30 s) ten calls take at most half of the ingest tool's 600 s.
MAX_RENDERED_PAGES = 10
MAX_RENDERED_BYTES = 1024 * 1024   # the bound a rendered page's text already had (the browser renderer's, below)


class _RendererFactory(Protocol):
    def bind(self, *, documents: tuple[str, ...], current: Callable[[], Awaitable[None]],
             stop: object, job_id: str, owner_id: str, generation: int) -> _Renderer: ...


_LINE_END = "\n"   # a marker in `text`; real text nodes are stripped, so none equals it
_ROW_SOFT = "\x00"   # a block break inside an open row, kept or dropped when the row ends; no text node holds it
_BLOCK_TAGS = frozenset({"p", "li", "h1", "h2", "h3", "h4", "h5", "h6"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


class _HeadingMark(str):
    """Where an h1-h3 starts in `_SelectedPageText.text`: an empty string, so `text` stays a list of strings, told apart by its
    type. `lines()` leaves it out, `heading_lines()` says which line it is on. An item, not an index, so a row's rewrite of `text`
    (`_end_row`) cannot move it off its place."""
    def __new__(cls, level):
        mark = super().__new__(cls, "")
        mark.level, mark.heading = level, ""
        return mark


class _SelectedPageText(_PageText):
    """Keep the title projection while distinguishing it from usable body text, and the page's h1-h3 headings (G8).

    W5 F2: a line breaks at the start and the end of a row, a paragraph, a list item or a heading, and at a <br>, so `lines()` gives
    the chunker's whole-line rule something to hold: a table row is one line and a chunk no longer begins or ends in the middle of
    a row. A break at a block's START as well as its end keeps a page whose end tags are omitted (`<li>a<li>b`, `<tr><td>a<td>b<tr>`)
    on separate lines. A newline in the source text of a row is a space: the cells of a row, and inline tags, are joined by a space.

    A row buffers its block breaks (review of F2): when the row ends (`</tr>`, the next `<tr>`, a table's start or end, or the end
    of the document) it stays one line only if its text fits one chunk (`CHUNK_BYTES`) and it holds no heading and no nested table.
    Otherwise it is a layout, not a row (a page laid out in one table, or a stray `<tr>` with no end tag), and its paragraphs, list
    items and <br> break lines as outside a row. Only selected pages; `_PageText` (the web tool's reader) is unchanged.

    Benchmark: html-to-lines -> opencode@aec0b9a packages/opencode/src/tool/webfetch.ts:convertHTMLToMarkdown (turndown, which parses a
    DOM) -> a DOM closes p, li, tr and td at the next start tag, as htmlparser2 does (its implied closing of p, li, tr and td), so omitted
    end tags still break -> ours keeps the stdlib HTMLParser and breaks at block starts and ends, buffering a row so that it is one line
    only when it fits a chunk; turndown has no rule for a row's width, so that is ours."""
    def __init__(self):
        super().__init__()
        self.has_body_text = False
        self.headings, self._heading = [], None
        self._mark = None   # The open h1-h3's `_HeadingMark`
        self._row_start = None   # index in `text` where the open row starts, or None
        self._row_complex = False   # the open row holds a heading or a nested table

    def _walk(self):
        self._end_row()
        found, current, marks = [], [], []
        for item in self.text + [_LINE_END]:
            if isinstance(item, _HeadingMark):
                if item.heading:
                    marks.append((len(found), item.level, item.heading))   # the line being built is line len(found)
                continue
            if item == _ROW_SOFT:
                continue
            if item != _LINE_END:
                current.append(item)
            elif current:
                found.append(" ".join(current))
                current = []
        return found, marks

    def lines(self):
        return "\n".join(self._walk()[0])

    def heading_lines(self):
        """(line, level 1-3, heading) of each h1-h3 with text, the line counted in `lines()`, in page order."""
        return self._walk()[1]

    def _end_row(self):
        """Close the open row: keep its block breaks as line breaks when it is complex or longer than a chunk, else drop them."""
        if self._row_start is None:
            return
        row = self.text[self._row_start:]
        whole = len(" ".join(item for item in row if not isinstance(item, _HeadingMark) and item != _ROW_SOFT).encode("utf-8")) <= CHUNK_BYTES
        keep_breaks = self._row_complex or not whole
        self.text[self._row_start:] = [_LINE_END if item == _ROW_SOFT and keep_breaks else item
                                       for item in row if item != _ROW_SOFT or keep_breaks]
        self._row_start, self._row_complex = None, False

    def _break(self, tag):
        if self._ignored:
            return
        if tag in ("table", "tr"):
            self._end_row()
            self.text.append(_LINE_END)
        elif tag in _BLOCK_TAGS or tag == "br":
            self.text.append(_LINE_END if self._row_start is None else _ROW_SOFT)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "table" and self._row_start is not None and not self._ignored:
            self._row_complex = True   # a table inside a row: the row is a layout
        if tag in ("table", "tr") and not self._ignored:
            self._end_row()   # an omitted </tr>
        if self.has_body_text:   # the title and the first block share a line, as before F2
            self._break(tag)
        if self._ignored:
            return
        if tag == "tr":
            self._row_start = len(self.text)
        if tag in _HEADING_TAGS and self._row_start is not None:
            self._row_complex = True
        if tag in ("h1", "h2", "h3"):
            self._heading = []
            self._mark = _HeadingMark(int(tag[1]))
            self.text.append(self._mark)

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag != "br":
            self._break(tag)
        if tag in ("h1", "h2", "h3") and self._heading is not None:
            heading = " ".join(" ".join(self._heading).split())
            if heading:
                self.headings.append(heading)
                if self._mark is not None:
                    self._mark.heading = heading
            self._heading, self._mark = None, None

    def handle_data(self, data):
        if not self._ignored and not self._title and data.strip():
            self.has_body_text = True
        if self._heading is not None and not self._ignored and data.strip():
            self._heading.append(data.strip())
        before = len(self.text)
        super().handle_data(data)
        if self._row_start is not None and len(self.text) > before:
            self.text[-1] = " ".join(self.text[-1].split())


class SelectedPages:
    """Read only the authenticated client's exact selected set; no crawl expansion."""
    def __init__(self, fetcher, urls, *, renderer: _Renderer | None = None, scraper: _Scraper | None = None):
        self.fetcher = fetcher
        self.urls = frozenset(canonical_url(url) for url in urls)
        self._robots = {}
        self._renderer = renderer
        self._scraper = scraper
        self.rendered = 0   # The requests this reading sent to the page-rendering service (each may have been paid)

    async def _scraped(self, url, permitted):
        """A page our own guarded read found built by JavaScript, read once by the page-rendering service. `url` is the address
        our read ended at, so it already passed every rule of that read (public address, each redirect inside the client's choice,
        robots, size); the service is asked for that page only, and text it says it read from any other address is refused."""
        if self._scraper is None:
            raise RendererUnavailable("Guarded script rendering is not configured")
        if self.rendered >= MAX_RENDERED_PAGES:
            raise PageSkipped("render-limit", "This reading already rendered its most pages")
        sent, page = await self._scraper.scrape(url)
        if sent:
            self.rendered += 1
        if page is None:
            raise RendererUnavailable("The page needs a browser and the rendering service gave no text")
        if page.get("url") is not None:
            permitted(page["url"])
        text = page["content"]
        if not isinstance(text, str) or "\0" in text or len(text.encode("utf-8")) > MAX_RENDERED_BYTES:
            raise WebRequestRefused("Rendered page exceeds text bounds")
        if not text.strip():
            raise RendererUnavailable("The page needs a browser and the rendering service gave no text")
        return {"title": page["title"], "text": text, "url": url, "headings": [], "heading_lines": [], "rendered": True}

    async def read(self, url):
        url = canonical_url(url)
        if url not in self.urls:
            raise WebRequestRefused("Page is not selected")
        base = origin(url)
        if base not in self._robots:
            discovery = PageDiscovery(self.fetcher, tokens_per_page=1, price_per_million=0, currency="USD")
            self._robots[base] = await discovery.robots(url)
        rules = self._robots[base]

        def permitted(target):
            if canonical_url(target) not in self.urls or origin(target) != base:
                raise PageSkipped("redirected", "Page redirect is not selected")
            if not rules.allows(target) or rules.crawl_delay:
                raise PageSkipped("robots", "Page is refused by robots")
        response = await self.fetcher.fetch_raw(url, before_request=permitted)
        if response["status"] != 200:
            raise PageSkipped("not-found" if response["status"] in (404, 410) else "unavailable", "Selected page is unavailable")
        body = response["body"].decode("utf-8-sig")
        if "\0" in body:
            raise PageSkipped("binary", "Selected page is binary")
        title, text, headings, heading_lines = "", body, [], []
        if response["content_type"] in ("text/html", "application/xhtml+xml"):
            parsed = _SelectedPageText()
            parsed.feed(body)
            title, text, headings, heading_lines = " ".join(parsed.titles), parsed.lines(), parsed.headings, parsed.heading_lines()
            if not parsed.has_body_text and re.search(r"<script\b", body, re.I):
                if self._renderer is None:
                    return await self._scraped(response["url"], permitted)
                rendered = await self._renderer.render(response["url"], before_request=permitted)
                permitted(rendered["url"])
                body = rendered["html"]
                if not isinstance(body, str) or "\0" in body or len(body.encode("utf-8")) > MAX_RENDERED_BYTES:
                    raise WebRequestRefused("Rendered page exceeds text bounds")
                parsed = _SelectedPageText()
                parsed.feed(body)
                title, text, headings = " ".join(parsed.titles), parsed.lines(), parsed.headings
                heading_lines = parsed.heading_lines()
                if not parsed.has_body_text:
                    raise PageSkipped("blank", "Rendered page contains no text")
                response = {**response, "url": rendered["url"]}
            if not parsed.has_body_text:
                raise PageSkipped("blank", "Selected page holds a title and no text")   # A title alone is not a page read
        if not text.strip():
            raise PageSkipped("blank", "Selected page contains no text")
        return {"title": title, "text": text, "url": response["url"], "headings": headings, "heading_lines": heading_lines}


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and len(self.links) < MAX_DISCOVERED + 1:
            self.links.extend(value for key, value in attrs if key == "href" and value)


class _SitemapXML(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise WebRequestRefused("Sitemap XML document types and entities are unsupported")


class PageDiscovery:
    def __init__(self, fetcher, *, tokens_per_page, price_per_million, currency):
        if type(tokens_per_page) is not int or tokens_per_page < 1:
            raise ValueError("an explicit page token estimate is required")
        self.fetcher = fetcher
        self.tokens_per_page, self.price_per_million, self.currency = tokens_per_page, price_per_million, currency
        self._plans = OrderedDict()

    def remember(self, run, urls):
        """05.59 page choice: the addresses the `propose_pages` call of `run` (a hashable run key) just returned, so the same
        run's `suggest_pages` can refuse an address that is not in them. In memory and per process on purpose: it only has to
        outlive one run's turn, and a run that lost it (a restart) is told to map the site again, never to guess."""
        self._plans[run] = frozenset(url for url in urls if len(url) <= MAX_ADDRESS)
        self._plans.move_to_end(run)
        while len(self._plans) > MAX_REMEMBERED_PLANS:
            self._plans.popitem(last=False)

    def recall(self, run):
        """The addresses `remember` kept for `run`, or None."""
        return self._plans.get(run)

    async def robots(self, url):
        base = origin(url)

        def same_origin(target):
            if origin(target) != base:
                raise WebRequestRefused("Discovery redirect changed origin")
        result = await self.fetcher.fetch_raw(base + "/robots.txt", before_request=same_origin)
        # Only a genuinely missing robots file grants unrestricted access.
        return RobotsRules.parse(result["body"].decode("utf-8-sig"))

    async def propose_pages(self, url, *, suggested=()):
        url = canonical_url(url)
        base = origin(url)
        robots = await self.robots(url)
        if robots.crawl_delay:
            raise WebRequestRefused("Robots crawl delay requires a scheduled discovery")
        pages, seen, maps = [], set(), set()
        other_site = unusable = False

        def allowed(target):
            nonlocal other_site
            if origin(target) != base:
                other_site = True
                raise WebRequestRefused("Discovery target is outside robots or origin scope")
            if not robots.allows(target):
                raise WebRequestRefused("Discovery target is outside robots or origin scope")

        def add(candidate):
            try:
                candidate = canonical_url(urljoin(url, candidate))
                allowed(candidate)
            except (ValueError, WebRequestRefused):
                return
            if candidate not in seen:
                seen.add(candidate)
                pages.append(candidate)

        
        # reference_builder@116382af app/core/knowledge/crawler.py:_parse_sitemap_xml.
        # Iterative global cap/cycle guard replaces their recursive expansion.
        # G6: a sitemap is a hint, never a requirement. Like hermes-agent@0a374d16 tools/skills_hub_skillssh.py:
        # SkillsShSource._sitemap_catalog (a map that cannot be fetched or has nothing in it is a hole, then the page's
        # own links are read), a map on another origin, a missing, broken, refused or empty one never fails discovery:
        # an off-origin address is skipped without a request and the link crawl below runs when no page came out.
        fallback_names = {base + path for path in SITEMAP_PATHS}
        queue = list(robots.sitemaps) + [base + path for path in SITEMAP_PATHS]
        found_map = False
        while queue and len(maps) < MAX_SITEMAPS and len(pages) < MAX_DISCOVERED:
            try:
                current = canonical_url(queue.pop(0))
                same_origin = origin(current) == base
            except (ValueError, WebRequestRefused):
                unusable = True
                continue
            if not same_origin:
                other_site = True
                continue
            if current in maps:
                continue
            maps.add(current)
            try:
                allowed(current)
                response = await self.fetcher.fetch_raw(current, before_request=allowed)
                if response["status"] in (404, 410):
                    continue
                try:
                    root = ET.fromstring(response["body"], parser=ET.XMLParser(target=_SitemapXML()))
                except ET.ParseError:
                    raise WebRequestRefused("Sitemap XML is invalid") from None
                kind = root.tag.rsplit("}", 1)[-1]
                if kind not in ("sitemapindex", "urlset"):
                    raise WebRequestRefused("Sitemap XML is unsupported")
            except WebRequestRefused:
                unusable = True
                continue
            found_map = True
            for node in root:
                loc = next((child.text for child in node if child.tag.rsplit("}", 1)[-1] == "loc"), None)
                if not loc:
                    continue
                if kind == "sitemapindex":
                    if len(queue) < MAX_SITEMAPS:
                        queue.append(urljoin(current, loc.strip()))
                else:
                    add(loc.strip())
                    if len(pages) == MAX_DISCOVERED:
                        break
            if found_map:
                # Once found, pending fallback names are not new discovery work.
                queue = [q for q in queue if q not in fallback_names]
        source, note = "sitemap", ""
        if not pages:
            source = "links"
            note = (NOTE_OTHER_SITE if other_site else NOTE_UNUSABLE if unusable or found_map else NOTE_NO_SITEMAP)
            response = await self.fetcher.fetch_raw(url, before_request=allowed)
            if response["status"] == 200:
                links = _Links()
                links.feed(response["body"].decode("utf-8-sig"))
                add(url)
                for link in links.links:
                    add(link)
                    if len(pages) == MAX_DISCOVERED:
                        break
        entries, tree = [], {"children": {}}
        suggested = frozenset(suggested)
        for page in pages:
            path = unquote(urlsplit(page).path)
            segments = [piece for piece in path.split("/") if piece]
            
            # with changes: 's named categories, tags/feeds/pagination; always advisory. G1: a shop's account page
            # (WooCommerce `/my-account/`) is a sign-in page and carries the login label.
            noise = [label for label, pattern in (
                ("tags", r"/(tags?|category)(/|$)"), ("feeds", r"/(feed|rss)(/|$)"),
                ("pagination", r"/page/\d+|[?&](page|paged)="), ("cart", r"/(cart|checkout)(/|$)"),
                ("login", r"/(login|signin|wp-login|my-account|account)(/|$|\.|\?)")) if re.search(pattern,
                    path + ("?" + urlsplit(page).query if urlsplit(page).query else ""), re.I)]
            entries.append({"url": page, "noise": noise, "suggested": page in suggested,
                            "estimate": self.estimate(1)})
            
            # keep the actual path tree rather than flattening to summary text.
            branch = tree
            for segment in segments:
                branch = branch["children"].setdefault(segment, {"children": {}})
            branch["url"] = page
        # 05.59 (a): the structure of the whole list in at most 40 lines, FIRST so a result cut for length still shows it.
        return {"overview": site_overview(entries, truncated=len(pages) == MAX_DISCOVERED),
                "pages": entries, "tree": tree, "estimate": self.estimate(sum(p in suggested for p in pages)),
                "truncated": len(pages) == MAX_DISCOVERED, "source": source, "note": note, "untrusted": True}

    def estimate(self, pages):
        tokens = pages * self.tokens_per_page
        return {"tokens": tokens, "amount": (tokens * self.price_per_million + 999999) // 1000000,
                "currency": self.currency, "estimated": True}
