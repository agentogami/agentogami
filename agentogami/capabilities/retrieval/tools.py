"""R5, R6 / STUDY-2026-11 5, 7.3, 9, 12 / agentic-rag spec AR.5 / design 5 (I3), 10.1, 10.2 (I4) / the structure tools.

`search_knowledge` version 2 (a source filter, `section` and `pages` on each passage, a `<sources>` block of hit counts per source),
`list_knowledge`, `get_outline` and `find_mentions`, offered only for a backend that has `structure.StructuredRetriever` and only in
a tier (`adapter.make_retrieval_tools(tier=...)`); R6 adds `read_section`, `read_pages` and `read_around`, which need the backend's
`structure.ReadingRetriever` methods as well ('basic' offers read_around, 'full' all three). The rules, in the order the spec states them:

- Dispatch only (I3). Every body starts with `authorized_for(spec, ctx)` and reads its arguments from `.prepared.args`, never from the
  SDK's; reached outside dispatch it raises `GuardViolation` and has read nothing. Each is `EffectClass.READ`, `ApprovalNever()`,
  `scopes=frozenset()` and untrusted; none is a native tool, defers loading, requires approval or is an output function.
- Scope from the call's principal (I4), reads through the backend, which holds the host-built `Readable`. What the agent
  writes as `source` is matched against its readable sources only (`structure.resolve_sources`), so a foreign source, one on no list of
  its own and an unknown one give the same words (`render_structure.render_unreadable`).
- Untrusted text is HTML-escaped inside one data block per tool (`render_structure`, `render.render_passages`).
- Every result is cut between whole items to the size dispatch allows (`fit.fit_items`) and ends with the exact next call.
- A reading tool's text is a slice of the source's cleaned text (`reading.py`: chunks stitched by their spans, the overlap removed), shown
  inside one `<text>` block, cut as dispatch measures and ending with the exact next call: `read_section(offset=N)` or `(End of section.)`,
  `read_pages(first=N, last=L)` between whole pages (inside a page that is alone over the limit, a `read_around` call from the chunk
  holding the cut), `read_around(passage_id=<next chunk>, before=0, after=N)`. A source with no spans says it was added before
  structure reading and what to do; an out-of-range page names the page count; an ambiguous title lists up to 20 candidates.
- Citations (`tool_context_for(spec, ctx).cite`): the reading tools, one per call, the chunk where the text starts; search, one per passage shown; `find_mentions`, one per place shown;
  `list_knowledge` and `get_outline`, one per source listed, citing the source's first chunk, so the judge (hosts/quality_judge) is
  shown the card or outline the agent read and nothing it did not see.

Benchmark: literal search with a cap, counts and a cursor -> pi@a13d35a packages/coding-agent/src/core/tools/grep.ts (`literal`,
`ignoreCase`, 100 matches, one bracketed notice), deepagents@4394bcd libs/deepagents/deepagents/backends/filesystem.py:_ripgrep_search
(`rg -F`, a wall-clock timer, partial results with a note), codex@a956835 codex-rs/ext/memories/src/local/search.rs:search (a cursor
that must be a non-negative integer, a cap), hermes-agent@0a374d16 tools/file_operations_search.py:_zero_match_probe (a bare "no
matches" gives the model nothing to act on) -> see `PgvectorRetriever.mentions` and `render_structure.render_mentions` for the mapping.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, WrapValidator
from pydantic_core import PydanticCustomError
from pydantic_ai import RunContext, Tool

from agentogami.capabilities.knowledge.lexical import fold_literal
from agentogami.contracts import ApprovalNever, EffectClass, Passage, RunDeps, TenantScope, ToolSpec
from agentogami.kernel.dispatch.native import authorized_for, tool_context_for

from .fit import fit_items, fits
from .reading import absolute_at, in_contents, joined, page_bounds, piece_at, slice_runs, stitched
from .render import render_passages
from .render_structure import (
    next_call, render_candidates, render_catalog, render_error, render_mentions, render_notice, render_outline, render_text,
    render_unreadable, render_unstructured, say,
)
from .structure import MAX_SOURCE_VALUES, VALUE_CHARS, StructuredRetriever, clamp_pages, has_reading

QUERY_CHARS = 2048          # Hermes's query cap (agentic-rag spec 5; hermes_state_search.py), OBSERVED
SEARCH_TOP_K = 8            # STUDY 5: the default for a search that can be narrowed and repeated (the legacy tool keeps 25)
PHRASE_MIN, PHRASE_MAX = 2, 200   # spec 5 find_mentions
MENTIONS_DEFAULT, MENTIONS_MAX = 20, 100   # spec 5; opencode's and pi's 100 are OBSERVED
DEPTH_DEFAULT, DEPTH_MAX = 2, 6            # anatomy levels run 1 to 6 (anatomy._LEVEL_MAX)
READ_CHARS = 12_000                        # spec 5: a reading tool's text is at most 12,000 characters (the byte fit usually cuts sooner)
AROUND_DEFAULT, AROUND_MAX = 1500, 6000    # spec 5 read_around: before=1500, after=1500, each 0 to 6,000

_Value = Annotated[str, StringConstraints(min_length=1, max_length=VALUE_CHARS)]
_SOURCE_SHAPE = f"source is one ref or exact name from list_knowledge, or a list of 1 to {MAX_SOURCE_VALUES} of them"


def _one_shape(value: Any, handler: Any) -> Any:
    """A wrong `source` gets one sentence naming the right shape instead of one error per branch of the union (uc06 live run)."""
    try:
        return handler(value)
    except ValidationError:
        raise PydanticCustomError("source_shape", _SOURCE_SHAPE) from None


def _plain(value: Any) -> Any:
    """Dispatch freezes the prepared arguments (a mapping proxy, arrays as tuples); strict validation takes only plain JSON values."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _prepared(model: type[BaseModel], action: Any) -> Any:
    """The prepared arguments as `model`, thawed first: the uc06 live run (2026-11-21) lost every list of sources to a strict
    `list` check meeting dispatch's tuple."""
    return model.model_validate(_plain(action.prepared.args))


class SearchArgsV2(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=1, max_length=QUERY_CHARS)
    source: Annotated[_Value | Annotated[list[_Value], Field(min_length=1, max_length=MAX_SOURCE_VALUES)] | None,
                      WrapValidator(_one_shape)] = None
    top_k: int = Field(default=SEARCH_TOP_K, ge=1)


class ListArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    offset: int = Field(default=0, ge=0)


class OutlineArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source: _Value
    depth: int = Field(default=DEPTH_DEFAULT, ge=1, le=DEPTH_MAX)
    kind: Literal["sections", "tables", "figures", "appendices"] = "sections"    # structure.OUTLINE_KINDS
    offset: int = Field(default=0, ge=0)


class MentionsArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    phrase: str = Field(min_length=PHRASE_MIN, max_length=PHRASE_MAX)
    source: _Value | None = None
    max_results: int = Field(default=MENTIONS_DEFAULT, ge=1, le=MENTIONS_MAX)
    offset: int = Field(default=0, ge=0)


class ReadSectionArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source: _Value
    section: _Value
    offset: int = Field(default=0, ge=0)


class ReadPagesArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source: _Value
    first: int = Field(ge=1)
    last: int = Field(ge=1)


class ReadAroundArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    passage_id: _Value
    before: int = Field(default=AROUND_DEFAULT, ge=0, le=AROUND_MAX)
    after: int = Field(default=AROUND_DEFAULT, ge=0, le=AROUND_MAX)


def _spec(name: str, version: str, model: type[BaseModel]) -> ToolSpec:
    return ToolSpec(name=name, version=version, input_model=model, effect=EffectClass.READ, approval=ApprovalNever(),
                    scopes=frozenset(), untrusted=True)


SEARCH2 = _spec("search_knowledge", "2", SearchArgsV2)
LIST = _spec("list_knowledge", "1", ListArgs)
OUTLINE = _spec("get_outline", "1", OutlineArgs)
MENTIONS = _spec("find_mentions", "1", MentionsArgs)
READ_SECTION = _spec("read_section", "1", ReadSectionArgs)
READ_PAGES = _spec("read_pages", "1", ReadPagesArgs)
READ_AROUND = _spec("read_around", "1", ReadAroundArgs)

_SEARCH_TEXT = ("Search knowledge; cite returned passage ids. Each passage shows its section and pages; the <sources> block counts the "
                "hits per document. Pass source (a ref or an exact name from list_knowledge, or a list of up to 5) to search only "
                "those documents.")
_LIST_TEXT = ("List every knowledge source you can read: one card per document with its ref, language, pages, top sections and "
              "terms. This list is authoritative. Use a ref as source in the other knowledge tools. Paged by offset.")
_OUTLINE_TEXT = ("Show a document's index: its sections (to depth), or its tables, figures or appendices, with numbers and pages. "
                 "source is a ref or an exact name from list_knowledge. Paged by offset.")
_MENTIONS_TEXT = ("Find every place a phrase appears in the documents: literal text, not a pattern, matched ignoring case, Persian "
                  "and Arabic letter variants, digit forms, the half-space and line breaks, and also inside longer words. The "
                  "count per document is complete; the places are paged by offset. source narrows to one document.")


# The specs each tier offers besides fetch_passage.
TIER_SPECS = {"basic": (SEARCH2, READ_AROUND), "full": (SEARCH2, LIST, OUTLINE, MENTIONS, READ_SECTION, READ_PAGES, READ_AROUND)}


def offered_specs(tier: str | None) -> tuple[ToolSpec, ...]:
    """Every ToolSpec a spec whose `retrieval.tools` is `tier` can be offered by a local backend that has the reading methods (the host's
    test world registers them for its own checks of a live call: a tool it does not know is refused). None: today's two."""
    from .adapter import FETCH, SEARCH
    return (SEARCH, FETCH) if tier not in TIER_SPECS else (FETCH, *TIER_SPECS[tier])

_SECTION_TEXT = ("Read one section of a document: section is a section id, a number (3-2, 2.1) or a title from get_outline. A long section "
                 "continues with offset, and the result names the next call.")
_PAGES_TEXT = ("Read the text of file pages first to last (1-based), each marked --- page N ---. At most 5 pages a call; a long result "
               "names the next call. A document without pages (Word, Markdown, text) is read with read_section.")
_AROUND_TEXT = ("Read the text around a passage: before and after are the characters (0 to 6000 each) of the document before and after "
                "it. Use it to see what a found passage sits in; the result names the next call.")


def _fit_text(text: str, render, spec: ToolSpec, tool_call_id: str, cap: int = READ_CHARS) -> tuple[int, str]:
    """`(count, result)`: the most characters of `text` (at most `cap`) whose `render(count)` fits `spec`'s result limit as dispatch
    measures it, then moved back to the end of a line when that is no more than half of what fits. One character is one item, so a
    line longer than the limit is still cut; the cut never falls inside a surrogate (we cut Python `str`)."""
    count, result = fit_items(min(len(text), cap), render, spec, tool_call_id)
    if count < len(text):
        cut = text.rfind("\n", 0, count)
        if cut > 0 and cut >= count // 2:
            snapped = render(cut + 1)
            if fits(snapped, spec, tool_call_id):
                return cut + 1, snapped
    return count, result


@dataclass(frozen=True)
class StructureTools:
    search: Tool
    rest: tuple[Tool, ...]
    specs: tuple[ToolSpec, ...]      # search first, then `rest` in order


def _scope(ctx: RunContext[RunDeps]) -> TenantScope:
    principal = ctx.deps.identity.principal
    return TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)


async def _cite_cards(context, cards) -> None:
    for card in cards:
        if card.first_chunk_id is not None:
            await context.cite(card.first_chunk_id, card.first_chunk_label or card.name)


def structured_tools(retriever: StructuredRetriever, *, top_k: int, floor: float | None, marks, tier: str,
                     quality_note: str = "") -> StructureTools:
    """The tools of `tier` ('basic': search v2; 'full': also list, outline and mentions) over `retriever`. `marks` is the adapter's
    async `(ctx, passages) -> quality marks | None`; `quality_note` the adapter's text for a quality-enabled spec."""

    async def search(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(SEARCH2, ctx)
        args = _prepared(SearchArgsV2, action)
        scope = _scope(ctx)
        limit = min(args.top_k, top_k)
        values = None if args.source is None else [args.source] if isinstance(args.source, str) else list(args.source)
        found = await retriever.search_in(args.query, scope=scope, top_k=limit, sources=values)
        if found.refusal is not None:
            return render_unreadable(found.refusal)
        kept = []
        for item in found.passages:
            passage = Passage.model_validate(item.passage)     # the record's own tenant is checked again (I4)
            if passage.tenant_id == scope.tenant_id and (floor is None or passage.score >= floor):
                kept.append((item, passage))
        kept = kept[:limit]
        passages = [passage for _, passage in kept]
        where = {}
        for item, passage in kept:
            pages = None if item.pages is None else (str(item.pages[0]) if item.pages[0] == item.pages[1]
                                                     else f"{item.pages[0]}-{item.pages[1]}")
            where[passage.id] = {key: value for key, value in (("ref", item.ref), ("section", item.section), ("pages", pages)) if value}
        quality = await marks(ctx, passages)

        def rendered(count: int) -> str:
            return render_passages(passages[:count], quality, left_out=passages[count:], where=where, hits=found.hits)

        count, text = fit_items(len(passages), rendered, SEARCH2, ctx.tool_call_id)
        context = tool_context_for(SEARCH2, ctx)
        for passage in passages[:count]:    # only what the model gets is cited: the judge and the critic see what it saw
            await context.cite(passage.id, passage.source)
        return text

    async def list_knowledge(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(LIST, ctx)
        args = _prepared(ListArgs, action)
        catalog = await retriever.catalog(scope=_scope(ctx), offset=args.offset)
        count, text = fit_items(len(catalog.cards), lambda n: render_catalog(catalog, n), LIST, ctx.tool_call_id)
        await _cite_cards(tool_context_for(LIST, ctx), catalog.cards[:count])
        return text

    async def get_outline(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(OUTLINE, ctx)
        args = _prepared(OutlineArgs, action)
        outline = await retriever.outline(args.source, scope=_scope(ctx), kind=args.kind, depth=args.depth, offset=args.offset)
        if outline.refusal is not None:
            return render_unreadable(outline.refusal)
        count, text = fit_items(len(outline.entries), lambda n: render_outline(outline, n, depth=args.depth), OUTLINE,
                                ctx.tool_call_id)
        if outline.first_chunk_id is not None:
            await tool_context_for(OUTLINE, ctx).cite(outline.first_chunk_id, outline.first_chunk_label or outline.name)
        return text

    async def find_mentions(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(MENTIONS, ctx)
        args = _prepared(MentionsArgs, action)
        if len(fold_literal(args.phrase).strip()) < PHRASE_MIN:
            return render_error(f"The phrase needs at least {PHRASE_MIN} characters that are not spaces; "
                                "search_knowledge finds passages by meaning.")
        result = await retriever.mentions(args.phrase, scope=_scope(ctx), sources=None if args.source is None else [args.source],
                                          offset=args.offset, limit=args.max_results)
        if result.refusal is not None:
            return render_unreadable(result.refusal)
        count, text = fit_items(len(result.locations), lambda n: render_mentions(
            result, n, phrase=args.phrase, source=args.source, limit=args.max_results), MENTIONS, ctx.tool_call_id)
        context = tool_context_for(MENTIONS, ctx)
        cited: set[str] = set()
        for place in result.locations[:count]:      # one chunk per source with a place shown, its first (spec 5; review of R5)
            if place.ref not in cited:
                cited.add(place.ref)
                await context.cite(place.chunk_id, place.label)
        return text

    # -- R6: the reading tools. Same rules as the four above: dispatch only, scope from the principal, the backend's host-built `Readable`
    # narrows every read, a source the agent cannot read is "unknown" whatever the reason, and the text is escaped inside one block.
    # Each cites ONE chunk per call, the one where its text starts, so the judge is shown the chunk and the whole return.

    async def read_section(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(READ_SECTION, ctx)
        args = _prepared(ReadSectionArgs, action)
        found = await retriever.read_section(args.source, args.section, scope=_scope(ctx))
        if found.refusal is not None:
            return render_unreadable(found.refusal)
        runs = stitched(found.pieces)
        if not found.structured or runs is None:
            return render_unstructured("read_section", found.kind)
        if found.candidates:
            return render_candidates(args.section, found.name, found.candidates, found.candidate_total)
        section = found.section
        if section is None:
            return render_notice(f'No section matches "{args.section}" in {found.name}. List its sections with',
                                 next_call("get_outline", source=found.ref) + ".")
        text = joined(runs)
        if args.offset > len(text):
            return render_notice(f"This section has {len(text)} characters; offset {args.offset} is past its end. Start again with",
                                 next_call("read_section", source=found.ref, section=section.id, offset=0) + ".")
        rest = text[args.offset:]
        pages = None if section.page_from is None else (str(section.page_from) if section.page_from == section.page_to
                                                        else f"{section.page_from}-{section.page_to}")

        def rendered(count: int) -> str:
            end = args.offset + count
            if end < len(text):
                footer = (say(f"(Showing characters {args.offset}-{end} of {len(text)}. Continue: ") +
                          next_call("read_section", source=found.ref, section=section.id, offset=end) + ".)")
            elif found.truncated:
                footer = say("(End of what one read takes of this section; search_knowledge reaches the rest.)")
            else:
                footer = "(End of section.)"
            return render_text(rest[:count].rstrip("\n"), footer, ref=found.ref, source=found.name, section=section.id,
                               title=section.path, number=section.number, pages=pages, **{"from": args.offset, "to": end, "of": len(text)})

        count, result = _fit_text(rest, rendered, READ_SECTION, ctx.tool_call_id)
        piece = piece_at(found.pieces, absolute_at(runs, args.offset)) if runs else None
        if piece is not None:
            await tool_context_for(READ_SECTION, ctx).cite(piece.chunk_id, piece.label)
        return result

    async def read_pages(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(READ_PAGES, ctx)
        args = _prepared(ReadPagesArgs, action)
        found = await retriever.read_pages(args.source, args.first, args.last, scope=_scope(ctx))
        if found.refusal is not None:
            return render_unreadable(found.refusal)
        runs = stitched(found.pieces)
        if not found.structured or runs is None:
            return render_unstructured("read_pages", found.kind)
        if found.pages <= 1:
            return render_notice(f"{found.name} has no pages to read by: this document has a single page, so it is one continuous text. "
                                 "Find its sections with", next_call("get_outline", source=found.ref) + ", then read one with read_section.")
        span = clamp_pages(args.first, args.last, found.pages)
        if span is None:
            return render_notice(f"{found.name} has {found.pages} pages; pages {args.first} to {args.last} are not inside it. "
                                 f"Ask for pages from 1 to {found.pages}.")
        first, last = span
        wanted = min(args.last, found.pages)      # where the agent wants to end; `last` is where this call may end
        items, lows, lead = [], [], 0
        for page in range(first, last + 1):
            low, high = page_bounds(found, page)
            raw = slice_runs(runs, low, high)
            body = raw.strip("\n")
            low += len(raw) - len(raw.lstrip("\n"))      # the line breaks taken off the front still have positions: the text starts after them
            if page == first:
                lead = low - page_bounds(found, first)[0]
            note = ("(This page is part of the table of contents; its entries are taken out of the text. get_outline shows the sections "
                    "and their pages.)" if in_contents(found, page) else "")
            if not body and not note:
                note = "(No text on this page.)"
            items.append("\n".join(part for part in (f"--- page {page} ---", body, note) if part))
            lows.append(low if body else None)

        def footer_for(count: int, partial: str = "") -> str:
            end = first + count - 1
            if partial:
                return partial
            if end < wanted:
                return (say(f"(Showing pages {first}-{end} of the {wanted - first + 1} asked for. Continue: ") +
                        next_call("read_pages", source=found.ref, first=end + 1, last=wanted) + ".)")
            return say(f"(End of the document: it has {found.pages} pages.)" if end == found.pages
                                     else "(End of the pages asked for.)")

        def rendered(count: int) -> str:
            return render_text("\n\n".join(items[:count]), footer_for(count), ref=found.ref, source=found.name,
                               pages=f"{first}-{first + count - 1}" if count > 1 else str(first), of=found.pages)

        count, result = fit_items(len(items), rendered, READ_PAGES, ctx.tool_call_id)
        if count == 1 and not fits(result, READ_PAGES, ctx.tool_call_id):
            # One page alone is over the limit: cut inside it, at a line, and name the read_around call that goes on from the chunk
            # holding the cut (read_around exists wherever this tool does).
            page_low = page_bounds(found, first)[0] + lead      # where the first line of the shown text stands in the cleaned text
            marker = len(items[0].split("\n", 1)[0]) + 1

            def partial(n: int) -> str:
                position = page_low + max(0, n - marker)
                where = piece_at(found.pieces, position)
                tail = ""
                if where:
                    tail = say(f"(Page {first} is cut at the size limit. Continue: ") + next_call(
                        "read_around", passage_id=where.chunk_id, before=0, after=AROUND_MAX) + ".)"
                    if first < wanted:      # the pages asked for after this one are not lost: say how to read them
                        tail = tail[:-1] + " " + say("The other pages asked for: ") + next_call(
                            "read_pages", source=found.ref, first=first + 1, last=wanted) + ".)"
                return render_text(items[0][:n].rstrip("\n"), tail, ref=found.ref, source=found.name, pages=str(first), of=found.pages)
            _, result = _fit_text(items[0], partial, READ_PAGES, ctx.tool_call_id, cap=len(items[0]))
        starts = next((low for low in lows[:count] if low is not None), None)
        piece = None if starts is None else piece_at(found.pieces, starts)
        if piece is not None:
            await tool_context_for(READ_PAGES, ctx).cite(piece.chunk_id, piece.label)
        return result

    async def read_around(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(READ_AROUND, ctx)
        args = _prepared(ReadAroundArgs, action)
        found = await retriever.read_around(args.passage_id, scope=_scope(ctx), before=args.before, after=args.after)
        # reference get_owned's absence semantics, as fetch_passage has them: a foreign passage and an unknown id get the same words.
        if not found.found:
            return json.dumps({"error": "Passage not found."})
        if not found.structured or not found.pieces or stitched(found.pieces) is None:
            return render_unstructured("read_around", found.kind)
        pieces = found.pieces
        runs = stitched(pieces)
        # The window is [found.low, found.high) around the passage's own chunk. When it does not fit, what is left out is the text
        # BEFORE the passage first, from its far end, then the text after, from its far end, and only then the passage itself: the
        # passage is always shown (review of R6; fit_items alone keeps the leading chunks, which is only the text before it).
        core = next((piece for piece in pieces if piece.chunk_id == args.passage_id), None)
        core_low, core_high = (found.low, found.high) if core is None else (max(core.start, found.low), min(core.end, found.high))
        in_core, after_len, before_len = core_high - core_low, found.high - core_high, core_low - found.low

        def window(n: int) -> tuple[int, int]:
            """The window of `n` characters kept: the passage first, then what follows it, then what precedes it."""
            kept_core = min(n, in_core)
            kept_after = min(n - kept_core, after_len)
            kept_before = min(n - kept_core - kept_after, before_len)
            return core_low - kept_before, core_low + kept_core + kept_after

        def rendered_window(low: int, high: int) -> str:
            bits = [say(f"Characters {low}-{high} of {found.chars}." + (" Start of the document." if low == 0 else ""))]
            if low > found.low and (earlier := piece_at(pieces, low - 1)) is not None and earlier is not core:
                bits.append(say(f"The window you asked for starts at {found.low}. Earlier: ") + next_call(
                    "read_around", passage_id=earlier.chunk_id, before=min(AROUND_MAX, low - found.low), after=0) + ".")
            if high < core_high:
                bits.append(say("The passage is longer than one result and is cut here."))
            elif high < found.high:
                following = next((piece for piece in pieces if piece.end > high), None)
                bits.append(say(f"The window you asked for runs to {found.high}." + ("" if following is None else " Continue: ")) + (
                    "" if following is None else next_call("read_around", passage_id=following.chunk_id, before=0, after=max(
                        0, min(AROUND_MAX, found.high - following.end))) + "."))
            elif high >= found.chars:
                bits.append(say("End of the document."))
            elif found.following is not None:
                bits.append(say("Continue: ") + next_call("read_around", passage_id=found.following.chunk_id, before=0,
                                                          after=AROUND_DEFAULT) + ".")
            footer = "(" + " ".join(bits) + ")"
            return render_text(slice_runs(runs, low, high).strip("\n"), footer, ref=found.ref, source=found.name, passage=args.passage_id,
                               **{"from": low, "to": high, "of": found.chars})

        count, result = fit_items(found.high - found.low, lambda n: rendered_window(*window(n)), READ_AROUND, ctx.tool_call_id, keep=0)
        low, high = window(count)
        if count < found.high - found.low and high > core_high:
            # cut the far end of what follows at the end of a line when that keeps at least half of it (as `_fit_text` does)
            line = slice_runs(runs, core_high, high).rfind("\n")
            if line > (high - core_high) // 2 and fits(snapped := rendered_window(low, core_high + line + 1), READ_AROUND, ctx.tool_call_id):
                high, result = core_high + line + 1, snapped
        piece = piece_at(pieces, low)
        if piece is not None:
            await tool_context_for(READ_AROUND, ctx).cite(piece.chunk_id, piece.label)
        return result

    note = quality_note
    search_tool = Tool.from_schema(search, name=SEARCH2.name, description=_SEARCH_TEXT + note,
                                   json_schema=SearchArgsV2.model_json_schema(), takes_ctx=True)
    reading = has_reading(retriever)      # R6: a backend with the structure methods only keeps the R5 tools whatever the tier
    around = (Tool.from_schema(read_around, name=READ_AROUND.name, description=_AROUND_TEXT,
                               json_schema=ReadAroundArgs.model_json_schema(), takes_ctx=True),)
    if tier == "basic":
        return StructureTools(search_tool, around if reading else (), (SEARCH2, *((READ_AROUND,) if reading else ())))
    rest = (Tool.from_schema(list_knowledge, name=LIST.name, description=_LIST_TEXT, json_schema=ListArgs.model_json_schema(),
                             takes_ctx=True),
            Tool.from_schema(get_outline, name=OUTLINE.name, description=_OUTLINE_TEXT, json_schema=OutlineArgs.model_json_schema(),
                             takes_ctx=True),
            Tool.from_schema(find_mentions, name=MENTIONS.name, description=_MENTIONS_TEXT,
                             json_schema=MentionsArgs.model_json_schema(), takes_ctx=True))
    if not reading:
        return StructureTools(search_tool, rest, (SEARCH2, LIST, OUTLINE, MENTIONS))
    more = (Tool.from_schema(read_section, name=READ_SECTION.name, description=_SECTION_TEXT,
                             json_schema=ReadSectionArgs.model_json_schema(), takes_ctx=True),
            Tool.from_schema(read_pages, name=READ_PAGES.name, description=_PAGES_TEXT,
                             json_schema=ReadPagesArgs.model_json_schema(), takes_ctx=True), *around)
    return StructureTools(search_tool, rest + more, (SEARCH2, LIST, OUTLINE, MENTIONS, READ_SECTION, READ_PAGES, READ_AROUND))
