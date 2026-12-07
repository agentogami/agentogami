"""R5 / STUDY-2026-11 5, 7.3, 9 / agentic-rag spec AR.5: the optional structure protocol of a retrieval backend, and its records.

`agentogami.contracts.Retriever` (search, fetch) is semver'd and does not change. A backend that can also narrow a search to some
sources, list its sources, read a document's outline and find every mention of a phrase says so by having the four methods of
`StructuredRetriever`, as one that binds a cosine floor has `with_cosine_floor` (`adapter.CosineFloorRetriever`). The retrieval
capability then offers the extra tools (`tools.py`); a backend without them (a hosted index, the offline fakes) keeps today's two.

The records are plain data. Each answer that names sources the agent asked for carries a `refusal` instead of data when any of them
cannot be used. A source outside the agent's readable set, one in the same workspace but not on the agent's list, and one that does
not exist are ONE case, `Unreadable.unknown`: the backend only ever looks at readable sources, so it
cannot tell the three apart and neither can its answer.

Design: sections 5 (tools through dispatch), 8.1 (one writer per table; these are reads), 10.1 (untrusted data), I3, I4.
"""
from __future__ import annotations

import inspect
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import FunctionType
from typing import Protocol, runtime_checkable

from agentogami.capabilities.knowledge.lexical import fold_literal
from agentogami.contracts import Passage, TenantScope

# The names of every knowledge tool the retrieval capability can offer. Four lists must agree with it: the host's scope guard
# (`hosts/knowledge_scope._KNOWLEDGE_TOOLS`), the test world's access check, the quality judge's knowledge tools and the census;
# they all import this one.
READING_TOOL_NAMES = frozenset({"read_around", "read_section", "read_pages"})      # R6: the three reading tools
KNOWLEDGE_TOOL_NAMES = frozenset({"search_knowledge", "fetch_passage", "list_knowledge", "get_outline", "find_mentions"}) | READING_TOOL_NAMES

REF_CHARS = 12              # spec 5 "Source refs": the first 12 hex characters of the source id
MIN_REF_PREFIX = 4          # NET-NEW: a shorter prefix is not a ref (it would name half the library); it is "unknown"
MAX_SOURCE_VALUES = 5       # STUDY 5: `source` takes a ref, a name, or a list of up to 5
VALUE_CHARS = 200           # NET-NEW: the longest source ref, name, section or passage id a tool takes (a ref is 12 characters)
OUTLINE_KINDS = ("sections", "tables", "figures", "appendices")


def ref_of(source_id: str) -> str:
    """The ref the agent uses for a source: the first 12 characters of its id (stable, so a prompt may hold it)."""
    return source_id[:REF_CHARS]


@dataclass(frozen=True)
class SourceName:
    ref: str
    name: str
    source_id: str = ""


@dataclass(frozen=True)
class Unreadable:
    """Why a call named sources it cannot use. `unknown`: values that match no READABLE source (foreign, unlisted and absent alike).
    `ambiguous`: (value, the readable sources it matches), two or more."""
    unknown: tuple[str, ...] = ()
    ambiguous: tuple[tuple[str, tuple[SourceName, ...]], ...] = ()


@dataclass(frozen=True)
class FoundPassage:
    """A passage with where it sits: `section` (the section's path, from the anatomy) and `pages` (first, last), each None when the
    chunk has none (a source chunked before R4, a web page, a CSV)."""
    passage: Passage
    ref: str
    section: str | None = None
    pages: tuple[int, int] | None = None


@dataclass(frozen=True)
class SourceHits:
    ref: str
    name: str
    hits: int


@dataclass(frozen=True)
class SearchIn:
    """`passages`: best first, at most `top_k`. `hits`: how many of the fused candidates (both channels, before the cut to `top_k`)
    each source holds, most first."""
    passages: tuple[FoundPassage, ...] = ()
    hits: tuple[SourceHits, ...] = ()
    refusal: Unreadable | None = None


@dataclass(frozen=True)
class Card:
    """One source as `list_knowledge` shows it. `anatomy` holds only what the card needs, already bounded (None: a source written
    before structure reading, a web page, a CSV): languages, pages, signals, terms, counts of tables/figures/appendices/removed
    lines, a few top-level section titles, the coverage note."""
    ref: str
    name: str
    kind: str
    chunks: int
    first_chunk_id: str | None
    first_chunk_label: str | None
    anatomy: Mapping[str, object] | None = None
    dense_only: bool = False      # the keyword channel is BM25 and this source has chunks without terms (found by meaning only)
    # Issue #80, AR.7: the document's AI-written summary, MODEL-WRITTEN AND UNTRUSTED: `{"state": "done", "text": ...}`, or
    # `{"state": "failed" | "unfinished"}` (a fixed sentence on the card), or None (no call was made). Shown by `list_knowledge` only.
    summary: Mapping[str, object] | None = None


@dataclass(frozen=True)
class Catalog:
    cards: tuple[Card, ...] = ()
    total: int = 0
    offset: int = 0


@dataclass(frozen=True)
class OutlineEntry:
    number: str
    title: str
    level: int
    page_from: int | None
    page_to: int | None
    section_id: str | None


@dataclass(frozen=True)
class Outline:
    ref: str = ""
    name: str = ""
    kind: str = "sections"
    structured: bool = True       # False: the source has no anatomy (added before structure reading, a web page, a CSV)
    entries: tuple[OutlineEntry, ...] = ()
    total: int = 0
    offset: int = 0
    first_chunk_id: str | None = None
    first_chunk_label: str | None = None
    refusal: Unreadable | None = None


@dataclass(frozen=True)
class Mention:
    chunk_id: str
    label: str                    # the passage label, `name (chunk n of m)`
    ref: str
    name: str
    pages: tuple[int, int] | None
    section: str | None
    snippet: str


@dataclass(frozen=True)
class SourceMentions:
    ref: str
    name: str
    count: int
    approximate: bool = False     # chunks without spans: an overlap may be counted twice


@dataclass(frozen=True)
class Mentions:
    counts: tuple[SourceMentions, ...] = ()
    locations: tuple[Mention, ...] = ()    # the page asked for: `offset` on, at most `limit`
    total: int = 0
    offset: int = 0
    stopped_early: bool = False            # the time budget ended the scan: counts are what was found so far
    unscanned: int = 0                     # sources the scan did not reach
    refusal: Unreadable | None = None


# -- R6: the reading tools' records ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Piece:
    """One stored chunk as a reading tool needs it: its id, its passage label (`name (chunk n of m)`), where its body sits in the
    source's cleaned text (`start`/`end`, half-open, R4) and its stored text (header and body: `ingest.chunk_body` takes the body)."""
    chunk_id: str
    label: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class SectionRef:
    """One section of an anatomy (document text: every string is already one clipped line)."""
    id: str
    number: str
    title: str
    path: str
    level: int
    page_from: int | None
    page_to: int | None


@dataclass(frozen=True)
class SectionRead:
    """`read_section`'s data. `structured` False: the source has no spans (written before R4, a web page, a CSV). `section` is the one
    section the agent named; `candidates` (with `candidate_total`) the sections an ambiguous title matches; neither: no such section."""
    ref: str = ""
    name: str = ""
    kind: str = "document"
    structured: bool = True
    section: SectionRef | None = None
    candidates: tuple[SectionRef, ...] = ()
    candidate_total: int = 0
    pieces: tuple[Piece, ...] = ()          # the section's chunks, in order of their spans
    truncated: bool = False                 # more chunks than one read takes
    refusal: Unreadable | None = None


@dataclass(frozen=True)
class PagesRead:
    """`read_pages`'s data: the anatomy's page layout and the chunks that touch the pages asked for (clamped to the document)."""
    ref: str = ""
    name: str = ""
    kind: str = "document"
    structured: bool = True
    pages: int = 0
    page_starts: tuple[int, ...] = ()       # anatomy.page_starts: where each page begins in the cleaned text
    chars: int = 0                          # length of the cleaned text
    toc: tuple[int, int] | None = None      # the accepted contents run (anatomy.toc_pages), 1-based, inclusive
    pieces: tuple[Piece, ...] = ()
    refusal: Unreadable | None = None


@dataclass(frozen=True)
class AroundRead:
    """`read_around`'s data. `found` False: no readable passage has that id (a foreign one and an unknown one alike)."""
    found: bool = False
    ref: str = ""
    name: str = ""
    kind: str = "document"
    structured: bool = True
    chars: int = 0                          # length of the cleaned text
    low: int = 0                            # the window, clamped to the text: [low, high)
    high: int = 0
    pieces: tuple[Piece, ...] = ()          # the chunks that overlap the window, in order of their spans
    following: Piece | None = None          # the first chunk that starts at or after `high`


@runtime_checkable
class StructuredRetriever(Protocol):
    """The optional second face of a retriever (see the module doc). Every method is scoped like `search` and reads only what
    the caller may read. `sources` / `source` are what the agent wrote: a ref, an exact name, or (search) a list of up to 5."""

    async def search_in(self, query: str, *, scope: TenantScope, top_k: int,
                        sources: Sequence[str] | None) -> SearchIn: ...

    async def catalog(self, *, scope: TenantScope, offset: int) -> Catalog: ...

    async def outline(self, source: str, *, scope: TenantScope, kind: str, depth: int, offset: int) -> Outline: ...

    async def mentions(self, phrase: str, *, scope: TenantScope, sources: Sequence[str] | None,
                       offset: int, limit: int) -> Mentions: ...


@runtime_checkable
class ReadingRetriever(Protocol):
    """R6: the third optional face, for the reading tools (`read_around`, `read_section`, `read_pages`). A backend that has it also has
    `StructuredRetriever`. Scoped and narrowed exactly like the others; a source the caller cannot read is `Unreadable.unknown`."""

    async def read_section(self, source: str, section: str, *, scope: TenantScope) -> SectionRead: ...

    async def read_pages(self, source: str, first: int, last: int, *, scope: TenantScope) -> PagesRead: ...

    async def read_around(self, passage_id: str, *, scope: TenantScope, before: int, after: int) -> AroundRead: ...


# name -> (how many positional arguments the adapter passes, the keyword arguments it calls it with): what `check_structured` binds
_CALLS = {
    "search_in": (1, {"scope": None, "top_k": 1, "sources": None}),
    "catalog": (0, {"scope": None, "offset": 0}),
    "outline": (1, {"scope": None, "kind": "sections", "depth": 2, "offset": 0}),
    "mentions": (1, {"scope": None, "sources": None, "offset": 0, "limit": 1}),
}
_READ_CALLS = {
    "read_section": (2, {"scope": None}),
    "read_pages": (3, {"scope": None}),
    "read_around": (1, {"scope": None, "before": 0, "after": 0}),
}


def has_structure(backend: object) -> bool:
    """Whether `backend` has the four methods, looked up statically (a property or `__getattr__` is never run)."""
    return all(inspect.getattr_static(backend, name, None) is not None for name in _CALLS)


def has_reading(backend: object) -> bool:
    """Whether `backend` has the three reading methods (R6) as well as the four structure methods."""
    return has_structure(backend) and all(inspect.getattr_static(backend, name, None) is not None for name in _READ_CALLS)


def _check_group(backend: object, calls: dict, group: str) -> bool:
    present = [name for name in calls if inspect.getattr_static(backend, name, None) is not None]
    if not present:
        return False
    if len(present) != len(calls):
        raise TypeError(f"Retriever {group} methods must be all present or all absent")
    for name, (positional, kwargs) in calls.items():
        member = inspect.getattr_static(backend, name, None)
        declared = inspect.getattr_static(type(backend), name, None)
        if member is not declared:
            raise TypeError(f"Retriever.{name} must be an ordinary async method")
        function = member.__func__ if type(member) in (staticmethod, classmethod) else member
        if (type(function) is not FunctionType or not inspect.iscoroutinefunction(function)
                or "__signature__" in function.__dict__ or "__text_signature__" in function.__dict__):
            raise TypeError(f"Retriever.{name} must be an ordinary async method")
        receiver = () if type(member) is staticmethod else (type(backend) if type(member) is classmethod else backend,)
        try:
            inspect.signature(function, follow_wrapped=False).bind(*receiver, *([""] * positional), **kwargs)
        except (TypeError, ValueError):
            raise TypeError(f"Retriever.{name} cannot accept the retrieval adapter's scoped call") from None
    return True


def check_structured(backend: object) -> bool:
    """False for a backend with none of the four structure methods. True after checking, as `descriptor._validate_retriever` checks
    `search` and `fetch`, that each is an ordinary async method that accepts the adapter's call; a backend with only some of them, or
    with a method of another kind, raises TypeError (a half-built protocol must not quietly lose its tools).

    R6: the three reading methods are a second group, all or none, and only on a backend that has the first (a reading backend
    without search_in and the rest has no way to resolve a source, so it is a mistake, not a smaller backend)."""
    structured = _check_group(backend, _CALLS, "structure")
    reading = _check_group(backend, _READ_CALLS, "reading")
    if reading and not structured:
        raise TypeError("Retriever reading methods need the structure methods")
    return structured


def resolve_sources(values: Sequence[str], rows: Sequence[tuple[str, str]]):
    """Match what the agent wrote against `rows`, the READABLE sources as (source id, name). Pure; the caller passes only readable
    rows, which is why a foreign source cannot be told from an unknown one.

    Per value, in order: an exact source id, an exact display name, a ref (a prefix of at least `MIN_REF_PREFIX` characters of one
    id). Two or more matches at the first rule that matches at all are ambiguous (a name two documents share, a prefix two ids
    share): the answer lists them, so the agent can pass the full id. Returns `(ids, Unreadable | None)`; `ids` keeps the order of
    `values`, without repeats."""
    ids: list[str] = []
    unknown: list[str] = []
    ambiguous: list[tuple[str, tuple[SourceName, ...]]] = []
    for value in values:
        wanted = value.strip()
        found = [r for r in rows if r[0] == wanted]
        if not found:
            found = [r for r in rows if r[1] == wanted]
        if not found and len(wanted) >= MIN_REF_PREFIX:
            found = [r for r in rows if r[0].startswith(wanted)]
        if not found:
            unknown.append(value)
        elif len(found) > 1:
            ambiguous.append((value, tuple(SourceName(ref_of(i), n, i) for i, n in sorted(found, key=lambda r: (r[1], r[0])))))
        elif found[0][0] not in ids:
            ids.append(found[0][0])
    refusal = Unreadable(tuple(unknown), tuple(ambiguous)) if unknown or ambiguous else None
    return tuple(ids), refusal


# -- R6: which section the agent named, and which pages it can read -------------------------------------------------------------------

READ_PAGES_MAX = 5      # spec 5 read_pages: "at most 5 pages and 12,000 characters" (Claude Code's Read allows 20 pages of code, observed); the byte fit shows fewer
CANDIDATES_MAX = 20     # spec 5 read_section: "an ambiguous heading lists the candidates (at most 20)"
_NUMBER_JOINS = re.compile(r"[.‐-―−/_-]+")


def _same_number(a: str, b: str) -> bool:
    """`3-2` and `3.2` are one section number written two ways; digits and case are folded like everything else."""
    return _NUMBER_JOINS.sub("-", fold_literal(a)).strip("-") == _NUMBER_JOINS.sub("-", fold_literal(b)).strip("-")


def match_sections(sections: Sequence[Mapping[str, object]], value: str) -> list[Mapping[str, object]]:
    """The anatomy sections `value` names, by the first rule that matches at all: the section id; the section number (`3-2`, `2.1`);
    the title or path exactly; the title or path folded (`lexical.fold_literal`, the fold `find_mentions` uses: case, letter
    variants, digits, half-space, white space). More than one match is an ambiguous title (or number), listed by the caller.
    Pure; the anatomy is document text and `value` is the agent's, so nothing here is parsed as a pattern."""
    wanted = value.strip()
    if not wanted:
        return []
    texts = [s for s in sections if isinstance(s, Mapping)]
    for found in (
            [s for s in texts if s.get("id") == wanted],
            [s for s in texts if isinstance(s.get("number"), str) and s["number"] and _same_number(s["number"], wanted)],
            [s for s in texts if wanted in (s.get("title"), s.get("path"))]):
        if found:
            return found
    folded = fold_literal(wanted)
    return [s for s in texts if folded in (fold_literal(str(s.get("title") or "")), fold_literal(str(s.get("path") or "")))]


def clamp_pages(first: int, last: int, pages: int) -> tuple[int, int] | None:
    """`(first, last)` as read_pages serves them: at most `READ_PAGES_MAX` pages and none past the document's last; None when the
    request is not inside the document (`first` below 1 or past the last page, or `last` before `first`)."""
    if first < 1 or first > pages or last < first:
        return None
    return first, min(last, pages, first + READ_PAGES_MAX - 1)
