"""05.59 / (a) and (b): the big picture of a site before it is read, and of the sources just read. No model, no network.

Claude Code, opencode and Hermes explore a structure first, read a few things, and keep one short note; none of them summarises
every file with a model. These two functions are the free part of that: a short structure the brain reads before it picks pages
(a), and an outline of what an ingest read (b), so the brain samples a few passages by purpose and never asks for everything.
Both are deterministic, bounded, never raise, and never drop anything silently: what does not fit is counted in a last line.

Pattern from hermes-agent@0a374d16 tools/web_tools_truncate.py:_truncate_with_footer (deterministic, no model: a capped read ends
with a footer that says how much is shown of how much) and tools/web_tools.py:web_extract_tool (L385: a per-page character budget).
The outline replaces the first-10-sources digest of (G8), which Pattern-copied reference-connector-app@da15eb2
backend/app/setup/tools.py (show_findings: what was read, one row per page).
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter
from pathlib import PurePath
from urllib.parse import unquote, urlsplit

from agentogami.capabilities.knowledge.text_normal import normalize_knowledge_text

OVERVIEW_LINES = 40      # NET-NEW ("about 40 lines"): a 1,200-page site reads as one screen
OVERVIEW_EXAMPLES = 3    # NET-NEW: titles shown per line
OVERVIEW_PER_PARENT = 3  # NET-NEW: second-level lines shown under one section
OUTLINE_CAP = 4000       # NET-NEW ("about 4,000 characters"): the outline is read on every ingest
OUTLINE_SECTIONS = 12    # NET-NEW: sections that get a header; the others are counted in the last line
OUTLINE_HEADINGS = 6
OUTLINE_OPENING_CHARS = 300  # NET-NEW: the brain learns each document's topic from the ingest outline instead of extra searches;
                             # measured on the owner's PDFs: the first line was a cover line ("ریاست جمهوری") and told it nothing.
                             # 8 documents x about 330 characters per line fit OUTLINE_CAP; more are trimmed as before
OUTLINE_MIN_LINE = 25        # NET-NEW: a line shorter than this (cover page, logo, name, page number) is not the topic
_OPENING_SCAN_LINES = 2000   # NET-NEW: how far down a document with only short lines is searched; then the first line is used
_RESERVE = 320           # room kept for the last line, which counts what was left out
_EXTENSION = re.compile(r"\.(html?|php|aspx?|jsp)$", re.I)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _clip(value, limit):
    """One line of at most `limit` characters: control characters and runs of spaces collapse; a cut ends with an ellipsis."""
    value = " ".join(_CONTROL.sub(" ", str(value)).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _plural(count, word):
    return f"{count:,} {word}" if count == 1 else f"{count:,} {word}s"


def _segments(url):
    """The path of a URL as readable segments (a percent-encoded Persian slug is read back as text)."""
    return [unquote(piece) for piece in urlsplit(url).path.split("/") if piece]


# -- (a) the site overview ------------------------------------------------------------------------------------------------

def _slug_title(url):
    """A readable title from the address alone (no page was read): the last segment, spaces for dashes, no extension. A segment
    that is only a number says nothing, so it gives none."""
    parts = _segments(url)
    if not parts:
        return ""
    title = _clip(re.sub(r"[-_+]+", " ", _EXTENSION.sub("", parts[-1])), 40)
    return "" if re.fullmatch(r"[\d\s.]*", title) else title


def _examples(urls):
    seen = []
    for url in urls:
        title = _slug_title(url)
        if title and title not in seen:
            seen.append(title)
            if len(seen) == OVERVIEW_EXAMPLES:
                break
    return seen


def _section_key(url):
    """The overview's section of a URL: `/` for the top level, else `/<first segment>/*`. ONE rule for the overview the brain is
    told and the card the client ticks on, so the two always count the same pages."""
    parts = _segments(url)
    return "/" if len(parts) <= 1 else _clip(f"/{parts[0]}/*", 60)


def _overview_line(label, urls, indent=""):
    text = f"{indent}{label:<24} {_plural(len(urls), 'page'):>10}"
    titles = _examples(urls)
    if titles:
        text += "  e.g. " + "; ".join(titles)
    return text if len(text) <= 160 else text[:159] + "…"


def site_overview(entries, *, truncated=False, max_lines=OVERVIEW_LINES):
    """The structure of the pages `propose_pages` found, as at most `max_lines` lines.

    `entries` are `{"url", "noise"}` in discovery order. One line per first path segment (`/blog/*`, with the single-segment
    pages together as `/`), biggest first, with the exact page count and a few example titles taken from the addresses; under
    the biggest sections their biggest second-level groups (`/blog/2024/*`). Sections that do not fit are counted in one last
    line, so the counts always add up to the number of pages. An empty list gives an empty list."""
    pages = [(entry["url"], tuple(entry.get("noise") or ())) for entry in entries]
    if not pages:
        return []
    first = urlsplit(pages[0][0])
    sections, groups = {}, {}
    for url, _ in pages:
        parts = _segments(url)
        key = _section_key(url)
        sections.setdefault(key, []).append(url)
        if len(parts) >= 3:
            groups.setdefault((key, _clip(f"/{parts[0]}/{parts[1]}/*", 60)), []).append(url)
    header = f"Site: {first.scheme}://{first.netloc} — {len(pages):,} pages found"
    if truncated:
        header += " (the discovery limit; the site may have more)"
    noise = Counter(label for _, labels in pages for label in labels)
    noise_line = ("Probably not worth reading (marked on each page): "
                  + ", ".join(f"{count:,} {label}" for label, count in noise.most_common())) if noise else None
    room = max_lines - 1 - (noise_line is not None)
    ordered = sorted(sections.items(), key=lambda item: (item[0] != "/", -len(item[1]), item[0]))
    shown, rest = (ordered, []) if len(ordered) <= room else (ordered[:room - 1], ordered[room - 1:])
    spare = room - len(shown) - bool(rest)
    # The biggest second-level groups of the sections that are shown fill the lines that are left.
    shown_keys = {key for key, _ in shown}
    wanted = sorted(((key, sub, urls) for (key, sub), urls in groups.items() if len(urls) >= 2 and key in shown_keys),
                    key=lambda item: (-len(item[2]), item[1]))
    kept, per_parent = [], Counter()
    for key, sub, urls in wanted:
        if len(kept) < spare and per_parent[key] < OVERVIEW_PER_PARENT:
            kept.append((key, sub, urls))
            per_parent[key] += 1
    lines = [header]
    for key, urls in shown:
        lines.append(_overview_line("/ (top level)" if key == "/" else key, urls))
        lines.extend(_overview_line(sub, sub_urls, "  ") for parent, sub, sub_urls in kept if parent == key)
    if rest:
        lines.append(f"… {len(rest):,} more sections ({_plural(sum(len(urls) for _, urls in rest), 'page')})")
    if noise_line:
        lines.append(noise_line)
    return lines


# 05.59 page choice: the card the client ticks on. Same grouping as `site_overview`, but every section and every
# page is there (the overview folds the small sections into its last line). Titles and paths come from the address alone and are
# untrusted text: control characters are removed and nothing here is ever HTML.
CARD_TITLE_CHARS = 80   # NET-NEW: a card row shows one line of the title; the address is the page's full name


_ACRONYMS = {word.lower(): word for word in ("AI", "LLM", "LLMs", "MCP", "RAG", "GPT", "API", "FAQ", "SEO", "UI", "UX", "PDF", "CRM", "SaaS")}


def _card_title(url):
    parts = _segments(url)
    if not parts:
        return ""
    title = _clip(re.sub(r"[-_+]+", " ", _EXTENSION.sub("", parts[-1])), CARD_TITLE_CHARS)
    if re.fullmatch(r"[\d\s.]*", title):
        return ""
    # A Latin-script title starts with a capital ("Contact us") and writes the known acronyms as whole words ("AI agents");
    # Persian and other scripts are left as they are.
    if not (title[:1].isascii() and title[:1].isalpha()):
        return title
    words = [_ACRONYMS.get(word.lower(), word) for word in title.split(" ")]
    return words[0][:1].upper() + words[0][1:] + "".join(" " + word for word in words[1:])


def site_sections(entries):
    """The pages `propose_pages` found as the card's sections: `[{"route", "total", "suggested", "pages"}]`, the top level first
    and then the biggest section first (the overview's order). `entries` are `{"url", "noise", "suggested"}` in discovery order;
    each page is `{"url", "title", "path", "noise", "suggested"}`. `route` is `/` or `/<first segment>`; its overview key is
    `/` or `route + "/*"`. An empty list gives an empty list. Never raises."""
    grouped = {}
    for entry in entries:
        url = entry["url"]
        parts = urlsplit(url)
        query = f"?{_clip(parts.query, 120)}" if parts.query else ""
        grouped.setdefault(_section_key(url), []).append({
            "url": url, "title": _card_title(url), "path": _clip(unquote(parts.path) or "/", 200) + query,
            "noise": [str(label) for label in entry.get("noise") or ()], "suggested": bool(entry.get("suggested"))})
    ordered = sorted(grouped.items(), key=lambda item: (item[0] != "/", -len(item[1]), item[0]))
    return [{"route": key[:-2] if key.endswith("/*") else key, "total": len(pages),
             "suggested": sum(page["suggested"] for page in pages), "pages": pages} for key, pages in ordered]


# -- (b) the ingest outline -----------------------------------------------------------------------------------------------

def _headings(text, limit):
    """The h1-h3 markdown headings of a document, found line by line (no regex over the whole text, so a hostile line cannot
    make it slow), at most `limit`."""
    found = []
    for line in io.StringIO(text):
        line = line[:400]
        body = line.lstrip(" ")
        if len(line) - len(body) > 3:
            continue
        hashes = len(body) - len(body.lstrip("#"))
        if 1 <= hashes <= 3 and body[hashes:hashes + 1] in (" ", "\t"):
            heading = body[hashes:].strip().rstrip("#").strip()
            if heading:
                found.append(heading)
                if len(found) >= limit:
                    break
    return found


def _csv_shape(text):
    """(columns, rows) of a CSV text, or None when it cannot be read as a table."""
    try:
        rows = csv.reader(io.StringIO(text))
        header = next(rows, None)
        while header is not None and not any(cell.strip() for cell in header):
            header = next(rows, None)
        if not header:
            return None
        return header, sum(1 for row in rows if any(cell.strip() for cell in row))
    except csv.Error:
        return None


def _opening(text):
    """How a document without headings opens: the first substantive text, as one line.

    Lines shorter than OUTLINE_MIN_LINE are skipped (a cover page, a logo, a name, a page number), then the following lines are
    joined, whitespace collapsed, up to OUTLINE_OPENING_CHARS. Persian presentation forms, Arabic yeh/kaf and tatweel are read as
    plain Persian (text_normal). A converter's coverage warning is not the topic. When no line qualifies, the old behaviour: the
    first non-empty line, at most 80 characters."""
    first, preview, used = "", [], 0
    for number, raw in enumerate(io.StringIO(text)):
        if number >= _OPENING_SCAN_LINES:
            break
        line = " ".join(normalize_knowledge_text(_CONTROL.sub(" ", raw[:1000])).split())
        if not line:
            continue
        first = first or line
        if not preview and (len(line) < OUTLINE_MIN_LINE or line.startswith("[EXTRACTION COVERAGE WARNING")):
            continue
        preview.append(line)
        used += len(line) + 1
        if used >= OUTLINE_OPENING_CHARS:
            break
    return _clip(" ".join(preview), OUTLINE_OPENING_CHARS) if preview else _clip(first, 80)


def _section(source):
    if "://" in source[:12]:
        parts = _segments(source)
        return "/" + _clip(parts[0], 40) if len(parts) >= 2 else "/ top level"
    return "documents"


def _describe(source, title, text, headings):
    """(section, one line, characters) of one source read."""
    source, title, text = str(source or ""), str(title or ""), str(text or "")
    name = _clip(title or source, 100)
    if PurePath(title or source).suffix.lower() == ".csv":
        shape = _csv_shape(text)
        if shape is None:
            detail = "CSV (not readable as a table)"
        else:
            columns, rows = shape
            names = ", ".join(_clip(column, 30) for column in columns[:24])
            detail = (f"CSV, {_plural(rows, 'row')}, {_plural(len(columns), 'column')}: {names}"
                      + (f", … ({len(columns) - 24} more)" if len(columns) > 24 else ""))
    else:
        found = [_clip(heading, 50) for heading in (headings or ()) if heading is not None and str(heading).strip()]
        found = found or [_clip(heading, 50) for heading in _headings(text, OUTLINE_HEADINGS + 1)]
        if found:
            detail = "; ".join(found[:OUTLINE_HEADINGS]) + ("; …" if len(found) > OUTLINE_HEADINGS else "")
        else:
            detail = "opens: " + _opening(text)
    return _section(source), f"  {name} | {len(text):,} characters | {detail}", len(text)


def ingest_outline(entries, *, cap=OUTLINE_CAP):
    """What an ingest read, as `{"sources", "characters", "lines"[, "not_listed"]}`, for the brain's tool result.

    `entries` are `(source, title, text, headings)` in reading order: a page brings the h1-h3 it was parsed with, a document
    its markdown headings, a CSV its columns and row count. The lines group the sources by section (the first path segment, or
    "documents"), biggest section first, each with its count and size; below it its sources in reading order, one line each
    (title, size, headings or how it opens). Sources are listed one section after another in turn until `cap` characters
    (the last line included) are used, so every section keeps a sample. What is not listed is counted in the last line
    and in `not_listed`: the brain sees the whole shape, not a silent cut. Never raises and calls no model; a model that wants
    more searches the knowledge or opens a passage."""
    described = []
    for source, title, text, headings in entries:
        try:
            described.append(_describe(source, title, text, headings))
        except Exception:                      # a hostile source never stops the ingest result
            described.append(("documents", f"  {_clip(title or source, 100)} | outline unavailable", len(str(text or ""))))
    outline = {"sources": len(described), "characters": sum(size for _, _, size in described), "lines": []}
    if not described:
        return outline
    sections = {}
    for section, line, size in described:
        sections.setdefault(section, []).append((line, size))
    ordered = sorted(sections.items(), key=lambda item: (-len(item[1]), item[0]))
    shown, hidden = ordered[:OUTLINE_SECTIONS], ordered[OUTLINE_SECTIONS:]
    headers = {name: _clip(f"{name} ({_plural(len(items), 'source')}, {sum(size for _, size in items):,} characters)", 160)
               for name, items in shown}
    budget = cap - _RESERVE - sum(len(text) + 1 for text in headers.values())
    taken = {name: 0 for name, _ in shown}
    progressed = True
    while progressed:                          # one source from each section in turn: every section keeps a sample
        progressed = False
        for name, items in shown:
            if taken[name] < len(items):
                line = items[taken[name]][0]
                if len(line) + 1 <= budget:
                    budget -= len(line) + 1
                    taken[name] += 1
                    progressed = True
    for name, items in shown:
        outline["lines"].append(headers[name])
        outline["lines"].extend(line for line, _ in items[:taken[name]])
    left = [(name, items[taken.get(name, 0):]) for name, items in ordered]
    count = sum(len(items) for _, items in left)
    if count:
        size = sum(size for _, items in left for _, size in items)
        by = ", ".join(f"{name} {len(items):,}" for name, items in left if items)
        last = f"… {_plural(count, 'more source')} not listed ({size:,} characters): {by}"
        outline["lines"].append(last if len(last) < _RESERVE else last[:_RESERVE - 2] + "…")
        outline["not_listed"] = {"sources": count, "characters": size}
    return outline
