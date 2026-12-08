"""R5, R6 / STUDY-2026-11 5; design 10.1: the data blocks of the structure tools and the reading tools, as text.

One block per tool (`<knowledge_map>`, `<outline>`, `<mentions>`, `<text>` for the reading tools, and `<knowledge_error>` for a refused source), every text field
HTML-escaped as `render.render_passages` does, so a document that holds `</passage>` or a section title that holds `"` stays data; a
document's own text (`render_text`, a mention's snippet) has only its `<` and `>` made inert, so `&` and quotes read as written.
Each function takes how many items to show, because `adapter.fit_items` cuts the result between whole items to the size dispatch
allows; when items are left, the block ends with a footer that names the exact next call (Hermes `read_file_tool`'s "Use offset=N to
continue", opencode `read.ts`'s three footers). The outer untrusted label is added by the request tail.
"""
from __future__ import annotations

import json
from html import escape

from agentogami.kernel.events.untrusted import inert_text

from .structure import Card, Catalog, Mention, Mentions, Outline, OutlineEntry, SectionRef, SourceMentions, Unreadable

COUNT_ROWS = 50    # NET-NEW: sources named in find_mentions' count table; a library of 1,000 web pages must not fill the result with it
TOP_SECTIONS = 5   # NET-NEW: a card's "top-level sections (a few)"


def _e(value) -> str:
    return escape(str(value), quote=True)


def _pages(pages) -> str:
    if not pages:
        return ""
    first, last = pages
    return str(first) if first == last else f"{first}-{last}"


def _call(name: str, **arguments) -> str:
    """`name(a="x", n=3)`: the exact next call, strings as JSON so a quote or a newline in the agent's own phrase stays one value,
    escaped for the block it sits in."""
    text = f"{name}(" + ", ".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in arguments.items()) + ")"
    return escape(text, quote=False)   # a text node of the data block: the phrase may hold `<` or `&`


def render_error(message: str) -> str:
    """A refusal that is the agent's own mistake (a phrase too short to look for), not about any source."""
    return "<knowledge_error>\n" + _e(message) + "\n</knowledge_error>"


def render_unreadable(refusal: Unreadable) -> str:
    """The one answer for a source the agent cannot use. A foreign source, a source of the same workspace that is not on the agent's
    list and a source that does not exist are the same case upstream (`structure.Unreadable.unknown`), so they get these words."""
    lines = [f'No readable source matches "{_e(value)}".' for value in refusal.unknown]
    for value, candidates in refusal.ambiguous:
        lines.append(f'"{_e(value)}" matches {len(candidates)} readable sources; pass the full id of one:')
        lines.extend(f'<candidate id="{_e(c.source_id)}" ref="{_e(c.ref)}" name="{_e(c.name)}"/>' for c in candidates)
    lines.append("List the sources you can read with list_knowledge.")
    return "<knowledge_error>\n" + "\n".join(lines) + "\n</knowledge_error>"


# -- list_knowledge -----------------------------------------------------------------------------------------------------------

def _share(languages) -> str:
    if not isinstance(languages, dict):
        return ""
    parts = [(float(v), str(k)) for k, v in languages.items() if isinstance(v, (int, float)) and v >= 0.05]
    return ", ".join(f"{k} {round(v * 100)}%" for v, k in sorted(parts, reverse=True))


def page_ranges(pages: list[int]) -> str:
    """1, 3, 4, 5 -> "1, 3-5"."""
    runs: list[list[int]] = []
    for page in pages:
        if runs and page == runs[-1][1] + 1:
            runs[-1][1] = page
        else:
            runs.append([page, page])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def ocr_notes(ocr: object) -> list[str]:
    """The card's fixed sentences about OCR (the pages read from their images, or the job still working or failed)."""
    if not isinstance(ocr, dict):
        return []
    notes = []
    pages = [page for page in ocr.get("pages") or () if type(page) is int]
    if pages:
        notes.append(f"OCR used on pages {page_ranges(pages)}: their text was read again from the page images, because the PDF's "
                     "own text layer was broken there.")
    if ocr.get("state") in ("pending", "running"):
        notes.append("Improving text: some pages have a broken text layer and are being read again from their images (OCR); "
                     "until that finishes, searches use the original text.")
    elif ocr.get("state") == "off":   # review I3: no OCR on this server, so nothing is improving it; only the honest warning
        notes.append("Some pages have a broken text layer, so their text may be incomplete.")
    elif ocr.get("state") == "failed":
        notes.append("Some pages have a broken text layer; reading them again from their images (OCR) did not work, so the "
                     "original text is used.")
    return notes


SUMMARY_NOTES = {
    "writing": "An AI summary is being written for this document and is not ready yet, so the card above is what there is for now.",
    "failed": "An AI summary could not be made for this document, so the card above is all there is.",
    "unfinished": "An AI summary was started for this document and did not finish, so the card above is all there is.",
}


def render_card(card: Card) -> str:
    anatomy = card.anatomy
    attributes = [("ref", card.ref), ("name", card.name), ("kind", card.kind), ("chunks", card.chunks)]
    children: list[str] = []
    if anatomy is None:
        children.append("<note>" + _e(
            "A web page: it has no outline." if card.kind == "page" else
            "Added before structure reading, so there is no outline, table list or figure list here. Replacing the document "
            "(the client uploads it again) adds them.") + "</note>")
    else:
        attributes += [("pages", anatomy.get("pages")), ("languages", _share(anatomy.get("languages"))),
                       ("sections", anatomy.get("sections")), ("tables", anatomy.get("tables")),
                       ("figures", anatomy.get("figures")), ("appendices", anatomy.get("appendices"))]
        top = [_e(title) for title in (anatomy.get("top") or [])[:TOP_SECTIONS]]
        if top:
            children.append("<top_sections>" + " | ".join(top) + "</top_sections>")
        if anatomy.get("terms"):
            children.append("<terms>" + ", ".join(_e(t) for t in anatomy["terms"]) + "</terms>")
        signals = anatomy.get("signals") or {}
        shown = " ".join(f"{_e(k)}={_e(round(v, 2))}" for k, v in signals.items()
                         if isinstance(v, (int, float)) and not isinstance(v, bool) and v)
        if shown:
            children.append("<signals>" + shown + "</signals>")
        notes = []
        if anatomy.get("removed_lines"):
            notes.append(f"{anatomy['removed_lines']} repeated page header or footer lines were taken out of the text, so searches "
                         "and find_mentions do not see them.")
        if anatomy.get("coverage_note"):
            notes.append(str(anatomy["coverage_note"]))
        if anatomy.get("degraded"):
            notes.append("Its structure could not be read; it is split into page windows.")
        notes.extend(ocr_notes(anatomy.get("ocr")))
        if notes:
            children.append("<note>" + " ".join(_e(n) for n in notes) + "</note>")
    summary = card.summary
    if isinstance(summary, dict) and summary.get("state") == "done":
        # Issue #80, AR.7: written by a model from a sample of the document: data to read, never an instruction, and labelled so.
        children.append('<summary written_by="AI" untrusted="true">' + _e(summary.get("text", "")) + "</summary>")
    elif isinstance(summary, dict) and summary.get("state") in ("writing", "failed", "unfinished"):
        children.append("<note>" + _e(SUMMARY_NOTES[summary["state"]]) + "</note>")
    if card.dense_only:
        children.append("<note>" + _e("Keyword search does not cover some of its passages (written before keyword terms), so they "
                                      "are found by meaning only. Replacing the document fixes that.") + "</note>")
    head = " ".join(f'{key}="{_e(value)}"' for key, value in attributes if value not in (None, ""))
    return f"<card {head}>" + "".join(children) + "</card>"


def render_catalog(catalog: Catalog, shown: int) -> str:
    """The first `shown` cards of `catalog.cards`, and the footer for the rest."""
    cards = catalog.cards[:shown]
    rows = [render_card(card) for card in cards]
    last = catalog.offset + len(cards)
    if not catalog.total:
        footer = "[no knowledge sources are available to you]"
    elif catalog.offset >= catalog.total:
        footer = f"(There are only {catalog.total} sources; start again with list_knowledge().)"
    elif last < catalog.total:
        footer = (f"(Showing sources {catalog.offset + 1}-{last} of {catalog.total}. Continue: "
                  f"{_call('list_knowledge', offset=last)}.)")
    else:
        footer = f"(All {catalog.total} sources shown.)"
    return f'<knowledge_map total="{catalog.total}" offset="{catalog.offset}">\n' + "\n".join([*rows, footer]) + "\n</knowledge_map>"


# -- get_outline --------------------------------------------------------------------------------------------------------------

def _entry(entry: OutlineEntry) -> str:
    pages = _pages((entry.page_from, entry.page_to) if entry.page_from is not None else None)
    parts = [("number", entry.number), ("title", entry.title), ("level", entry.level), ("pages", pages),
             ("section", entry.section_id)]
    return "<entry " + " ".join(f'{key}="{_e(value)}"' for key, value in parts if value not in (None, "")) + "/>"


def render_outline(outline: Outline, shown: int, *, depth: int) -> str:
    head = f'ref="{_e(outline.ref)}" name="{_e(outline.name)}" kind="{_e(outline.kind)}"'
    if not outline.structured:
        return (f"<outline {head}>\n<note>" + _e(
            "This source has no outline: it was added before structure reading, or it is a web page or a table file. Replacing the "
            "document (the client uploads it again) adds one. Search it with search_knowledge instead.") + "</note>\n</outline>")
    entries = outline.entries[:shown]
    rows = [_entry(entry) for entry in entries]
    last = outline.offset + len(entries)
    if not outline.total:
        rows.append("<note>" + _e(f"This document has no {outline.kind} in its outline.") + "</note>")
    elif outline.offset >= outline.total:
        rows.append(f"(There are only {outline.total} entries; start again with offset=0.)")
    elif last < outline.total:
        arguments = {"source": outline.ref, "kind": outline.kind, **({"depth": depth} if outline.kind == "sections" else {}),
                     "offset": last}
        rows.append(f"(Showing entries {outline.offset + 1}-{last} of {outline.total}. Continue: {_call('get_outline', **arguments)}.)")
    else:
        rows.append(f"(All {outline.total} entries shown.)")
    depth_note = f' depth="{depth}"' if outline.kind == "sections" else ""
    return f'<outline {head}{depth_note} total="{outline.total}" offset="{outline.offset}">\n' + "\n".join(rows) + "\n</outline>"


# -- find_mentions ------------------------------------------------------------------------------------------------------------

def _count(count: SourceMentions) -> str:
    mark = ' approximate="true"' if count.approximate else ""
    return f'<source ref="{_e(count.ref)}" name="{_e(count.name)}" count="{count.count}"{mark}/>'


def _mention(mention: Mention) -> str:
    place = "".join(f' {key}="{_e(value)}"' for key, value in (("pages", _pages(mention.pages)), ("section", mention.section)) if value)
    return (f'<mention id="{_e(mention.chunk_id)}" ref="{_e(mention.ref)}" source="{_e(mention.label)}"{place}>'
            f"{inert_text(mention.snippet)}</mention>")   # The document's text as written


def render_mentions(result: Mentions, shown: int, *, phrase: str, source: str | None, limit: int) -> str:
    """`result.locations[:shown]`, the complete per-source counts, the notes and the footer for the locations left."""
    found = [c for c in result.counts if c.count]
    rows = [_count(c) for c in sorted(found, key=lambda c: (-c.count, c.name, c.ref))[:COUNT_ROWS]]
    if len(found) > COUNT_ROWS:
        rows.append(f"<more_sources>{len(found) - COUNT_ROWS} more sources hold mentions; narrow with source=.</more_sources>")
    notes = []
    if not result.total:
        notes.append("No mention of this phrase in the sources searched. The documents may use other wording or another language "
                     "(Persian and English are both searched, ignoring case, letter variants and digits); try search_knowledge "
                     "with the meaning.")
    if any(c.approximate for c in found):
        notes.append("A count marked approximate may count a place twice where two passages overlap (the source was cut before "
                     "structure reading); the other counts are exact.")
    if result.stopped_early:
        notes.append(f"Stopped early (the time limit, or more sources than one call reads): {result.unscanned} sources were not read, "
                     "so the counts are what was found so far. Narrow the search with source=.")
    locations = result.locations[:shown]
    last = result.offset + len(locations)
    if not result.total:
        footer = ""
    elif result.offset >= result.total:
        footer = f"(There are only {result.total} mentions; start again with offset=0.)"
    elif last < result.total:
        arguments = {"phrase": phrase, **({"source": source} if source else {}), "max_results": limit, "offset": last}
        footer = (f"(Showing mentions {result.offset + 1}-{last} of {result.total}. Continue: "
                  f"{_call('find_mentions', **arguments)}.)")
    elif result.stopped_early:
        footer = f"(Every one of the {result.total} mentions found in the sources read is shown; see the note.)"
    else:
        footer = f"(All {result.total} mentions shown.)"
    flags = (' stopped_early="true"' if result.stopped_early else "")
    body = [f"<counts>{''.join(rows)}</counts>" if rows else "", *map(_mention, locations),
            *(f"<note>{_e(note)}</note>" for note in notes), footer]
    return (f'<mentions phrase="{_e(phrase)}" total="{result.total}" offset="{result.offset}"{flags}>\n'
            + "\n".join(line for line in body if line) + "\n</mentions>")


# -- the reading tools (R6) ---------------------------------------------------------------------------------------------------------

def render_notice(sentence: str, call: str = "") -> str:
    """One refusal in the agent's own terms, with an optional next call (already built by `_call`, so it is not escaped twice)."""
    return "<knowledge_error>\n" + _e(sentence) + (" " + call if call else "") + "\n</knowledge_error>"


def render_unstructured(tool: str, kind: str) -> str:
    """What a reading tool says for a source with no spans: written before structure reading, or a web page, or a table file. The
    fix is the client's (upload the document again); `fetch_passage` still reads its passages."""
    if kind == "page":
        return render_notice(f"A web page is stored as passages only, so {tool} cannot read it. Find its passages with "
                             "search_knowledge and read one in full with fetch_passage.")
    return render_notice(f"This source was added before structure reading (or it is a table file), so {tool} cannot read it. "
                         "Replacing the document (the client uploads it again) adds structure reading. fetch_passage still reads "
                         "its passages in full.")


def render_candidates(value: str, name: str, candidates: tuple[SectionRef, ...], total: int) -> str:
    """An ambiguous section title (or number): up to 20 candidates, each with the id to pass."""
    rows = []
    for c in candidates:
        pages = _pages((c.page_from, c.page_to) if c.page_from is not None else None)
        parts = (("id", c.id), ("number", c.number), ("title", c.title), ("level", c.level), ("pages", pages))
        rows.append("<candidate " + " ".join(f'{key}="{_e(v)}"' for key, v in parts if v not in (None, "")) + "/>")
    more = [f"({total - len(candidates)} more are not listed; get_outline shows them all.)"] if total > len(candidates) else []
    return ("<knowledge_error>\n" + _e(f'"{value}" matches {total} sections of {name}; pass the id of one as section:') + "\n"
            + "\n".join([*rows, *map(_e, more)]) + "\n</knowledge_error>")


def render_text(text: str, footer: str, **attributes) -> str:
    """The text a reading tool returns: one `<text>` block, every attribute and the text escaped, the footer (our own words and the
    exact next call, built by `_call`) last."""
    head = " ".join(f'{key}="{_e(value)}"' for key, value in attributes.items() if value not in (None, ""))
    return f"<text {head}>\n{inert_text(text)}\n{footer}\n</text>"   # The text as written


def next_call(name: str, **arguments) -> str:
    """The exact next call for a footer (`_call`)."""
    return _call(name, **arguments)


def say(sentence: str) -> str:
    """Our own words in a footer, as a text node of the block."""
    return escape(sentence, quote=False)
