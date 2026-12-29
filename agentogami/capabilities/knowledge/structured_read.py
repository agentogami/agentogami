"""R5 / STUDY-2026-11 5, 7.3, 9, 12 / agentic-rag spec AR.5 / design 8.1, 10.2 (I4) / the reads behind the structure tools.

`PgvectorRetriever` implements `retrieval.structure.StructuredRetriever` with these functions. They only READ (design 8.1: each table
has one writer, and it is not here). Every statement carries the caller's tenant and index, and the readable-source predicate of the
retriever's `Readable` is part of the same statement, so a source of another tenant, of another workspace, or one that is not
on the agent's list is not a row here at all. `resolve` matches what the agent wrote only against those rows; that is why a foreign
source and an unknown one cannot be told apart by anything in an answer (the answer is built from the rows that are there).

What `find_mentions` counts (`chunk_matches`), in one place:

- Literal text, never a pattern: `str.find` of the folded phrase in the folded body. The fold is `lexical.fold_literal`, the same
  function on both sides.
- Chunk BODIES only: a structured chunk's body is `text[-(end_char - start_char):]` (`ingest.chunk_body`, never parsing the header,
  which holds section titles that would count as mentions); a chunk without spans (written before R4) has its header cut at the first
  blank line, and its source's count is labelled approximate, because its overlap cannot be told from new text by position.
- A match inside the overlap of the chunk before is counted once, by absolute position: the chunk's span is in the cleaned text, so a
  match that ends at or before the end of an earlier chunk of the same source was already counted there.
- A mention that straddles two chunks outside their overlap is not seen by any chunk (the same limit any chunked grep has).

No prefilter. A term index (`chunks.lexical`) holds whole words, stemmed; a mention is a substring (`سیاست` inside `سیاستگذاری`, `3-1`
inside `13-1`), so filtering rows through `lexical` would silently drop real mentions and the counts must stay complete. The scan
reads one source's chunks in batches in position order (the primary-key index), folds each body at C speed in a thread, and
stops at a time budget below the tool's timeout, saying so (deepagents `_ripgrep_search`'s watchdog; pi's notice).
"""
from __future__ import annotations

import asyncio
import csv
import functools
import json
import logging
import re
import time
import unicodedata
from datetime import datetime, timezone
from collections import Counter
from urllib.parse import unquote, urlsplit

from sqlalchemy import Text, case, cast, func, literal, literal_column, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError

from agentogami.capabilities.knowledge.ingest import _csv_delimiter, _csv_records, chunk_body
from agentogami.capabilities.knowledge.lexical import fold_literal, fold_literal_index
from agentogami.capabilities.knowledge.store import KEYWORD_BM25, MAX_OWN_SOURCES, _scope, chunk_rows, ocr_jobs, sources
from agentogami.capabilities.retrieval.structure import (
    CANDIDATES_MAX, MIN_REF_PREFIX, OUTLINE_KINDS, AroundRead, Card, Catalog, FoundPassage, Mention, Mentions, Outline, OutlineEntry, PagesRead, Piece,
    SectionRead, SectionRef, SourceHits, SourceMentions, Unreadable, clamp_pages, match_sections, ref_of, resolve_sources,
)

logger = logging.getLogger(__name__)

CARD_PAGE = 40            # spec 5: sources per list_knowledge call (the byte fit shows fewer when they are long)
OUTLINE_PAGE = 100        # NET-NEW: outline entries read per call; the byte fit shows fewer when they are long
CARD_TOP = 5              # a few top-level section titles per card
CARD_TITLE = 80           # NET-NEW: characters of a title on a card; the full title is in get_outline
CARD_NAME = 160           # NET-NEW: characters of a source's display name in any answer
SECTION_CHARS = 200       # NET-NEW: characters of a section path shown beside a passage or a mention
SNIPPET_CHARS = 200       # spec 5: "a snippet of 200 characters around the match"
MENTION_BUDGET_S = 10.0   # spec 5: "10 s statement timeout, below the 30 s tool timeout" (ToolSpec.timeout_s)
MENTION_BATCH = 400       # NET-NEW: chunks read per statement (~640 kB); keeps a timeout and the loop responsive
SECTION_QUERY_S = 5.0     # NET-NEW: the statement bound of the section-title lookups that follow a scan
MAX_READ_PIECES = 600     # NET-NEW: chunks one reading call takes (~1 MB of text); a section is at most eight pages, a window ~14,000 characters
QUERY_CANCELED = "57014"  # Postgres SQLSTATE query_canceled (statement_timeout)

_CONTROLS = re.compile("[\x00-\x08\x0e-\x1f\x7f]")


def clip(value, limit) -> str:
    """One line of data: control characters out, white space collapsed, at most `limit` characters (a cut gets an ellipsis)."""
    text = " ".join(_CONTROLS.sub("", str(value)).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _int(value):
    return value if type(value) is int else None


def source_filter(scope, index, readable):
    """The predicates on `sources` for what this caller may read in `index`: its tenant, the index, and its workspace and
    list. `readable` None is a trusted caller whose rows are already only its own (the test world's copy)."""
    conditions = [*_scope(sources, scope), sources.c.index_name == index]
    if readable is not None:
        conditions.append(sources.c.workspace_id.is_not_distinct_from(readable.workspace_id))
        if readable.source_ids is not None:
            conditions.append(sources.c.source_id.in_(readable.source_ids))
    return conditions


async def readable_rows(conn, scope, index, readable):
    """`(rows, more)`: `[(source id, name)]` of the sources this caller may read, in name order, at most `MAX_OWN_SOURCES`; `more` is how
    many readable sources are past that bound (0 when all are here). Only `find_mentions` over every source reads this list; a
    name or a ref is resolved in SQL (`resolve`), so a source past the bound is still found (review of R5)."""
    where = source_filter(scope, index, readable)
    found = await conn.execute(select(sources.c.source_id, sources.c.source).where(*where)
                               .order_by(sources.c.source, sources.c.source_id).limit(MAX_OWN_SOURCES + 1))
    rows = [(source_id, name) for source_id, name in found.all()]
    if len(rows) <= MAX_OWN_SOURCES:
        return rows, 0
    total = (await conn.execute(select(func.count()).select_from(sources).where(*where))).scalar_one()
    return rows[:MAX_OWN_SOURCES], max(1, total - MAX_OWN_SOURCES)


async def resolve(conn, scope, index, readable, values):
    """`(ids, refusal, rows)`: what the agent wrote, matched against readable sources only (`structure.resolve_sources`). `rows` are
    the readable sources that match any of `values` by id, by exact name or by id prefix, found by one statement with the values as
    parameters (a LIKE metacharacter in a value is escaped), however many sources the caller reads. `resolve_sources` then applies
    its rules to those rows, which gives what it would give over all of them: a row it would match is here."""
    wanted = [value.strip() for value in values]
    if not wanted:
        return (), None, []
    matches = []
    for value in wanted:
        matches += [sources.c.source_id == value, sources.c.source == value]
        if len(value) >= MIN_REF_PREFIX:
            matches.append(sources.c.source_id.startswith(value, autoescape=True))
    found = await conn.execute(select(sources.c.source_id, sources.c.source).where(*source_filter(scope, index, readable), or_(*matches))
                               .order_by(sources.c.source, sources.c.source_id).limit(MAX_OWN_SOURCES))
    rows = [(source_id, name) for source_id, name in found.all()]
    ids, refusal = resolve_sources(values, rows)
    return ids, refusal, rows


# -- section titles ---------------------------------------------------------------------------------------------------------------

async def section_paths(conn, scope, index, pairs):
    """{(source id, section id): path} for the sections the chunks named, read from each source's anatomy by a JSON path (the anatomy
    is up to 256 KiB; only the matching sections leave the database). A source without an anatomy or a section it does not hold is
    absent. Bounded by SECTION_QUERY_S; on a timeout the titles are simply missing."""
    wanted: dict[str, set[str]] = {}
    for source_id, section_id in pairs:
        if section_id:
            wanted.setdefault(source_id, set()).add(section_id)
    found: dict[tuple[str, str], str] = {}
    if not wanted:
        return found
    try:
        await conn.execute(select(func.set_config("statement_timeout", str(int(SECTION_QUERY_S * 1000)), True)))
        for source_id, ids in wanted.items():
            matched = (await conn.execute(select(func.jsonb_path_query_array(
                sources.c.anatomy, literal_column("'$.sections[*] ? (@.id == $ids[*])'::jsonpath"),
                cast(literal(json.dumps({"ids": sorted(ids)}), Text), JSONB))).where(
                *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id == source_id))).scalar_one_or_none()
            for section in matched or ():
                if isinstance(section, dict) and isinstance(section.get("id"), str):
                    title = section.get("path") or section.get("title")
                    if title:
                        found[(source_id, section["id"])] = clip(title, SECTION_CHARS)
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != QUERY_CANCELED:
            raise
        await conn.rollback()
    return found


# -- where a passage sits in its source -----------------------------------------------------------------------------------
# pilot_client lesson 03 ("put the heading path inside every chunk"; "passages carry the page address, Persian slugs decoded"): a structured
# chunk's header already holds its section path (R4); a web page, a CSV and a document chunked before R4 had no section to name. The
# address is read from what is stored, never rewritten: an already-ingested source gets one with no migration and no re-ingestion.

CSV_COLUMNS = 12            # NET-NEW: columns named in a CSV passage's address; the clip to SECTION_CHARS bounds them too


def is_table(kind, name):
    """A CSV upload: a document whose name ends in .csv (`ingest.extract_document` reads no other table format)."""
    return kind == "document" and isinstance(name, str) and name.casefold().endswith(".csv")


def csv_columns(first_chunk_text):
    """The header row of a CSV, read from the text of its FIRST chunk (`chunk_document`'s header, a blank line, then the file's
    first line): its cells, stripped, empty ones left out, at most `CSV_COLUMNS`. () when nothing can be read."""
    line = legacy_body(first_chunk_text or "").split("\n", 1)[0]
    try:
        cells = next(_csv_records(line, _csv_delimiter(line)), [])
    except csv.Error:
        return ()
    return tuple(clip(cell, 40) for cell in cells if cell.strip())[:CSV_COLUMNS]


def passage_address(*, kind, name, text, section=None, pages=None, many_pages=False, columns=()):
    """One line saying where a passage sits (every part is document text, clipped to one line):

    - a structured document: `name › section path`, with `, page N` or `, pages A-B` when the document has more than one page;
    - a web page: `title · /decoded/url/path` (the title is the first line of `chunk_document`'s header; a page with no title
      gives the path alone);
    - a CSV: `name · columns: a, b, c` (a CSV is one sheet; its columns from the header row, which a later chunk of rows lacks);
    - any other document (chunked before R4, or without structure): its name."""
    if kind == "page":
        parts = urlsplit(name or "")
        path = clip(unquote(parts.path) or "/", SECTION_CHARS)
        title = clip((text or "").split("\n", 1)[0], CARD_TITLE)
        return path if not title or title == clip(name, CARD_TITLE) else f"{title} · {path}"
    named = clip(name, CARD_NAME)
    if columns:
        return clip(f"{named} · columns: {', '.join(columns)}", CARD_NAME + SECTION_CHARS)
    address = f"{named} › {section}" if section else named
    if pages and many_pages:
        first, last = pages
        address += f", page {first}" if first == last else f", pages {first}-{last}"
    return address


async def passage_addresses(conn, scope, index, rows, paths=None):
    """{chunk id: address} for chunk records (`KnowledgeStore._records`' rows). `paths` is `section_paths`' answer when the caller has
    it. Two small reads besides: the page count of each structured source and the first chunk of each CSV, both inside the caller's
    tenant and index (the rows were already scoped, so only their own sources are read)."""
    rows = list(rows)
    if paths is None:
        paths = await section_paths(conn, scope, index, {(row["source_id"], row["section_id"]) for row in rows})
    structured = sorted({row["source_id"] for row in rows if row["section_id"]})
    tables = sorted({row["source_id"] for row in rows if is_table(row["kind"], row["source"])})
    pages, columns = {}, {}
    if structured:
        pages = {source_id: count for source_id, count in (await conn.execute(select(
            sources.c.source_id, sources.c.anatomy["pages"].as_integer()).where(
            *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id.in_(structured)))).all()}
    if tables:
        for source_id, text in (await conn.execute(select(chunk_rows.c.source_id, chunk_rows.c.text).where(
                *_scope(chunk_rows, scope), chunk_rows.c.index_name == index, chunk_rows.c.source_id.in_(tables),
                chunk_rows.c.position == 1))).all():
            columns[source_id] = csv_columns(text)
    return {row["chunk_id"]: passage_address(
        kind=row["kind"], name=row["source"], text=row["text"], section=paths.get((row["source_id"], row["section_id"])),
        pages=None if row["page_from"] is None else (row["page_from"], row["page_to"]),
        many_pages=(pages.get(row["source_id"]) or 0) > 1, columns=columns.get(row["source_id"], ())) for row in rows}


# -- search_in --------------------------------------------------------------------------------------------------------------------

async def found_passages(conn, scope, index, retriever, ordered, candidates):
    """`(FoundPassage..., SourceHits...)` for a search's ranked rows and every fused candidate (before the cut to `top_k`)."""
    paths = await section_paths(conn, scope, index, {(row["source_id"], row["section_id"]) for row, _ in ordered})
    addresses = await passage_addresses(conn, scope, index, [row for row, _ in ordered], paths)
    found = tuple(FoundPassage(
        passage=retriever._passage(row, score, addresses.get(row["chunk_id"])), ref=ref_of(row["source_id"]),
        section=paths.get((row["source_id"], row["section_id"])),
        pages=None if row["page_from"] is None else (row["page_from"], row["page_to"])) for row, score in ordered)
    names = {row["source_id"]: row["source"] for row in candidates.values()}
    counted = Counter(row["source_id"] for row in candidates.values())
    hits = tuple(SourceHits(ref_of(source_id), clip(names[source_id], CARD_NAME), count)
                 for source_id, count in sorted(counted.items(), key=lambda item: (-item[1], names[item[0]], item[0])))
    return found, hits


# -- list_knowledge ---------------------------------------------------------------------------------------------------------------

def _array_length(anatomy, key):
    return case((func.jsonb_typeof(anatomy[key]) == "array", func.jsonb_array_length(anatomy[key])), else_=None)


def card_fields():
    """The bounded part of an anatomy one card needs, built in the database: a 256 KiB anatomy never crosses the wire for 40 cards."""
    a = sources.c.anatomy
    top = func.jsonb_path_query_array(a, literal_column("'$.sections[0 to 199] ? (@.level == 1).title'::jsonpath"))
    head = func.jsonb_path_query_array(a, literal_column("'$.sections[0 to 4].title'::jsonpath"))
    # The state of the source's OCR job (pending, running, done, failed, skipped; none) and the pages OCR replaced (anatomy.ocr)
    same = (ocr_jobs.c.client_id == sources.c.client_id, ocr_jobs.c.tenant_id == sources.c.tenant_id,
            ocr_jobs.c.index_name == sources.c.index_name, ocr_jobs.c.source_id == sources.c.source_id)
    job = select(ocr_jobs.c.state).where(*same).scalar_subquery()
    reason = select(ocr_jobs.c.reason).where(*same).scalar_subquery()
    return case((a.is_(None), None), else_=func.jsonb_build_object(
        "ocr_pages", a["ocr"]["pages"], "ocr_job", job, "ocr_reason", reason,
        "pages", a["pages"], "chars", a["chars"], "languages", a["languages"], "signals", a["signals"], "terms", a["terms"],
        "sections", _array_length(a, "sections"), "tables", _array_length(a, "tables"), "figures", _array_length(a, "figures"),
        "appendices", _array_length(a, "appendices"), "removed_lines", _array_length(a, "removed_lines"),
        "top", top, "head", head, "coverage_note", a["coverage_note"], "degraded", a["degraded"])).label("card")


def card_anatomy(raw):
    """An anatomy's card fields as plain, bounded data (every title is document text: clipped, one line)."""
    if not isinstance(raw, dict):
        return None
    titles = [clip(t, CARD_TITLE) for t in (raw.get("top") or []) if isinstance(t, str)]
    titles = titles or [clip(t, CARD_TITLE) for t in (raw.get("head") or []) if isinstance(t, str)]
    languages = raw.get("languages")
    signals = raw.get("signals")
    return {
        "pages": _int(raw.get("pages")), "chars": _int(raw.get("chars")),
        "languages": {str(k): float(v) for k, v in languages.items() if isinstance(v, (int, float))} if isinstance(languages, dict) else {},
        "sections": _int(raw.get("sections")), "tables": _int(raw.get("tables")), "figures": _int(raw.get("figures")),
        "appendices": _int(raw.get("appendices")), "removed_lines": _int(raw.get("removed_lines")) or 0,
        "top": titles[:CARD_TOP],
        "terms": [clip(t, 60) for t in (raw.get("terms") or [])[:12] if isinstance(t, str)],
        "signals": {str(k): float(v) for k, v in signals.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
                   if isinstance(signals, dict) else {},
        "coverage_note": clip(raw["coverage_note"], 300) if isinstance(raw.get("coverage_note"), str) else "",
        "degraded": bool(raw.get("degraded")),
        "ocr": ocr_card(raw.get("ocr_job"), raw.get("ocr_pages"), raw.get("ocr_reason")),
    }


SUMMARY_CARD_CHARS = 6_000   # the stored bound (hosts/knowledge_summary.SUMMARY_CHARS); a longer value is cut again here
# NET-NEW (review N3): a call recorded `attempted` less than this long ago is "being written", not "did not finish": the job is final before the
# summaries (`hosts/knowledge._write_summaries`), and a call has its own timeout (`hosts/knowledge_summary.CALL_TIMEOUT_S`, 150 s, which the summary
# phase's deadline never cuts) plus 60 s for the writes around it: an `attempted` older than that cannot still be in flight. A test pins the sum.
SUMMARY_WRITING_S = 210


def card_summary(raw, now=None):
    """Issue #80, AR.7: a source's summary record as the card shows it: `{"state": "done", "text": ...}` (the model-written text, one
    string, bounded), `{"state": "writing"}` (a call recorded `attempted` less than `SUMMARY_WRITING_S` ago, by the record's own `at`),
    `{"state": "failed"}` or `{"state": "unfinished"}` (an `attempted` with no readable `at`, or an old one), or None. Never the model, the
    attempt or the usage. `now` is a datetime (a test's clock); default the present."""
    if not isinstance(raw, dict):
        return None
    state = raw.get("state")
    if state == "done" and isinstance(raw.get("text"), str) and raw["text"].strip():
        return {"state": "done", "text": raw["text"][:SUMMARY_CARD_CHARS]}
    if state == "failed":
        return {"state": "failed"}
    if state == "attempted":
        try:
            began = datetime.strptime(raw.get("at"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age = ((now or datetime.now(timezone.utc)) - began).total_seconds()
        except (TypeError, ValueError):
            return {"state": "unfinished"}
        return {"state": "writing" if -60 <= age < SUMMARY_WRITING_S else "unfinished"}
    return None


def ocr_card(job, pages, reason=None):
    """What a card says of OCR: {"state": the job's state or None, "pages": the 1-based pages whose text came from OCR}. A job
    that waits because this server runs no OCR (reason `ocr-off`) is state "off": nothing is improving it (review I3)."""
    if job == "pending" and reason == "ocr-off":
        job = "off"
    found = sorted({page for page in pages if type(page) is int and 1 <= page <= 100_000}) if isinstance(pages, list) else []
    return {"state": job if isinstance(job, str) and job in ("pending", "running", "done", "failed", "skipped", "off") else None,
            "pages": found[:1000]}


async def catalog(conn, scope, index, readable, offset, keyword):
    where = source_filter(scope, index, readable)
    total = (await conn.execute(select(func.count()).select_from(sources).where(*where))).scalar_one()
    page = (await conn.execute(select(sources.c.source_id, sources.c.kind, sources.c.source, card_fields(), sources.c.summary).where(*where)
                               .order_by(sources.c.source, sources.c.source_id).offset(offset).limit(CARD_PAGE))).all()
    ids = [row[0] for row in page]
    chunks, firsts = {}, {}
    if ids:
        base = (*_scope(chunk_rows, scope), chunk_rows.c.index_name == index, chunk_rows.c.source_id.in_(ids))
        for source_id, count, bare in (await conn.execute(select(chunk_rows.c.source_id, func.count(),
                func.count().filter(chunk_rows.c.lexical.is_(None))).where(*base).group_by(chunk_rows.c.source_id))).all():
            chunks[source_id] = (count, bare)
        for source_id, chunk_id, of in (await conn.execute(select(chunk_rows.c.source_id, chunk_rows.c.chunk_id, chunk_rows.c.total)
                .where(*base, chunk_rows.c.position == 1))).all():
            firsts[source_id] = (chunk_id, of)
    cards = []
    for source_id, kind, name, raw, summary in page:
        count, bare = chunks.get(source_id, (0, 0))
        first = firsts.get(source_id)
        name = clip(name, CARD_NAME)
        cards.append(Card(ref=ref_of(source_id), name=name, kind=kind, chunks=count,
                          first_chunk_id=None if first is None else first[0],
                          first_chunk_label=None if first is None else f"{name} (chunk 1 of {first[1]})",
                          anatomy=card_anatomy(raw), dense_only=keyword == KEYWORD_BM25 and bare > 0,
                          summary=card_summary(summary)))
    return Catalog(cards=tuple(cards), total=total, offset=offset)


# -- get_outline ------------------------------------------------------------------------------------------------------------------

def _section_entry(item):
    if not isinstance(item, dict):
        return None
    return OutlineEntry(number=clip(item.get("number") or "", 40), title=clip(item.get("title") or "", 160),
                        level=_int(item.get("level")) or 1, page_from=_int(item.get("page_from")), page_to=_int(item.get("page_to")),
                        section_id=item.get("id") if isinstance(item.get("id"), str) else None)


def _label_entry(item):
    if not isinstance(item, dict):
        return None
    page = _int(item.get("page"))
    return OutlineEntry(number=clip(item.get("label") or "", 80), title=clip(item.get("title") or "", 160), level=1,
                        page_from=page, page_to=page, section_id=item.get("section") if isinstance(item.get("section"), str) else None)


async def outline(conn, scope, index, source_id, name, kind, depth, offset):
    if kind not in OUTLINE_KINDS:
        raise ValueError(f"outline kind must be one of {OUTLINE_KINDS}")
    a = sources.c.anatomy
    if kind == "sections":
        entries = func.jsonb_path_query_array(a, literal_column("'$.sections[*] ? (@.level <= $depth)'::jsonpath"),
                                              cast(literal(json.dumps({"depth": depth}), Text), JSONB))
    else:
        entries = case((func.jsonb_typeof(a[kind]) == "array", a[kind]), else_=cast(literal("[]", Text), JSONB))
    row = (await conn.execute(select(a.is_(None), entries).where(*_scope(sources, scope), sources.c.index_name == index,
                                                                  sources.c.source_id == source_id))).first()
    first = (await conn.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.total).where(
        *_scope(chunk_rows, scope), chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id,
        chunk_rows.c.position == 1))).first()
    name = clip(name, CARD_NAME)
    common = dict(ref=ref_of(source_id), name=name, kind=kind, offset=offset,
                  first_chunk_id=None if first is None else first[0],
                  first_chunk_label=None if first is None else f"{name} (chunk 1 of {first[1]})")
    if row is None or row[0]:
        return Outline(structured=False, **common)
    build = _section_entry if kind == "sections" else _label_entry
    every = [entry for entry in (build(item) for item in (row[1] or ())) if entry is not None]
    return Outline(structured=True, entries=tuple(every[offset:offset + OUTLINE_PAGE]), total=len(every), **common)


# -- find_mentions ----------------------------------------------------------------------------------------------------------------

def legacy_body(text):
    """A chunk written before R4 is `title\\nChunk n of m\\n\\n<text>`: the text after the first blank line."""
    _, found, body = text.partition("\n\n")
    return body if found else text


def chunk_matches(text, start_char, end_char, needle, previous_end):
    """`(spans, base, exact)`: where `needle` (already `fold_literal`ed) occurs in the BODY of one chunk, as `(start, end)` indexes
    into `base`, the body text. `exact` is True when positions are absolute (the chunk has a span and its body is NFKC, as every
    stored body is) so matches inside what an earlier chunk of the source already covered (`previous_end`) are left out; False for a
    chunk without a span, whose count is therefore approximate. Never reads the header."""
    structured = start_char is not None and end_char is not None
    body = None
    if structured:
        try:
            body = chunk_body(text, start_char, end_char)
        except ValueError:
            structured = False
    if body is None:
        body = legacy_body(text)
    folded = fold_literal(body)
    if needle not in folded:      # the fast fold decides; `fold_literal_index` only runs on a hit
        return [], body, structured
    folded, index, normal = fold_literal_index(body, folded)
    structured = structured and normal
    base = body if normal else unicodedata.normalize("NFKC", body)
    spans, position = [], 0
    while (found := folded.find(needle, position)) >= 0:
        position = found + len(needle)
        begin, end = index[found], index[found + len(needle) - 1] + 1
        if structured and start_char + end <= previous_end:
            continue     # inside the overlap of an earlier chunk: counted there
        spans.append((begin, end))
    return spans, base, structured


def snippet(base, begin, end):
    """About SNIPPET_CHARS characters of `base` around `[begin, end)`, on one line."""
    pad = max(0, (SNIPPET_CHARS - (end - begin)) // 2)
    low, high = max(0, begin - pad), min(len(base), end + pad)
    return ("…" if low else "") + clip(base[low:high], 4 * SNIPPET_CHARS) + ("…" if high < len(base) else "")


def scan_batch(rows, needle, previous_end):
    """Pure and CPU-bound (run in a thread): the matches of one batch of chunk rows in position order, as
    `([(row, body, begin, end)], approximate, previous_end)` for the batch. No snippet is built here (review of R5): a call keeps at
    most `limit` places of what a batch finds, so `mentions` builds a snippet for those only."""
    found, approximate = [], False
    for row in rows:
        spans, base, exact = chunk_matches(row.text, row.start_char, row.end_char, needle, previous_end)
        if not exact:
            approximate = True
        elif row.end_char > previous_end:
            previous_end = row.end_char
        found.extend((row, base, begin, end) for begin, end in spans)
    return found, approximate, previous_end


async def mentions(conn, scope, index, readable, phrase, values, offset, limit):
    """Every place `phrase` appears, with complete counts, in the sources `values` names (all readable ones when None)."""
    needle = fold_literal(phrase.strip())
    capped = 0      # readable sources past MAX_OWN_SOURCES that no scan reads
    if values is None:
        targets, capped = await readable_rows(conn, scope, index, readable)
    else:
        ids, refusal, rows = await resolve(conn, scope, index, readable, values)
        if refusal is not None:
            return Mentions(offset=offset, refusal=refusal)
        targets = [row for row in rows if row[0] in ids]
    deadline = time.monotonic() + MENTION_BUDGET_S
    counts, kept, total, stopped, unscanned = [], [], 0, False, 0
    for number, (source_id, name) in enumerate(targets):
        count, approximate, previous_end, last, read = 0, False, -1, 0, False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stopped = True
                break
            try:
                await conn.execute(select(func.set_config("statement_timeout", str(max(100, int(remaining * 1000))), True)))
                batch = (await conn.execute(select(
                    chunk_rows.c.chunk_id, chunk_rows.c.position, chunk_rows.c.total, chunk_rows.c.text, chunk_rows.c.start_char,
                    chunk_rows.c.end_char, chunk_rows.c.page_from, chunk_rows.c.page_to, chunk_rows.c.section_id).where(
                    *_scope(chunk_rows, scope), chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id,
                    chunk_rows.c.position > last).order_by(chunk_rows.c.position).limit(MENTION_BATCH))).all()
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) != QUERY_CANCELED:
                    raise
                await conn.rollback()
                stopped = True
                break
            if not batch:
                break
            read, last = True, batch[-1].position
            found, rough, previous_end = await asyncio.to_thread(scan_batch, batch, needle, previous_end)
            approximate = approximate or rough
            for row, base, begin, end in found:
                if offset <= total + count < offset + limit:
                    kept.append((source_id, name, row, snippet(base, begin, end)))
                count += 1
            if len(batch) < MENTION_BATCH:
                break
        if stopped:
            unscanned = len(targets) - number      # this source (read in part or not at all) and every one after it
            if read:
                counts.append(SourceMentions(ref_of(source_id), clip(name, CARD_NAME), count, approximate))
                total += count
            break
        counts.append(SourceMentions(ref_of(source_id), clip(name, CARD_NAME), count, approximate))
        total += count
    paths = await section_paths(conn, scope, index, {(source_id, row.section_id) for source_id, _, row, _ in kept})
    places = tuple(Mention(
        chunk_id=row.chunk_id, label=f"{clip(name, CARD_NAME)} (chunk {row.position} of {row.total})", ref=ref_of(source_id),
        name=clip(name, CARD_NAME), pages=None if row.page_from is None else (row.page_from, row.page_to),
        section=paths.get((source_id, row.section_id)), snippet=text) for source_id, name, row, text in kept)
    if capped:      # complete counts are a promise about every source: past the bound say so, never "all shown"
        stopped, unscanned = True, unscanned + capped
    return Mentions(counts=tuple(counts), locations=places, total=total, offset=offset, stopped_early=stopped, unscanned=unscanned)


# -- the reading tools (R6) ---------------------------------------------------------------------------------------------------------

_PIECE_COLUMNS = (chunk_rows.c.chunk_id, chunk_rows.c.position, chunk_rows.c.total, chunk_rows.c.text, chunk_rows.c.start_char,
                  chunk_rows.c.end_char)


def _piece(row, name) -> Piece:
    return Piece(chunk_id=row.chunk_id, label=f"{clip(name, CARD_NAME)} (chunk {row.position} of {row.total})",
                 start=row.start_char, end=row.end_char, text=row.text)


async def _pieces(conn, scope, index, source_id, name, *conditions, limit=MAX_READ_PIECES):
    """The chunks of one source that have a span and meet `conditions`, in the order of their spans (at most `limit`)."""
    rows = (await conn.execute(select(*_PIECE_COLUMNS).where(
        *_scope(chunk_rows, scope), chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id,
        chunk_rows.c.start_char.is_not(None), chunk_rows.c.end_char.is_not(None), *conditions)
        .order_by(chunk_rows.c.start_char, chunk_rows.c.position).limit(limit))).all()
    return tuple(_piece(row, name) for row in rows)


def _section_ref(item) -> SectionRef | None:
    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
        return None
    return SectionRef(id=item["id"], number=clip(item.get("number") or "", 40), title=clip(item.get("title") or "", 160),
                      path=clip(item.get("path") or item.get("title") or "", SECTION_CHARS), level=_int(item.get("level")) or 1,
                      page_from=_int(item.get("page_from")), page_to=_int(item.get("page_to")))


async def read_section(conn, scope, index, readable, source, section):
    """The one section `section` names in the readable source `source`, with its chunks; or the candidates of an ambiguous title; or
    neither. `section` is matched only against that source's own anatomy (`structure.match_sections`)."""
    ids, refusal, rows = await resolve(conn, scope, index, readable, [source])
    if refusal is not None:
        return SectionRead(refusal=refusal)
    source_id, name = ids[0], dict(rows)[ids[0]]
    found = (await conn.execute(select(sources.c.kind, sources.c.anatomy.is_(None), sources.c.anatomy["sections"]).where(
        *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id == source_id))).first()
    common = dict(ref=ref_of(source_id), name=clip(name, CARD_NAME))
    if found is None:
        return SectionRead(refusal=Unreadable(unknown=(source,)))      # deleted since the names were read: now unknown
    kind, bare, sections = found
    if bare or not isinstance(sections, list):
        return SectionRead(kind=kind, structured=False, **common)
    matched = match_sections(sections, section)
    refs = [ref for ref in (_section_ref(item) for item in matched) if ref is not None]
    if len(refs) > 1:
        return SectionRead(kind=kind, candidates=tuple(refs[:CANDIDATES_MAX]), candidate_total=len(refs), **common)
    if not refs:
        return SectionRead(kind=kind, **common)
    pieces = await _pieces(conn, scope, index, source_id, name, chunk_rows.c.section_id == refs[0].id, limit=MAX_READ_PIECES + 1)
    return SectionRead(kind=kind, section=refs[0], pieces=pieces[:MAX_READ_PIECES], truncated=len(pieces) > MAX_READ_PIECES, **common)


async def read_pages(conn, scope, index, readable, source, first, last):
    """The page layout of a readable source and the chunks that touch pages `first`..`last` (clamped by `structure.clamp_pages`)."""
    ids, refusal, rows = await resolve(conn, scope, index, readable, [source])
    if refusal is not None:
        return PagesRead(refusal=refusal)
    source_id, name = ids[0], dict(rows)[ids[0]]
    a = sources.c.anatomy
    found = (await conn.execute(select(sources.c.kind, a.is_(None), a["pages"], a["page_starts"], a["chars"], a["toc_pages"]).where(
        *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id == source_id))).first()
    common = dict(ref=ref_of(source_id), name=clip(name, CARD_NAME))
    if found is None:
        return PagesRead(refusal=Unreadable(unknown=(source,)))
    kind, bare, pages, starts, chars, toc = found
    if bare or type(pages) is not int or not isinstance(starts, list) or len(starts) != pages or not all(type(n) is int for n in starts):
        return PagesRead(kind=kind, structured=False, **common)
    toc_run = (toc[0], toc[1]) if isinstance(toc, list) and len(toc) == 2 and all(type(n) is int for n in toc) else None
    layout = dict(kind=kind, pages=pages, page_starts=tuple(starts), chars=chars if type(chars) is int else 0, toc=toc_run, **common)
    span = clamp_pages(first, last, pages)
    if span is None or pages <= 1:
        return PagesRead(**layout)
    pieces = await _pieces(conn, scope, index, source_id, name, chunk_rows.c.page_to >= span[0], chunk_rows.c.page_from <= span[1])
    return PagesRead(pieces=pieces, **layout)


async def read_around(conn, scope, index, readable, store, passage_id, before, after):
    """The window around one readable passage: `before` characters before its span and `after` after it (clamped to the cleaned text),
    the chunks that overlap it, and the chunk that follows. A passage no readable source holds is `found=False`."""
    rows = await store._records(conn, scope, index, (passage_id,), readable)
    if not rows:
        return AroundRead()
    row = rows[0]
    source_id, name = row["source_id"], row["source"]
    a = sources.c.anatomy
    found = (await conn.execute(select(sources.c.kind, a["chars"]).where(
        *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id == source_id))).first()
    kind, chars = ("document", 0) if found is None else found
    common = dict(found=True, ref=ref_of(source_id), name=clip(name, CARD_NAME), kind=kind)
    start, end = row["start_char"], row["end_char"]
    if type(start) is not int or type(end) is not int or type(chars) is not int or not 0 <= start < end <= chars:
        return AroundRead(structured=False, **common)
    low, high = max(0, start - before), min(chars, end + after)
    pieces = await _pieces(conn, scope, index, source_id, name, chunk_rows.c.end_char > low, chunk_rows.c.start_char < high)
    following = None
    if high < chars:
        following = next(iter(await _pieces(conn, scope, index, source_id, name, chunk_rows.c.start_char >= high, limit=1)), None)
    return AroundRead(structured=True, chars=chars, low=low, high=high, pieces=pieces, following=following, **common)


# -- pinned documents ------------------------------------------------------------------------------------------------------

PIN_READ_CHUNKS = 200     # NET-NEW: chunks one pinned source is read with; a source with more is never placed (searched instead)


def _legacy_join(bodies):
    """The bodies of chunks without spans (a web page, a CSV, an older document), in order, the whole lines each repeats of the one
    before it left out (`chunk_document` carries up to OVERLAP_BYTES of whole lines into the next chunk)."""
    lines: list[str] = []
    for body in bodies:
        new = body.split("\n")
        for size in range(min(len(lines), len(new)), 0, -1):
            if lines[-size:] == new[:size]:
                new = new[size:]
                break
        lines.extend(new)
    return "\n".join(lines).strip("\n")


def _whole_document(source_id, name, kind, rows, addresses):
    """The pinned document of one source from its chunk rows in order: its sections, each with the address its passages carry. Past
    `PIN_READ_CHUNKS` rows it has no sections and `complete=False`, so it is never placed in part."""
    from agentogami.capabilities.knowledge.ingest import assemble_section
    from agentogami.capabilities.retrieval.pinned import PinnedDocument, PinnedPiece
    common = dict(source_id=source_id, ref=ref_of(source_id), name=clip(name, CARD_NAME), kind=kind)
    if len(rows) > PIN_READ_CHUNKS:
        return PinnedDocument(pieces=(), complete=False, **common)
    groups: list[tuple[tuple, list]] = []
    for row in rows:
        key = (row["section_id"], addresses.get(row["chunk_id"]) if row["section_id"] is None else None)
        if groups and groups[-1][0] == key:
            groups[-1][1].append(row)
        else:
            groups.append((key, [row]))
    pieces = []
    for _, members in groups:
        spanned = all(type(row["start_char"]) is int and type(row["end_char"]) is int for row in members)
        text = (assemble_section([(row["start_char"], row["end_char"], row["text"]) for row in members]) if spanned
                else _legacy_join([legacy_body(row["text"]) for row in members]))
        if text.strip():
            pieces.append(PinnedPiece(address=addresses.get(members[0]["chunk_id"]) or clip(name, CARD_NAME), text=text))
    return PinnedDocument(pieces=tuple(pieces), **common)


def exported_document(source, chunks):
    """The pinned document of one source of a knowledge export (`hosts/client_export_knowledge.py`: its manifest entry and its chunk
    lines), the same as `pinned_documents` reads after that export was loaded."""
    name, kind = source["source"], source["kind"]
    rows = [{"section_id": None, "start_char": None, "end_char": None, "page_from": None, "page_to": None, **chunk}
            for chunk in sorted(chunks, key=lambda chunk: chunk["position"])]
    anatomy = source.get("anatomy") if isinstance(source.get("anatomy"), dict) else {}
    paths = {section["id"]: clip(section.get("path") or section.get("title"), SECTION_CHARS) for section in anatomy.get("sections") or ()
             if isinstance(section, dict) and isinstance(section.get("id"), str) and (section.get("path") or section.get("title"))}
    columns = csv_columns(rows[0]["text"]) if rows and is_table(kind, name) else ()
    pages = anatomy.get("pages") if type(anatomy.get("pages")) is int else 0
    addresses = {row["chunk_id"]: passage_address(
        kind=kind, name=name, text=row["text"], section=paths.get(row["section_id"]),
        pages=None if row["page_from"] is None else (row["page_from"], row["page_to"]),
        many_pages=pages > 1, columns=columns) for row in rows}
    return _whole_document(source["source_id"], name, kind, rows, addresses)


async def pinned_documents(conn, scope, index, readable, pins, package=None):
    """The pinned sources `pins` ((source id, content_sha256), ...) of `index` this caller may read (`source_filter`: its tenant,
    workspace and list), each only while its stored content is the pinned one, read whole: its sections in document order,
    each with the address its passages carry (`passage_addresses`). A source with more than `PIN_READ_CHUNKS` chunks comes back with no
    sections and `complete=False`, so it is never placed in part. Order: name, then source id. A source named more than once has
    more than one content its owner approved (`hosts/golive_documents.approved_pins`), the build's first.

    When the stored content of a readable source is another one, `package(index, source id, content_sha256)` (async) is asked for the pinned
    text (a served agent's own package, `hosts/knowledge_wiring.PackagedDocuments`); without it the source is left out, with a log line."""
    wanted: dict[str, list[str]] = {}
    for source_id, sha in pins:
        wanted.setdefault(str(source_id), []).append(str(sha))
    if not wanted:
        return ()
    found = (await conn.execute(select(sources.c.source_id, sources.c.source, sources.c.kind, sources.c.content_sha256).where(
        *source_filter(scope, index, readable), sources.c.status == "ready", sources.c.source_id.in_(sorted(wanted)))
        .order_by(sources.c.source, sources.c.source_id))).all()
    documents = []
    for source_id, name, kind, sha in found:
        if sha not in wanted[source_id]:     # the document changed since the build pinned it: not the text the client approved
            kept = None if package is None else await package(index, source_id, wanted[source_id][0])
            if kept is not None:
                documents.append(kept)
            else:
                _log_left_out(readable.workspace_id, index, source_id, sha)
            continue
        rows = (await conn.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.source_id, chunk_rows.c.section_id, chunk_rows.c.text,
            chunk_rows.c.start_char, chunk_rows.c.end_char, chunk_rows.c.page_from, chunk_rows.c.page_to, sources.c.kind,
            sources.c.source).join(sources, (sources.c.client_id == chunk_rows.c.client_id)
            & (sources.c.tenant_id == chunk_rows.c.tenant_id) & (sources.c.index_name == chunk_rows.c.index_name)
            & (sources.c.source_id == chunk_rows.c.source_id)).where(*_scope(chunk_rows, scope), chunk_rows.c.index_name == index,
            chunk_rows.c.source_id == source_id).order_by(chunk_rows.c.position).limit(PIN_READ_CHUNKS + 1))).mappings().all()
        addresses = {} if len(rows) > PIN_READ_CHUNKS else await passage_addresses(conn, scope, index, rows)
        documents.append(_whole_document(source_id, name, kind, rows, addresses))
    return tuple(documents)


@functools.lru_cache(maxsize=256)   # NET-NEW: one line per changed document in a process, not one per answer
def _log_left_out(workspace_id, index, source_id, sha):
    """Without it an agent that lost a document it carries looks healthy to its operator. No name and no text."""
    logger.warning("knowledge: a document the agent carries whole was left out, its content is not the pinned one "
                   "(workspace %s, index %s, source %s)", workspace_id or "none", index, source_id)
