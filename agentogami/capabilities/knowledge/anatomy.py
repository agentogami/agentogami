"""R3 / STUDY-2026-11 4.2-4.4, 9, 12 / agentic-rag spec AR.4: the anatomy of a document, step 1 of knowledge ingestion.

One pure function reads a document's pages and says how it is built: its sections (title, number, level, path, pages and the
character span in the cleaned text), its tables, figures and appendices, the contents pages and running lines it removed, its
most distinctive terms and how it opens. No model, no network, no I/O, no dependency beyond the keyword analyzer (R1) and the
outline's `_opening`. It is bounded (a work budget per page and overall, a byte cap on the result) and never raises: any
internal failure degrades to `method: "none"` with page windows and ALL the text.

`analyse_document(pages, kind=..., bookmarks=..., headings=...)` returns `Analysed(anatomy, text)`: `text` is the CLEANED text,
the pages joined by one newline minus the removed lines, and every section's `start`/`end` index into it, so R4's chunker slices
exactly what the anatomy measured. `document_anatomy(...)` is the dict alone (the JSON of section 4.4, `sources.anatomy`).

Where the structure comes from, best evidence first (4.2): PDF bookmarks, headings the file declares (DOCX styles, a web page's
h1-h3, Markdown `#`), the printed contents page, patterns in the body, and page windows for what is left. A section larger than
eight pages is split into eight-page parts, so a 400-page PDF with two headings is not one 399-page section.

What leaves the text, and only this: (1) a running header or footer: the same whole line (up to MAX_LINE characters), at least
10 letters, in the first or last three non-empty lines of more than 40% of the pages, at the same end of those pages, and counted
only on pages of more than six non-empty lines (a shorter page, such as a catalogue entry or a slide, is all "zone" and has no
header), or a line that differs only by one number that tracks the page, or a line of a header split over several lines (up to
RUNNING_WIDE from the edge) that takes a closed set of values, each repeated on RUNNING_VARIANT_MIN pages or more in runs of
consecutive pages, except on the first page of each value (RI-1a); (2) the dot-leader lines of an ACCEPTED contents page
(at least 30% of its section entries found in the body), each only when its entry lives on in the anatomy: a section placed in
the body, one of the first MAX_UNPLACED unplaced titles in `toc_unplaced`, or a table or figure in its list. The line of any
other entry stays in the text. A page is never removed, a prose line inside the contents run stays, and a data line such as
`Total price: 120` that sits in the body of every page stays. Every removed running line is recorded in `removed_lines` (the
folded, cleaned form, deduplicated, bounded and complete), and `toc_removed` counts the contents lines actually removed.

RI-1a / RI-1 (Issue #80, docs/refactor/rag/RAG-IMPROVEMENT.md 3.1, 3.2, 8.6): a contents page may carry no dot leaders (a title and a
page number); up to TOC_RUNS candidates are placed and the earliest that spans the body is the book's own, not the first list that
passes 30%; numbers of the form 12-560 are numbers; heading candidates are bounded per family; a page written one run per line is
read as its rejoined lines; bare chapter numbers are chosen by spread, one style and not as page numbers; a bidi-reversed "kN."
under chapter N is "N.k"; an unnumbered heading is a short line between a paragraph and body text, read only on a page written one run
per line and in a document of two pages or fewer; a URL is never a heading. Nothing here changes `VERSION`, the
keys of the JSON or any id: a section id is its position, and a source's chunk ids are its text and its chunk number, not its anatomy.

Untrusted text: every title is a data string with control, bidi and zero-width characters replaced by spaces and a length cap;
nothing here reads text as an instruction. Comparisons use whole lines; a line over MAX_LINE characters is never compared or
removed (it is not truncated either).

Benchmark: document anatomy -> tsbc-chat-system@37f21a2 canonical/toc_validator.py (bookmarks from fitz get_toc(), Jaccard 0.5, page window 3;
a diagnostic only, not in its ingest path) and normalize.strip_running_headers (lines repeated on >=30% of pages), and pdf_to_sum@e6c4171
(embedded bookmarks give the tree with page ranges; no bookmarks -> font heuristics -> one section) -> notes in docs/refactor/rag/notes/
tsbc-study.md and pdf_to_sum-study.md -> the ideas are ported, no code is copied: title similarity plus a page window to place
a contents entry (here a bigram Dice over a voted page offset), bookmarks first, a running-line strip; fonts are not used (STUDY
4.3: noise on the Persian reports) -> our prototype tools/rag_eval/anatomy2.py with the two adversarial reviews' changes (STUDY
12) -> tests/capabilities/test_knowledge_anatomy.py.
Benchmark: running header (RI-1a) -> tsbc-chat-system@37f21a2 backend/tsbc/ingest/canonical/normalize.py:strip_running_headers -> a flat rule:
a whole line that repeats on 30% of the pages, anywhere on the page, at least 4 characters -> ours stays zone-bound (the first or last lines),
40%, 10 letters; the closed set of values over several lines, its runs of consecutive pages, its anchor and the first page that keeps its line
are our own, no reference has them -> tests/capabilities/test_knowledge_anatomy_ri1.py. Benchmark: running header -> pdf_to_sum@e6c4171
src/extractors/pdf_analyzer.py:_detect_repeating_headers -> text in the top 10% of the first 30 pages by position (needs geometry, which plain
text lacks) -> ours reads the first lines of the extracted text. Benchmark: contents without leaders, rejoin, unnumbered headings -> the E3
analyst plan for fa-paper6 (docs/refactor/rag/rag-improvement/experiments/e3-specs/fa-paper6.v3.json: rejoin, a short standalone line
between a paragraph and body text) -> our own prototype, not a reference repo; the rejoin by the extraction's whitespace marks and the
contents placed by title and page and judged by spread are ours. Benchmark: heading patterns -> hermes-agent@0a374d16 and deepagents@4394bcd
-> none: neither has a document-structure reader (checked by search of their tools/agent code; read only) -> n/a.
Benchmark: table-of-contents reading -> hermes-agent@0a374d16 -> none: it has no
table-of-contents or document-structure reader (checked by search of its tools/ and agent/; read only) -> n/a.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from itertools import islice
from typing import NamedTuple

from agentogami.capabilities.knowledge.lexical import tokens
from agentogami.capabilities.knowledge.outline import _opening

VERSION = 1

# -- parameters. Every value is NET-NEW unless it says otherwise; docs/REFERENCE-PARAMETERS.md, "Document anatomy (R3)". ----------

MAX_LINE = 400                 # a line over this is never compared, matched or removed (not truncated: skipped whole)
MAX_PAGES = 2000               # more pages than this: the document is read as one page (the converter refuses over 1,000)
MAX_CHARS = 12_000_000         # more text than this: no detection, windows only
MAX_SCAN_LINES = 3_000_000     # lines the whole-document passes may visit in one analysis
MAX_RAW_ENTRIES = 5000         # bookmarks or headings looked at in the input list
MAX_ENTRIES = 3000             # contents entries, bookmarks and headings kept (RI-1a: 2,000 held back a 972-page code's contents)
MAX_SECTIONS = 1500            # sections in the result
MAX_LABELS = 300               # tables, figures and appendices each
MAX_UNPLACED = 100             # contents entries that could not be placed, kept as titles
MAX_TITLE = 160                # characters of a title, a label's title, an appended path piece
MAX_PATH = 400                 # characters of a section path
MAX_ANATOMY_BYTES = 262144     # 256 KiB: the whole JSON, UTF-8
MAX_REMOVED_LINES = 2000       # recorded (and removed) running lines (RI-1a: 1,000 until a header split over 3-5 lines on 965 pages)
MAX_REMOVED_BYTES = 98304      # their UTF-8 size (96 KiB)
# running lines (STUDY 4.2 proposes the 40% share and the three-line zone; the rest is NET-NEW)
RUNNING_SHARE = 0.4            # more than this share of the pages
RUNNING_ZONE = 3               # the first or last three non-empty lines of a page
RUNNING_MIN_LETTERS = 10
RUNNING_MIN_PAGES = 4          # PROPOSED by the prototype: fewer pages cannot tell a header from the content
RUNNING_TRACK = 0.8            # a number tracks the page when a constant difference holds on this share of its pages
# RI-1a: a header split over several lines, with a closed set of values (a running chapter title). NET-NEW.
RUNNING_WIDE = 5               # lines from the edge such a header may span (pages of more than 2 x this many lines only)
RUNNING_VARIANT_LETTERS = 3    # letters of a line in such a header ("CSA")
RUNNING_VARIANT_MIN = 4        # pages a value must repeat on
RUNNING_ANCHOR = 0.9           # ... a constant line on this share of the pages, at the edge, anchors a block of short lines
RUNNING_RUN = 0.8              # ... and this share of a value's pages have another of its pages within two pages
RUNNING_VARIANT_MAX = 64       # values one line of the header may take
# printed contents page
TOC_DENSE_LINES = 4            # leader lines that make a page part of the contents run (prototype)
TOC_MIN_SINGLE = 6             # a run of one page needs this many (prototype)
TOC_GAP = 2                    # next dense page at most two pages on: one gap page is allowed (STUDY 4.2)
TOC_MAX_PAGES = 40             # pages of one run: a contents of 2,000 entries is about 40 pages
TOC_ACCEPT = 0.30              # STUDY 4.2: found section entries / section entries
# RI-1a / RI-1: which contents, and contents without dot leaders. NET-NEW.
TOC_RUNS = 4                   # contents candidates tried, earliest first
TOC_SPREAD = 0.5               # placed entries span this share of the pages after the contents: the book's own, not a list in one part
TRAIL_DENSE = 12               # title-and-page-number lines a leaderless contents page holds
TRAIL_SHARE = 0.6              # ... and their share of the page's lines
TRAIL_MONOTONE = 0.85          # ... and the share of consecutive entries whose page number does not fall
TRAIL_BLOCK = 8                # consecutive such lines that are a contents list, not headings, in the pattern path
VOTE_SAMPLE = 30               # entries that vote for the page offset (prototype)
VOTE_SPAN = 80                 # pages searched after the printed page (prototype)
PAGE_INDEX_LINES = 5000        # lines of one page always indexed; the rest of a longer page is indexed from the work budget
FUZZY_LINES = 400              # lines of one page compared by similarity
FUZZY_BUDGET = 100_000         # similarity comparisons in one analysis
FUZZY_VOTE = 0.72              # Dice needed to vote for an offset (prototype)
FUZZY_FOUND = 0.60             # Dice needed to place an entry (prototype)
# patterns
CANDIDATES = 3000              # heading candidates PER FAMILY (strong, numbered, bare); RI-1a: one 2,000 cap for all lost a code's rules
CLUSTER = 5                    # candidates this close to one another, none of them strong, are a list (STUDY 4.2)
CLUSTER_LINES = 12             # "a few lines"
PAGE_CROWD = 2                 # NET-NEW (RI-1): more bare numbers than this on one page of a paged document are rows, not chapters
CHAIN_FILL = 0.8               # NET-NEW (RI-1): the chain holds at least this share of the numbers from 1 to its last
PAGE_TRACK = 4                 # NET-NEW (RI-1): bare numbers at a page's edge that differ from the page by one constant, on this many pages, are page numbers
BARE_MAX = 40                  # the largest bare top-level number taken as a heading (prototype)
BARE_RUN = 3                   # bare numbers count only in an ascending run of at least this many, spread over the document
BARE_BIG = 999                 # NET-NEW (RI-1): the largest bare number kept aside to be read as a bidi-reversed "k.N" sub-heading
WEAK_CHARS = 70                # NET-NEW (RI-1): an unnumbered heading is a short line (at most this many characters, 10 words, no digit) ...
WEAK_WORDS = 10
WEAK_BEFORE = 40               # ... after a paragraph (a line this long that ends a sentence, or a blank line) ...
WEAK_AFTER = 80                # ... and before body text (a line this long); E3's "short-standalone" rule, from the fa-paper6 plan
FRAGMENT_LINES = 40            # NET-NEW (RI-1): lines a page needs to be judged as one word per line
FRAGMENT_BLANK = 0.1           # ... share of white-space-only lines (the runs' separators)
FRAGMENT_MEDIAN = 12           # ... median length of its other lines
FRAGMENT_SINGLE = 0.55         # ... and share of its other lines that are one word (a table's cells are not)
HEADING_MAX_CHARS = 110        # prototype
HEADING_MAX_WORDS = 14
CHAPTER_MAX_WORDS = 10
# windows
MAX_SECTION_PAGES = 8          # STUDY 4.2: eight-page parents
MAX_SECTION_CHARS = 100_000    # a section over this is split at line starts, for a one-page document with no sub-headings
PART_CHARS = 50_000
# terms
TERMS = 12                     # STUDY 4.4
MAX_TERM_CHARS = 500_000
TERM_BLOCK = 1500
TERM_MIN_LEN = 3
TERM_MAX_DF = 0.30
OPENING_CHARS = 300            # outline.OUTLINE_OPENING_CHARS

_LEVEL_MAX = 6
_DIGITS = str.maketrans({c: str(i % 10) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩")})
# controls, bidi marks and overrides, line and paragraph separators, zero-width space/joiner marks, BOM, soft hyphen (ZWNJ is kept)
_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f­؜​‍-‏ -‮⁠-⁯﻿]+")
_NONWORD = re.compile(r"[\W_]+")
_DIGITRUN = re.compile(r"\d+")
_LEADER = re.compile(r"\.{3,}|…{2,}|(?:\s\.){3,}|_{4,}")
_END_NUM = re.compile(r"(?<!\d)(\d{1,4})$")
_START_NUM = re.compile(r"(\d{1,4})(?!\d)")
# a number is up to 5 groups, the first of 1-2 digits and the later ones of up to 4 ("12-560" in a code, RI-1a; a 4-digit first group is a year)
_NUMBERING = re.compile(r"(\d{1,2}(?:[.\-–]\d{1,4}){0,4})[.\-–):]*(?:\s+|$)")
_TABLE_WORD = re.compile(r"(?:جدول|table)(?!\w)", re.I)
_FIGURE_WORD = re.compile(r"(?:شکل|نمودار|figure|fig\.?|chart|diagram|نقشه|تصویر)(?!\w)", re.I)
_LABEL = re.compile(r"(table|figure|fig\.?|chart|diagram|جدول|شکل|نمودار|نقشه|تصویر)\s*(?:شماره\s*)?"
                    r"(\d{1,3}(?:[.\-–]\d{1,3}){0,2}|[A-Z][.\-–]?\d{1,3})(?!\w)", re.I)
_LABEL_PROSE = {"نشان", "بیانگر", "را", "به", "در", "از", "که", "ارائه", "آمده", "مشاهده", "می", "است", "و", "با", "برای"}
_APPENDIX = re.compile(r"(?:appendix|annex|پیوست|ضمیمه)(?!\w)", re.I)
_ORDINALS = "اول|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم|یازدهم|دوازدهم"
_CHAPTER = re.compile(r"(?i:chapter|part|section|article|فصل|بخش|گفتار|مبحث|ماده)\s+"
                      r"(\d{1,3}(?:[.\-–]\d{1,3}){0,3}|[IVXLC]{1,6}|[A-Z]|" + _ORDINALS + r")(?!\w)")
# the punctuation between a number and its title: space . - en and em dash, Persian tatweel, ) : | and bullets (RI-1)
_NUM = re.compile(r"\(?(\d{1,2}(?:[.\-–]\d{1,4}){0,4})(?![\d/])[\s.\-–—ـ):|•·]*(?=[^\W\d_])(.+)")
_DASHES = str.maketrans("–—ـ", "---")
_SEP_RUN = re.compile(r"[\s.\-–—ـ):|•·]*")
_URL = re.compile(r"(?i)(?:://|\bwww\.|\bmailto:|\S@\S+\.[a-z]{2,})")
_MD = re.compile(r"^ {0,3}(#{1,6})[ \t]+(\S.*?)(?:[ \t]+#+)?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_SENTENCE_END = ".،؛,;!?؟…:"
_KEY_HEADINGS = frozenset({
    "چکیده", "مقدمه", "پیشگفتار", "پیش گفتار", "نتیجه گیری", "نتیجهگیری", "نتیجه", "نتایج", "بحث", "منابع", "مآخذ", "فهرست منابع",
    "فهرست مطالب", "خلاصه مدیریتی", "جمع بندی", "جمعبندی", "روش تحقیق", "روش پژوهش", "روششناسی", "روش شناسی",
    "پیشینه پژوهش", "واژگان کلیدی", "abstract", "introduction", "conclusion", "conclusions", "references", "bibliography",
    "executive summary", "contents", "table of contents", "acknowledgements", "acknowledgments", "background", "methods",
    "methodology", "results", "discussion", "summary"})
_FA_LETTER = re.compile("[ء-ؿف-يٱ-ۓۺ-ۿﭐ-﷿ﹰ-﻿]")
_PRESENTATION = re.compile("[ﭐ-﷿ﹰ-﻿]")
_LATIN = re.compile("[A-Za-z]")


class Analysed(NamedTuple):
    anatomy: dict   # the JSON of STUDY 4.4
    text: str       # the cleaned text every section offset indexes into


# -- small helpers -----------------------------------------------------------------------------------------------------------

def fold_line(line):
    """One line in the form two lines are compared in: NFKC, Persian and Arabic-Indic digits to ASCII, ZWNJ deleted, runs of
    white space one space. The same fold is used for pages and for bookmark titles."""
    if line.isascii():
        return " ".join(line.split())
    return " ".join(unicodedata.normalize("NFKC", line).translate(_DIGITS).replace("‌", "").split())


def _key(line):
    """The fold with case, spaces and punctuation gone: what two spellings of one heading share."""
    return _NONWORD.sub("", fold_line(line).casefold())


def _letters(text):
    return sum(map(str.isalpha, text))


def _clean(value, limit=MAX_TITLE):
    """One line of at most `limit` characters: control, bidi and zero-width characters become spaces, runs of space collapse."""
    value = " ".join(_CONTROLS.sub(" ", str(value)).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _level(value):
    try:
        return min(max(int(value), 1), _LEVEL_MAX)
    except (TypeError, ValueError):
        return 1


def _number_of(text):
    m = _NUMBERING.match(text)
    return m.group(1).strip(".-–") if m else ""


class _Work:
    """The overall budget of lines the whole-document passes may visit."""

    def __init__(self):
        self.left = MAX_SCAN_LINES

    def spend(self, count):
        if self.left < count:
            self.left = 0
            return False
        self.left -= count
        return True


def _bigrams(key):
    return Counter(key[i:i + 2] for i in range(len(key) - 1))


def _dice(a, b, na, nb):
    total = na + nb
    return 2 * sum((a & b).values()) / total if total else 0.0


class _Index:
    """Lazy per-page lookup of the lines that are still in the text: exact keys, and a bounded similarity search."""

    def __init__(self, lines, removed, work):
        self.lines, self.removed, self.work = lines, removed, work
        self._keys, self._seq, self._grams, self._bare = {}, {}, {}, {}
        self.budget = FUZZY_BUDGET

    def _build(self, p):
        if p not in self._keys:
            table, seq, rm, bare = {}, [], self.removed[p], {}
            # The first PAGE_INDEX_LINES lines of a page are always indexed; the lines past them (a DOCX is ONE page of every
            # paragraph) are indexed too while the overall work budget lasts, so a heading after the 5,000th paragraph is found.
            extra = len(self.lines[p]) - PAGE_INDEX_LINES
            limit = len(self.lines[p]) if extra <= 0 or self.work.spend(extra) else PAGE_INDEX_LINES
            for i, raw in enumerate(self.lines[p]):
                if i >= limit:
                    break
                if i in rm or not raw or len(raw) > MAX_LINE:
                    continue
                key = _key(raw)
                if len(key) >= 2:
                    table.setdefault(key, []).append(i)
                    seq.append((i, key))
                    # the same line without its number ("12-560 Title" as "Title"): a contents page that prints the title alone (RI-1a)
                    numbered = _NUMBERING.match(fold_line(raw))
                    if numbered:
                        rest = _key(fold_line(raw)[numbered.end():])
                        if len(rest) >= 2 and rest != key:
                            bare.setdefault(rest, []).append(i)
            self._keys[p], self._seq[p], self._bare[p] = table, seq, bare
        return self._keys[p]

    def find(self, p, key, after=-1):
        """The first line of page `p` after line `after` whose key is `key`, or None."""
        for table in (self._build(p), self._bare[p]):             # the line as it is first, then without its number
            hits = table.get(key)
            if hits:
                j = bisect_right(hits, after)
                if j < len(hits):
                    return hits[j]
        return None

    def fuzzy(self, p, key, after=-1):
        """(score, line) of the most similar line of page `p` after `after`; at most FUZZY_LINES lines, and the overall budget."""
        best = (0.0, None)
        if len(key) < 3 or self.budget <= 0:
            return best
        self._build(p)
        target, nt, seen = _bigrams(key), len(key) - 1, 0
        for i, other in self._seq[p]:
            if i <= after:
                continue
            seen += 1
            if seen > FUZZY_LINES or self.budget <= 0:
                break
            if not len(key) / 2 <= len(other) <= len(key) * 2 + 12:
                continue
            self.budget -= 1
            grams = self._grams.get((p, i))
            if grams is None:
                grams = self._grams[(p, i)] = _bigrams(other)
            score = _dice(target, grams, nt, len(other) - 1)
            if score > best[0]:
                best = (score, i)
        return best


# -- running lines -----------------------------------------------------------------------------------------------------------

def _zone(page_lines):
    """[(index, side, rank)] of the first and last RUNNING_ZONE non-empty lines of a page: side 0 counted from the top, side 1 from
    the bottom. A page of 2 x RUNNING_ZONE non-empty lines or fewer has no zone: all of it would be header or footer, and a line
    there cannot be told from the content (a catalogue page, a slide). A page of more than 2 x RUNNING_WIDE lines also lists the
    lines up to rank RUNNING_WIDE, for a header split over several lines (RI-1a)."""
    kept = [i for i, raw in enumerate(page_lines) if raw.strip()]
    if len(kept) <= 2 * RUNNING_ZONE:
        return []
    reach = RUNNING_WIDE if len(kept) > 2 * RUNNING_WIDE else RUNNING_ZONE
    return [(i, 0, k) for k, i in enumerate(kept[:reach])] + [(i, 1, k) for k, i in enumerate(kept[::-1][:reach])]


def _in_runs(pages):
    """Whether the pages (ascending) lie in runs: at least RUNNING_RUN of them have another within two pages (a header on every page, or
    on every second page, is a run; four pages scattered over a book are not)."""
    near = sum(1 for k, p in enumerate(pages) if (k and p - pages[k - 1] <= 2) or (k + 1 < len(pages) and pages[k + 1] - p <= 2))
    return near >= RUNNING_RUN * len(pages)


def _running(lines):
    """({page: set of line indexes to remove}, sorted recorded lines): the running headers and footers (see the module doc)."""
    removed = [set() for _ in lines]
    n = len(lines)
    if n < RUNNING_MIN_PAGES:
        return removed, []
    exact, families, zones, slots, wide = Counter(), defaultdict(list), [], defaultdict(lambda: defaultdict(list)), []
    for p, page_lines in enumerate(lines):
        zone, seen, here = [], set(), []
        for i, side, rank in _zone(page_lines):
            raw = page_lines[i]
            if len(raw) > MAX_LINE:
                continue
            f = fold_line(raw)
            letters = _letters(f)
            if letters >= RUNNING_VARIANT_LETTERS:
                slots[side, rank][f].append(p)
                here.append((i, f, side, rank))
            if rank >= RUNNING_ZONE or letters < RUNNING_MIN_LETTERS:
                continue
            zone.append((i, f, side))
            if (f, side) in seen:
                continue
            seen.add((f, side))
            exact[f, side] += 1               # a line counts at one end of the pages: the same line on the top of some pages and
            numbers = _DIGITRUN.findall(f)    # the bottom of others is on neither end often enough
            if len(numbers) == 1 and len(numbers[0]) <= 9:
                families[_DIGITRUN.sub("#", f), side].append((p, int(numbers[0]), f))
        zones.append(zone)
        wide.append(here)
    limit, groups = RUNNING_SHARE * n, []
    for (f, side), count in exact.items():
        if count > limit:
            groups.append((count, side, (f,)))
    for (_template, side), rows in families.items():
        if len(rows) > limit:
            (diff, hits), = Counter(num - p for p, num, _ in rows).most_common(1)
            if hits >= RUNNING_TRACK * len(rows):
                groups.append((hits, side, tuple(sorted({f for p, num, f in rows if num - p == diff}))))
    chosen, recorded, size = set(), set(), 0
    for count, side, folds in sorted(groups, key=lambda g: (-g[0], g[1], g[2])):
        new = [f for f in folds if (f, side) not in chosen]
        weight = sum(len(f.encode()) + 4 for f in new if f not in recorded)
        if len(recorded | set(new)) > MAX_REMOVED_LINES or size + weight > MAX_REMOVED_BYTES:
            continue                                # a group is taken whole or not at all; what does not fit stays in the text
        chosen.update((f, side) for f in new)
        recorded.update(new)
        size += weight
    # RI-1a: a header over several lines whose line takes a closed set of values (the running chapter title; a constant "CSA"). A line
    # counts when the values that repeat on RUNNING_VARIANT_MIN pages or more, in runs of consecutive pages (a warning on four scattered
    # pages is not a header), are few and cover more than RUNNING_SHARE of the pages, and every line between it and the page's edge
    # counted too, so only a block that starts at the edge is taken. A value of fewer than RUNNING_MIN_LETTERS letters counts only when a
    # constant line on RUNNING_ANCHOR of the pages anchors the block (the "CSA" of a header; a table's column heads on half the pages have no anchor). The first page
    # of each value keeps its line: a chapter title that is also the running header is the chapter's heading there (review C1).
    variants, anchored = {}, {}
    for side in (0, 1):
        anchored[side] = any(len(pages) > RUNNING_ANCHOR * n for pages in slots.get((side, 0), {}).values())
        for rank in range(RUNNING_WIDE):
            floor = RUNNING_VARIANT_LETTERS if anchored[side] else RUNNING_MIN_LETTERS
            repeating = {f: pages for f, pages in slots.get((side, rank), {}).items()
                         if len(pages) >= RUNNING_VARIANT_MIN and _letters(f) >= floor and _in_runs(pages)}
            if not repeating or len(repeating) > RUNNING_VARIANT_MAX or sum(map(len, repeating.values())) <= limit:
                break
            weight = sum(len(f.encode()) + 4 for f in repeating if f not in recorded)
            if len(recorded | set(repeating)) > MAX_REMOVED_LINES or size + weight > MAX_REMOVED_BYTES:
                break
            variants[side, rank] = {f: pages[0] for f, pages in repeating.items()}       # the value and the page that keeps it
            recorded.update(repeating)
            size += weight
    for p, zone in enumerate(zones):
        removed[p] = {i for i, f, side in zone if (f, side) in chosen}
        removed[p].update(i for i, f, side, rank in wide[p] if variants.get((side, rank), {}).get(f, p) != p)
    return removed, sorted(recorded)


# -- layout: the cleaned text, page starts and the offset of every kept line --------------------------------------------------------------

def _layout(lines, removed):
    text_parts, page_starts, offsets, pos = [], [], [], 0
    for p, page_lines in enumerate(lines):
        page_starts.append(pos)
        rm, offs, kept, q = removed[p], [-1] * len(page_lines), [], pos
        for i, raw in enumerate(page_lines):
            if i in rm:
                continue
            offs[i] = q
            q += len(raw) + 1
            kept.append(raw)
        text_parts.append("\n".join(kept))
        pos += (q - pos - 1 if kept else 0) + 1
        offsets.append(offs)
    return "\n".join(text_parts), page_starts, offsets


# -- evidence 1 and 2: bookmarks and declared headings ---------------------------------------------------------------------------

def _start(p, i, title, level, kind="body"):
    return {"p": p, "i": i, "title": title, "level": level, "number": _number_of(fold_line(title)), "kind": kind}


def _bookmark_starts(index, bookmarks, n_pages):
    starts, last = [], (-1, -2)
    for item in islice(bookmarks, MAX_RAW_ENTRIES):
        try:
            title, level, page = item
            page = int(page)
        except (TypeError, ValueError):
            continue
        if not isinstance(title, str):
            continue
        shown = _clean(title)
        p = min(max(page, 1), n_pages) - 1
        if not shown or p < last[0]:
            continue
        key = _key(title) if len(title) <= MAX_LINE else ""
        i = index.find(p, key, last[1] if p == last[0] else -1) if len(key) >= 2 else None
        pos = (p, -1 if i is None else i)
        if pos <= last:
            continue
        last = pos
        starts.append(_start(p, i, shown, _level(level)))
        if len(starts) >= MAX_ENTRIES:
            break
    return starts


def _heading_starts(index, headings, n_pages):
    starts, cursor = [], (0, -1)
    for item in islice(headings, MAX_RAW_ENTRIES):
        try:
            level, text = item
        except (TypeError, ValueError):
            continue
        if not isinstance(text, str) or len(text) > MAX_LINE:
            continue
        key = _key(text)
        if len(key) < 2:
            continue
        for p in range(cursor[0], n_pages):
            i = index.find(p, key, cursor[1] if p == cursor[0] else -1)
            if i is not None:
                cursor = (p, i)
                starts.append(_start(p, i, _clean(text), _level(level)))
                break
        if len(starts) >= MAX_ENTRIES:
            break
    return starts


def _markdown_starts(lines, removed, work):
    starts, fence = [], None
    for p, page_lines in enumerate(lines):
        if not work.spend(len(page_lines)):
            break
        for i, raw in enumerate(page_lines):
            if i in removed[p] or len(raw) > MAX_LINE:
                continue
            m = _FENCE.match(raw)
            if m:
                mark = m.group(1)[0]
                fence = None if fence == mark else (fence or mark)
                continue
            if fence:
                continue
            m = _MD.match(raw)
            if m:
                starts.append(_start(p, i, _clean(m.group(2)), len(m.group(1))))
                if len(starts) >= MAX_ENTRIES:
                    return starts
    return starts


# -- evidence 3: the printed contents page -------------------------------------------------------------------------------------------

class _Entry:
    __slots__ = ("text", "printed", "kind", "number", "level", "source", "pos", "page", "trail")

    def __init__(self, text, printed, kind, number, level, source, trail=False):
        self.text, self.printed, self.kind, self.number, self.level, self.source = text, printed, kind, number, level, source
        self.pos, self.page, self.trail = None, None, trail


def _is_leader_entry(raw):
    if len(raw) > MAX_LINE or not _LEADER.search(raw):
        return False
    f = fold_line(raw)
    return bool(_END_NUM.search(f.rstrip(" -–")) or _START_NUM.match(f))


def _toc_pages(lines, removed, work):
    """[(page, count, trail)]: the pages that look like a printed contents page. Leader: at least TOC_DENSE_LINES dot-leader lines.
    Trail (RI-1, no leaders): at least TRAIL_DENSE lines that are a title and a page number, at least TRAIL_SHARE of the page's lines,
    and page numbers that do not fall (a table of figures in a body page has neither the share nor the order)."""
    dense = []
    for p, page_lines in enumerate(lines):
        if not work.spend(len(page_lines)):
            return None
        count, trail, kept = 0, [], 0
        for i, raw in enumerate(page_lines):
            if i in removed[p] or not raw.strip():
                continue
            kept += 1
            if len(raw) > MAX_LINE:
                continue
            if _is_leader_entry(raw):
                count += 1
            else:
                found = _trailing_entry(fold_line(raw))
                if found:
                    trail.append(found[1])
        if count >= TOC_DENSE_LINES:
            dense.append((p, count, False))
        elif len(trail) >= TRAIL_DENSE and len(trail) >= TRAIL_SHARE * kept and _is_monotone(trail):
            dense.append((p, len(trail), True))
    return dense


def _toc_run(lines, removed, work):
    """[(first page, last page, trail)]: the contents candidates, earliest first, at most TOC_RUNS: consecutive dense pages of one
    kind (one gap page is allowed), a run of one leader page needs TOC_MIN_SINGLE leader lines."""
    dense = _toc_pages(lines, removed, work)
    runs, cur = [], []

    def close():
        if cur and not (len(cur) == 1 and not cur[0][2] and cur[0][1] < TOC_MIN_SINGLE):
            runs.append((cur[0][0], cur[-1][0], cur[0][2]))
        cur.clear()

    for item in dense or ():
        if cur and item[2] == cur[0][2] and item[0] - cur[-1][0] <= TOC_GAP and item[0] - cur[0][0] < TOC_MAX_PAGES:
            cur.append(item)
        else:
            close()
            cur.append(item)
    close()
    return sorted(runs)[:TOC_RUNS]


def _parse_entry(f, pending):
    parts = _LEADER.split(f)
    tail = parts[-1].rstrip(" -–")
    title = _LEADER.sub(" ", f)
    m = _END_NUM.search(tail)
    if m:
        printed = int(m.group(1))
        stripped = title.rstrip(" -–")
        cut = _END_NUM.search(stripped)
        title = stripped[:cut.start()] if cut else stripped
    else:
        m = _START_NUM.match(f)
        if not m:
            return None
        printed = int(m.group(1))
        title = title[m.end():]
    title = title.strip(" .…_-–")
    if _letters(title) < 3 and pending:
        title = pending
    if _letters(title) < 2:
        return None
    return _entry_of(title, printed)


def _entry_of(title, printed):
    if _TABLE_WORD.match(title):
        kind = "table"
    elif _FIGURE_WORD.match(title):
        kind = "figure"
    else:
        kind = "section"
    number = _number_of(title)
    level = (len(re.split(r"[.\-–]", number)) if number else 1) if kind == "section" else 0
    return title, printed, kind, number, min(level, _LEVEL_MAX)


def _read_toc(lines, removed, work):
    """[(run, entries)] for each contents candidate that yields entries, earliest first, or None. A run is (first, last, trail)."""
    runs = _toc_run(lines, removed, work)
    out = []
    for run in runs:
        entries, pending = [], ""
        for p in range(run[0], run[1] + 1):
            for i, raw in enumerate(lines[p]):
                if i in removed[p] or len(raw) > MAX_LINE or len(entries) >= MAX_ENTRIES:
                    continue
                f = fold_line(raw)
                if run[2]:
                    found = _trailing_entry(f)
                    if not found:
                        pending = f if _letters(f) >= 4 and len(f) < 140 else pending
                        continue
                    parsed = _entry_of(*found)
                    pending = ""
                else:
                    if not _LEADER.search(f):
                        pending = f if _letters(f) >= 4 and len(f) < 140 else pending
                        continue
                    parsed = _parse_entry(f, pending)
                    pending = ""
                if parsed:
                    entries.append(_Entry(*parsed, (p, i), trail=run[2]))
        if run[2]:
            _chapter_levels(entries)
        if entries:
            out.append((run, entries))
    return out or None


def _chapter_levels(entries):
    """A contents list whose chapters carry a chapter word ("Section 4", "Chapter 2", "فصل 3") and whose other entries carry no number:
    those entries are one level below the chapter before them (RI-1: a code's contents lists its rules under its Sections)."""
    chapters = [e for e in entries if e.kind == "section" and _CHAPTER.match(e.text)]
    if len(chapters) < 3:
        return
    under = False
    for e in entries:
        if e.kind != "section":
            continue
        if _CHAPTER.match(e.text):
            under = True
        elif under and not e.number:
            e.level = 2


def _entry_keys(entry):
    keys = [_key(entry.text)]
    shown = entry.text[len(_NUMBERING.match(entry.text).group(0)):] if _NUMBERING.match(entry.text) else entry.text
    other = _key(shown)
    if len(other) >= 3 and other != keys[0]:
        keys.append(other)
    return keys


def _locate_toc(index, entries, first_page, n_pages):
    """Vote the file-page-minus-printed-page offset on a sample, then look each entry up near its expected page.
    Returns (offset, found section entries) or (None, 0)."""
    sample = [e for e in entries if e.kind == "section" and _letters(e.text) >= 6]
    sample = sample[::max(1, len(sample) // VOTE_SAMPLE)][:VOTE_SAMPLE]
    votes = Counter()
    for e in sample:
        keys = _entry_keys(e)
        for p in range(max(first_page, e.printed - 1), min(n_pages, e.printed + VOTE_SPAN)):
            if any(index.find(p, k) is not None for k in keys) or index.fuzzy(p, keys[0])[0] >= FUZZY_VOTE:
                votes[p + 1 - e.printed] += 1
    if not votes:
        return None, 0
    offset = max(votes.items(), key=lambda kv: (kv[1], -kv[0]))[0]
    cursor, found = (first_page - 1, -1), 0
    for e in entries:
        expected = e.printed + offset - 1
        e.page = min(max(expected, first_page), n_pages - 1) + 1
        pages = [q for q in (expected, expected + 1, expected - 1) if first_page <= q < n_pages]
        if e.kind != "section":
            for q in pages:
                if any(index.find(q, k) is not None for k in _entry_keys(e)):
                    e.page = q + 1
                    break
            continue
        best = None
        for q in pages:
            if q < cursor[0]:
                continue
            for k in _entry_keys(e):
                i = index.find(q, k, cursor[1] if q == cursor[0] else -1)
                if i is not None:
                    best = (q, i)
                    break
            if best:
                break
        if best is None:
            top = (0.0, None, None)
            for q in pages:
                if q < cursor[0]:
                    continue
                score, i = index.fuzzy(q, _entry_keys(e)[0], cursor[1] if q == cursor[0] else -1)
                if i is not None and score > top[0] and score >= FUZZY_FOUND:
                    top = (score, q, i)
                if top[0] >= 0.8:
                    break
            if top[1] is not None:
                best = (top[1], top[2])
        if best:
            e.pos, e.page, cursor = best, best[0] + 1, best
            found += 1
    return offset, found


# -- evidence 4: patterns in the body, and the labels ---------------------------------------------------------------------------------

def _persian(f):
    """Whether most of the letters of a folded line are Persian or Arabic (the lines a bidi extraction can reverse)."""
    fa = len(_FA_LETTER.findall(f))
    return fa * 2 >= max(1, _letters(f))


def _classify(f):
    """(score, level, kind, number) when the folded line looks like a heading, else None. Score 3 is strong. A bare number over
    BARE_MAX is returned with score 1 and kind "big": never a heading by itself, only a candidate for `_pattern_starts` to read as
    a bidi-reversed sub-heading (RI-1)."""
    if not f or len(f) > HEADING_MAX_CHARS or _letters(f) < 2 or _LEADER.search(f):
        return None
    low = f.casefold().strip(" :.-–")
    if low.startswith(("doi", "http", "www.")) or "doi.org" in low or "doi:" in low or _URL.search(f):
        return None
    if low in _KEY_HEADINGS:
        return 3, 1, "body", ""
    m = _CHAPTER.match(f)
    if m and len(f) < 90 and (f[-1] not in _SENTENCE_END[:-1]) and len(f[m.end():].split()) <= CHAPTER_MAX_WORDS:
        number = m.group(1) if m.group(1)[0].isdigit() else ""
        return 3, (len(re.split(r"[.\-–]", number)) if number else 1), "body", number
    if _APPENDIX.match(f) and len(f) <= 100 and f[-1] not in _SENTENCE_END[:-1]:
        return 3, 1, "appendix", ""
    if f[-1] in _SENTENCE_END:
        return None
    m = _NUM.match(f)
    if not m or _letters(f) < 4:
        return None
    words = m.group(2).split()
    if not 1 <= len(words) <= HEADING_MAX_WORDS:
        return None
    numeric = [w.strip("().,:;-–").isdigit() for w in words]
    if sum(numeric) >= 2 or numeric[-1]:
        return None
    first = m.group(2)[0]
    if first.isascii() and first.islower():
        return None
    number = m.group(1).strip(".-–")
    depth = len(re.split(r"[.\-–]", number))
    if depth >= 2:
        return 2, min(depth, _LEVEL_MAX), "body", number
    if int(number) <= BARE_MAX:
        return 1, 1, "body", number
    return (1, 1, "big", number) if _persian(f) and int(number) <= BARE_BIG else None


def _style(f):
    """How a bare number is set off from its title ("-", ".", ")", "" ...): a document sets its chapter numbers one way, and a list
    or a footnote often another (RI-1)."""
    m = _NUM.match(f)
    if not m:
        return "end"
    return _SEP_RUN.match(f, m.end(1)).group(0).replace(" ", "").translate(_DASHES)


def _label(f):
    m = _LABEL.match(f)
    if not m or len(f) > 150:
        return None
    rest = f[m.end():].strip()
    if rest and rest[0] not in ":.-–—)" and (rest.split()[0] in _LABEL_PROSE or (rest[0].isascii() and rest[0].islower())):
        return None
    if len(rest.split()) > 20:
        return None
    word = m.group(1)
    kind = "tables" if _TABLE_WORD.match(word) else "figures"
    return kind, f"{word} {m.group(2)}", _clean(rest.lstrip(":.-–—) "))


def label_line(line):
    """R4: whether one raw text line is a table or figure label by the anatomy's own rule (`_label` on the folded line, the rule the
    tables and figures lists are built with), so the chunker starts a chunk at a caption exactly where the anatomy lists one. A line
    over MAX_LINE characters is never one."""
    return len(line) <= MAX_LINE and _label(fold_line(line)) is not None


def one_line(value, limit):
    """R4: `value` as one line of at most `limit` characters (controls, bidi and zero-width characters become spaces)."""
    return _clean(value, limit)


def _fragmented(page_lines):
    """RI-1: whether a page is one word (or run) per line, as a PDF reader writes a page whose text runs are placed one by one:
    many lines that are only white space, the rest short and mostly one word (a table's cells are short too, but not one word)."""
    if len(page_lines) < FRAGMENT_LINES:
        return False
    blank = [raw for raw in page_lines if not raw.strip()]
    if len(blank) < FRAGMENT_BLANK * len(page_lines):
        return False
    kept = [raw.strip() for raw in page_lines if raw.strip()]
    sizes = sorted(map(len, kept))
    return (bool(sizes) and sizes[len(sizes) // 2] <= FRAGMENT_MEDIAN
            and sum(" " not in raw for raw in kept) >= FRAGMENT_SINGLE * len(kept))


def _visual_lines(page_lines, fragmented=None):
    """[(first line index, text)] of the lines a reader sees. A page of one run per line (`_fragmented`) is rejoined the way the
    extraction marks it: a line of two or more spaces, or a line that ends in two spaces, ends a visual line, and a single space or
    an empty line is the space between runs. Any other page is its own lines. The text may span several lines of the page; the
    heading starts at the first (RI-1, word-run rejoin)."""
    if not (_fragmented(page_lines) if fragmented is None else fragmented):
        return [(i, raw) for i, raw in enumerate(page_lines)]
    out, cur, first = [], "", None
    for i, raw in enumerate(page_lines):
        if raw.strip():
            if first is None:
                first = i
            cur += raw
            if raw.endswith("  "):
                out.append((first, cur))
                cur, first = "", None
        elif len(raw) >= 2:
            if first is not None:
                out.append((first, cur))
            cur, first = "", None
        elif first is not None:
            cur += " "
        if len(cur) > MAX_LINE:                      # not a visual line: stop joining, the text stays as it is
            out.append((first, cur))
            cur, first = "", None
    if first is not None:
        out.append((first, cur))
    return out


def _trailing_entry(f):
    """(title, page number) when a folded line is a title followed by a page number, as a contents list prints it without leaders."""
    m = _END_NUM.search(f)
    if not m or m.start() < 2 or not f[m.start() - 1].isspace() or _LEADER.search(f):
        return None
    title = f[:m.start()].rstrip(" .…_-–—")
    return (title, int(m.group(1))) if _letters(title) >= 3 else None


def _is_monotone(numbers):
    return len(numbers) < 2 or sum(b >= a for a, b in zip(numbers, numbers[1:])) >= TRAIL_MONOTONE * (len(numbers) - 1)


def _trailing_lines(units):
    """The units ((index, folded text) pairs of a page) that sit in a block of TRAIL_BLOCK or more consecutive lines that each end in a
    page number which does not fall: a contents list without leaders. Its lines are not heading candidates (RI-1)."""
    inside, block = set(), []

    def close():
        if len(block) >= TRAIL_BLOCK and _is_monotone([n for _i, n in block]):
            inside.update(i for i, _n in block)
        block.clear()

    for i, f in units:
        found = _trailing_entry(f) if f and len(f) <= MAX_LINE else None
        if found:
            block.append((i, found[1]))
        elif f:
            close()
    close()
    return inside


def _weak_shape(f):
    """RI-1: the line alone: short, a letter first, no digit, no sentence end, not a caption or a URL."""
    return not (not 3 <= len(f) <= WEAK_CHARS or _letters(f) < 3 or len(f.split()) > WEAK_WORDS or f[-1] in _SENTENCE_END
                or not f[0].isalpha() or (f[0].isascii() and f[0].islower()) or any(ch.isdigit() for ch in f)
                or _TABLE_WORD.match(f) or _FIGURE_WORD.match(f) or _URL.search(f))


def _standalone(f, before, after, blank):
    """RI-1: whether a folded line is an unnumbered heading by its place alone: `_weak_shape`, between a paragraph and body text (E3's
    "short-standalone" rule for fa-paper6, whose headings carry no number). `before` and `after` are the folded neighbours (None at a
    page's edge: its text is then not asked), `blank` whether a blank line lies before the line."""
    if after is None or len(after) < WEAK_AFTER:
        return False
    return before is None or (len(before) >= WEAK_BEFORE and (blank or before[-1] in _SENTENCE_END))


def _opens_page(f, last):
    """The first line of a page is an unnumbered heading only when the page before ended a sentence: a short first line after a paragraph
    that runs over the page break is the paragraph's last line."""
    return last is None or last[-1:] in _SENTENCE_END


def _scan(lines, offsets, work, want_patterns, ignore=frozenset()):
    """One pass over the kept lines: heading candidates (when asked) and the labels of tables, figures and appendices. A line in
    `ignore` ((page, line) pairs: the contents page's own entries) is not read, whether or not it is still in the text. A page that
    is one run per line is read as its rejoined lines, and a leaderless contents list is not read for headings (RI-1). Candidates
    are bounded per family (CANDIDATES each of strong, numbered, bare and unnumbered, RI-1a)."""
    cands, labels = [], {"tables": {}, "figures": {}, "appendices": {}}
    family, last = Counter(), None
    for p, page_lines in enumerate(lines):
        if not work.spend(len(page_lines)):
            break
        offs = offsets[p]
        fragmented = _fragmented(page_lines)
        seq = [(i, raw) for i, raw in _visual_lines(page_lines, fragmented) if offs[i] >= 0 and raw.strip()]
        before_page, last = last, (fold_line(seq[-1][1]) if seq and len(seq[-1][1]) <= MAX_LINE else "")
        units = []
        for k, (i, raw) in enumerate(seq):
            if not raw or len(raw) > 200 or (p, i) in ignore:
                continue
            f = fold_line(raw)
            if f:
                units.append((k, i, raw, f))
        listed = _trailing_lines([(i, f) for _k, i, _raw, f in units]) if want_patterns else ()
        for k, i, raw, f in units:
            found = _label(f)
            if found:
                kind, name, title = found
                if len(labels[kind]) < MAX_LABELS:
                    labels[kind].setdefault(name, (offs[i], p, title))
                continue
            hit = _classify(f) if want_patterns else None
            if _APPENDIX.match(f) and len(f) <= 100 and len(labels["appendices"]) < MAX_LABELS:
                labels["appendices"].setdefault(" ".join(f.split()[:2]), (offs[i], p, _clean(f)))
            if i in listed:
                continue
            title = _clean(raw)
            if want_patterns and not hit and (fragmented or len(lines) <= 2) and _weak_shape(f):
                before, after = (fold_line(seq[k - 1][1]) if k else None), (fold_line(seq[k + 1][1]) if k + 1 < len(seq) else None)
                if (_standalone(f, before, after, k > 0 and seq[k][0] - seq[k - 1][0] > 1 and not fragmented)
                        and (k > 0 or _opens_page(f, before_page))):
                    if family[0] < CANDIDATES:
                        family[0] += 1
                        cands.append({"p": p, "i": i, "title": title, "level": 2, "number": "", "kind": "body", "score": 1,
                                      "weak": True})
                    continue
            if hit:
                score, level, kind, number = hit
                if family[score] < CANDIDATES:
                    family[score] += 1
                    cand = {"p": p, "i": i, "title": title, "level": level, "number": number,
                            "kind": "body" if kind == "big" else kind, "score": score}
                    if score == 1:
                        cand["big"] = kind == "big"
                        cand["fa"] = _persian(f)
                        cand["sep"] = _style(f)
                        cand["edge"] = i < RUNNING_ZONE or len(page_lines) - i <= RUNNING_ZONE
                    cands.append(cand)
    return cands, labels


def _isolated(c, near, paged=False):
    """Whether `c` is not on a crowded page: on a paged document a page with more than PAGE_CROWD bare candidates holds rows of a table
    or a list, not chapters (RI-1: footnote markers 1-5 in a cluster were the longest run and outvoted the chapter numbers)."""
    return not (paged and len(near[c["p"]]) > PAGE_CROWD)


def _bare_chain(bare, n_pages=1):
    """The ascending chain 1, 2, 3 ... (a number may be skipped once) of bare candidates that stands for the document's own top-level
    numbering: the chain with the most members that are not on a crowded page, then the longest. A chain is made of one style of numbers (`_style`), and
    a number at a page's edge that follows the page is a page number. One pass per style; the best chain ending at each value."""
    track = defaultdict(set)
    for c in bare:
        if c.get("edge"):
            track[int(c["number"]) - c["p"]].add(c["p"])
    bare = [c for c in bare if not c.get("edge") or len(track[int(c["number"]) - c["p"]]) < PAGE_TRACK]   # a page number in a header
    near = defaultdict(list)
    for c in bare:
        near[c["p"]].append(c["i"])
    best_chain, best_key = [], (-1, -1)
    for style in sorted({c.get("sep", "") for c in bare}):
        chain = _chain([c for c in bare if c.get("sep", "") == style], near, n_pages > 2)
        key = (sum(_isolated(c, near, n_pages > 2) for c in chain), len(chain))
        if key > best_key:
            best_chain, best_key = chain, key
    if len(best_chain) < BARE_RUN or best_key[0] < BARE_RUN or len(best_chain) < CHAIN_FILL * int(best_chain[-1]["number"]):
        return []                       # too many numbers missing on the way: it is not the document's own numbering
    return best_chain


def _chain(bare, near, paged=False):
    states, best = [], {}
    for c in bare:
        value = int(c["number"])
        weight = 1 if _isolated(c, near, paged) else 0
        pick = (weight, 1, -1) if value in (1, 2) else None
        for before in (value - 1, value - 2):
            k = best.get(before)
            if k is not None:
                option = (states[k][0] + weight, states[k][1] + 1, k)
                if pick is None or option[:2] > pick[:2]:
                    pick = option
        if pick is None:
            continue
        states.append((pick[0], pick[1], pick[2], c, value))
        k = len(states) - 1
        if value not in best or states[best[value]][:2] < states[k][:2]:
            best[value] = k
    if not states:
        return []
    k = max(range(len(states)), key=lambda j: (states[j][0], states[j][1], -j))
    chain = []
    while k >= 0:
        chain.append(states[k][3])
        k = states[k][2]
    chain.reverse()
    return chain


def _reversed_children(chain, rest):
    """RI-1: sub-headings of the chain's chapters that a bidi extraction wrote as "kN." for "N.k" (4.1 comes out as "14."): a Persian
    bare candidate outside the chain, whose digits are k then the digits of the chapter number N in force there, is "N.k", level 2.
    The k of one chapter must themselves run 1, 2, 3 ... (BARE_RUN or more of them): table rows and list items do not."""
    marks = [((c["p"], c["i"]), c["number"]) for c in chain]
    keys = [m[0] for m in marks]
    groups = defaultdict(list)
    for c in rest:
        if not c.get("fa"):
            continue
        at = bisect_right(keys, (c["p"], c["i"])) - 1
        if at < 0:
            continue
        chapter, digits = marks[at][1], c["number"]
        sub = digits[:-len(chapter)]
        if digits.endswith(chapter) and sub and sub[0] != "0" and len(sub) <= 3:
            groups[at].append({**c, "number": sub})
    out = []
    for at, children in groups.items():
        near = defaultdict(list)
        for c in children:
            near[c["p"]].append(c["i"])
        run = _chain(children, near)
        if len(run) >= BARE_RUN:
            out.extend({**c, "number": f"{marks[at][1]}.{c['number']}", "level": 2, "score": 2} for c in run)
    return out


def _pattern_starts(cands, n_pages=1, persian=None):
    by_page = defaultdict(list)
    for c in cands:
        if not c.get("big"):
            by_page[c["p"]].append(c["i"])
    kept = []
    for c in cands:
        if c.get("big"):
            kept.append(c)
            continue
        near = by_page[c["p"]]
        count = bisect_right(near, c["i"] + CLUSTER_LINES) - bisect_left(near, c["i"] - CLUSTER_LINES) - 1
        if count < CLUSTER or c["score"] >= 3:
            kept.append(c)
    out = [c for c in kept if c["score"] >= 2]
    weak = [c for c in kept if c.get("weak")]
    if len(weak) >= BARE_RUN:               # unnumbered headings by their place: one or two lines are not a pattern
        out.extend(weak)
    small = [c for c in kept if c["score"] < 2 and not c.get("big") and not c.get("weak")
             and (persian is None or c.get("fa") == persian)]     # a Persian document's chapters are not set in Latin, nor the reverse
    chain = _bare_chain(small, n_pages)  # one document has one top-level numbering: the best ascending chain; a list restarts at 1
    out.extend(chain)
    if chain:
        taken = {(c["p"], c["i"]) for c in chain}
        out.extend(_reversed_children(chain, [c for c in kept if c["score"] < 2 and not c.get("weak")
                                              and (c["p"], c["i"]) not in taken]))
    out.sort(key=lambda c: (c["p"], c["i"]))
    return [{k: c[k] for k in ("p", "i", "title", "level", "number", "kind")} for c in out]


# -- sections -------------------------------------------------------------------------------------------------------------------

def _split_span(a, b, text, page_starts):
    """[a, b) cut into parts: at every MAX_SECTION_PAGES pages, then at line starts every PART_CHARS if still too long."""
    first, last = bisect_right(page_starts, a), bisect_right(page_starts, max(a, b - 1))
    cuts = [a]
    if last - first + 1 > MAX_SECTION_PAGES:
        page = first + MAX_SECTION_PAGES
        while page <= last:
            cuts.append(page_starts[page - 1])
            page += MAX_SECTION_PAGES
    cuts.append(b)
    out = []
    for x, y in zip(cuts, cuts[1:]):
        while y - x > MAX_SECTION_CHARS:
            k = text.find("\n", x + PART_CHARS, y)
            if k < 0 or k + 1 >= y:
                break
            out.append((x, k + 1))
            x = k + 1
        out.append((x, y))
    return out


def _sections(starts, text, page_starts, offsets):
    """Ordered, contiguous sections covering `text` from `starts` (see the module doc); no structure gives page windows."""
    if not text.strip():
        return []
    spots = []
    for s in starts:
        off = offsets[s["p"]][s["i"]] if s["i"] is not None and s["i"] >= 0 else page_starts[s["p"]]
        if off < 0 or (spots and off <= spots[-1][0]):
            continue
        spots.append((off, s))
    plain = not spots
    if spots and spots[0][0] > 0:
        if not text[:spots[0][0]].strip():
            spots[0] = (0, spots[0][1])
        else:
            spots.insert(0, (0, {"title": "Opening", "level": 1, "number": "", "kind": "front"}))
    if plain:
        spots = [(0, {"title": "Document", "level": 1, "number": "", "kind": "window"})]
    raw, stack = [], []
    for k, (off, s) in enumerate(spots):
        end = spots[k + 1][0] if k + 1 < len(spots) else len(text)
        level = _level(s["level"])
        stack = [x for x in stack if x[0] < level] + [(level, _clean(s["title"], 60))]
        path = _clean(" › ".join(t for _, t in stack), MAX_PATH)
        raw.append((off, end, s, level, path))
    out = []
    for off, end, s, level, path in raw:
        parts = _split_span(off, end, text, page_starts)
        for j, (a, b) in enumerate(parts):
            pf, pt = bisect_right(page_starts, a), bisect_right(page_starts, max(a, b - 1))
            title, kind = s["title"], s["kind"]
            if len(parts) > 1 or plain:
                title = _clean(f"{title} ({'p. ' + str(pf) + '–' + str(pt) if pf != pt else 'p. ' + str(pf)})", MAX_TITLE)
                kind = "window"
            out.append({"id": "", "title": title, "number": s["number"] if j == 0 else "", "level": level, "path": path,
                        "page_from": pf, "page_to": pt, "start": a, "end": b, "kind": kind})
    return out


def _spread_order(count):
    """0 .. count-1 in the order that keeps what is left evenly spaced: 0, then the middle, then the quarters ... (bit reversal)."""
    width = max(1, (count - 1).bit_length())
    return sorted(range(count), key=lambda j: int(format(j, f"0{width}b")[::-1], 2))


def _trim(sections, budget):
    """At most MAX_SECTIONS sections and `budget` bytes. The deepest level is merged into the section before it first, and inside a
    level the sections to merge are spread over the whole document, so what is left is evenly spaced (RI-1a: "the deepest, then the
    latest" left a 972-page code's last 228 pages as one section). The eight-page parts of a section over eight pages are merged last,
    after every other section, so the page-window rule is the last thing the cap gives up."""
    sizes = [len(json.dumps(s, ensure_ascii=False).encode()) + 2 for s in sections]
    total, n = sum(sizes), len(sections)
    if n <= MAX_SECTIONS and total <= budget:
        return sections
    drop, levels = set(), defaultdict(list)
    for k in range(1, n):
        levels[sections[k]["kind"] == "window", sections[k]["level"]].append(k)     # an eight-page part of a long section goes last
    for window, level in sorted(levels, key=lambda key: (key[0], -key[1])):
        ks = levels[window, level]
        for j in _spread_order(len(ks)):
            if n - len(drop) <= MAX_SECTIONS and total <= budget:
                break
            drop.add(ks[j])
            total -= sizes[ks[j]]
    out = []
    for k, s in enumerate(sections):
        if k in drop:
            out[-1]["end"], out[-1]["page_to"] = s["end"], s["page_to"]
        else:
            out.append(s)
    return out


# -- the rest of the shape --------------------------------------------------------------------------------------------------------

def _nul_share(pages, given):
    """The share of U+0000 characters. `given` is the share the page reader measured BEFORE the ingest replaced U+0000 by a space
    (R2 hands it over), so the pages here no longer show it; a value that is not a number from 0 to 1 is ignored."""
    if isinstance(given, (int, float)) and not isinstance(given, bool) and 0.0 <= given <= 1.0:
        return round(float(given), 4)
    return round(sum(p.count("\0") for p in pages) / (sum(map(len, pages)) or 1), 4)


def presentation_share(text):
    """The share of `text` that is Arabic presentation-form glyphs (NFKC folds them to letters). R4 measures it on the pages BEFORE
    it normalises them, since afterwards there are none left."""
    return round((len(text) - len(_PRESENTATION.sub("", text))) / max(1, len(text)), 4)


def _signals(pages, lines, text, nul_share=None):
    nonempty = short = 0
    for page_lines in lines:
        for raw in page_lines:
            if raw.strip():
                nonempty += 1
                short += len(raw.strip()) <= 3
    return {"empty_pages": sum(1 for p in pages if not p.strip()), "nul_share": _nul_share(pages, nul_share),
            "presentation_forms": presentation_share(text),
            "short_line_share": round(short / nonempty, 4) if nonempty else 0.0}


def _languages(text):
    fa = len(text) - len(_FA_LETTER.sub("", text))
    en = len(text) - len(_LATIN.sub("", text))
    both = fa + en
    return {"fa": round(fa / both, 4) if both else 0.0, "en": round(en / both, 4) if both else 0.0}


def _terms(text):
    """The TERMS most distinctive terms: term frequency, weighted by how few blocks of the text hold the term."""
    sample, tf, df, blocks, pos = text[:MAX_TERM_CHARS], Counter(), Counter(), 0, 0
    while pos < len(sample):
        end = sample.find("\n", pos + TERM_BLOCK)
        end = len(sample) if end < 0 else end
        found = tokens(sample[pos:end])
        tf.update(found)
        df.update(set(found))
        blocks += 1
        pos = end + 1
    ranked = []
    for term, count in tf.items():
        if len(term) < TERM_MIN_LEN or not any(c.isalpha() for c in term) or count < 2:
            continue
        share = df[term] / blocks
        if blocks >= 6 and share > TERM_MAX_DF:
            continue
        ranked.append((-count * math.log(1 + blocks / df[term]), term))
    ranked.sort()
    return [_clean(term, 40) for _, term in ranked[:TERMS]]


def _measure(anatomy):
    return len(json.dumps(anatomy, ensure_ascii=False).encode())


def _section_ids(sections):
    for n, s in enumerate(sections, 1):
        s["id"] = f"s{n}"


def _owner(sections, starts, offset):
    return sections[max(0, bisect_right(starts, offset) - 1)]["id"] if sections else ""


# -- the analysis -------------------------------------------------------------------------------------------------------------------

def _no_labels():
    return {"tables": {}, "figures": {}, "appendices": {}}


def _spread(entries, last, n_pages):
    """The share of the pages after the contents that the placed entries span: a book's own contents reaches across its body, a list
    that belongs to one part (an appendix's notes) does not."""
    pages = [e.pos[0] for e in entries if e.kind == "section" and e.pos]
    room = n_pages - last - 2
    return (max(pages) - min(pages)) / room if pages and room > 0 else 0.0


def _choose_toc(index, reads, n_pages):
    """(run, entries, offset) of the contents to use, or None. Each candidate is placed in the body and must pass TOC_ACCEPT. The
    earliest that also spans the body (TOC_SPREAD) is the book's own and ends the search; when none does, the earliest that
    passes is used, as before (RI-1a: the first list that passed 30% was taken, which on a 972-page code was an appendix's own list)."""
    fallback = None
    for run, entries in reads:
        offset, found = _locate_toc(index, entries, run[1] + 1, n_pages)
        wanted = [e for e in entries if e.kind == "section"]
        if offset is None or not wanted or found < TOC_ACCEPT * len(wanted):
            continue
        read = (run, entries, offset)
        if _spread(entries, run[1], n_pages) >= TOC_SPREAD:
            return read
        fallback = fallback or read
    return fallback


def _toc_labels(labels, entries, page_starts, n_pages):
    """Tables and figures the contents page listed and the body did not label are added to the lists, at the page the offset
    expects. Returns the entries that did not fit in a full list."""
    lost = []
    for e in entries:
        if e.kind == "section":
            continue
        found = _label(e.text)
        bucket = labels["tables" if e.kind == "table" else "figures"]
        name = found[1] if found else " ".join(e.text.split()[:2])
        if name in bucket:
            continue
        if len(bucket) < MAX_LABELS:
            bucket[name] = (page_starts[e.page - 1] if 0 < (e.page or 0) <= n_pages else 0, (e.page or 1) - 1, _clean(e.text))
        else:
            lost.append(e)
    return lost


def _analyse(pages, kind, bookmarks, headings, nul_share=None):
    n_pages = len(pages)
    lines = [page.split("\n") for page in pages]
    work = _Work()
    removed, removed_lines = _running(lines)
    text, page_starts, offsets = _layout(lines, removed)
    index = _Index(lines, removed, work)
    starts, method, extra = [], "none", {"toc_pages": [], "toc_offset": None, "toc_entries": 0, "toc_removed": 0,
                                         "toc_unplaced": []}
    toc_entries, gone = [], set()
    structural = kind != "csv"
    if structural and bookmarks:
        starts = _bookmark_starts(index, bookmarks, n_pages)
        method = "bookmarks" if starts else method
    if structural and not starts and kind == "md":
        starts = _markdown_starts(lines, removed, work)
        method = "headings" if starts else method
    if structural and not starts and headings:
        starts = _heading_starts(index, headings, n_pages)
        method = "headings" if starts else method
    if structural and not starts and n_pages >= 3:
        chosen = _choose_toc(index, _read_toc(lines, removed, work) or (), n_pages)
        if chosen:
            (first, last, trail), entries, offset = chosen
            wanted = [e for e in entries if e.kind == "section"]
            # A leader line leaves the text only when its entry lives on in the anatomy: a section placed in the body, one of
            # the MAX_UNPLACED titles kept in `toc_unplaced`, or a table or figure kept in its list (decided below, once the
            # body's own labels are known). Every other entry's line stays where it is. A contents without leaders is never
            # removed: its lines could be data (RI-1).
            unplaced = [e for e in wanted if not e.pos]
            listed = unplaced[:MAX_UNPLACED]
            gone = set() if trail else {id(e) for e in entries if e.kind != "section" or e.pos}
            if not trail:
                gone.update(id(e) for e in listed)
            for e in entries:
                if id(e) in gone:
                    removed[e.source[0]].add(e.source[1])
            text, page_starts, offsets = _layout(lines, removed)
            for e in wanted:
                if e.pos:
                    p, i = e.pos
                    shown = _clean(lines[p][i])
                    number, level = e.number, e.level
                    if trail and not number:                   # the body line carries the number the contents page left out
                        number = _number_of(fold_line(lines[p][i]))
                        level = max(level, len(re.split(r"[.\-–]", number)) if number else 1)
                    starts.append({"p": p, "i": i, "title": shown, "level": level, "number": number, "kind": "body"})
            method, toc_entries = "toc", entries
            extra.update(toc_pages=[first + 1, last + 1], toc_offset=offset, toc_entries=len(entries),
                         toc_unplaced=[_clean(e.text) for e in listed])
    want_patterns = structural and not starts
    toc_lines = frozenset(e.source for e in toc_entries)
    cands, labels = _scan(lines, offsets, work, want_patterns, toc_lines) if structural else ([], _no_labels())
    if toc_entries:
        lost = _toc_labels(labels, toc_entries, page_starts, n_pages)
        if lost:                                         # a full list: the line of an entry that did not fit stays in the text
            for e in lost:
                removed[e.source[0]].discard(e.source[1])
                gone.discard(id(e))
            text, page_starts, offsets = _layout(lines, removed)
            cands, labels = _scan(lines, offsets, work, want_patterns, toc_lines)
            _toc_labels(labels, toc_entries, page_starts, n_pages)
        extra["toc_removed"] = len(gone)
    if want_patterns:
        starts = _pattern_starts(cands, n_pages, _languages(text)["fa"] >= 0.5)
        method = "patterns" if starts else method
    sections = _sections(starts, text, page_starts, offsets)
    _section_ids(sections)

    def listing(bucket, owners):
        starts_of = [o["start"] for o in owners]
        items = sorted(bucket.items(), key=lambda kv: (kv[1][0], kv[0]))[:MAX_LABELS]
        return [{"label": _clean(name, 80), "title": title, "page": min(p + 1, max(1, n_pages)),
                 "section": _owner(owners, starts_of, off)} for name, (off, p, title) in items]

    def lists(owners):
        return {key: listing(labels[key], owners) for key in ("tables", "figures", "appendices")}

    anatomy = {"version": VERSION, "method": method, "pages": n_pages, "chars": len(text),
               "languages": _languages(text), "signals": _signals(pages, lines, text, nul_share), "page_starts": page_starts,
               "sections": [], **lists(sections), **extra,
               "removed_lines": [_clean(f, MAX_LINE) for f in removed_lines], "terms": _terms(text),
               "opening": _clean(_opening(text), OPENING_CHARS) if text.strip() else ""}
    sections = _trim(sections, MAX_ANATOMY_BYTES - _measure(anatomy) - 2048)
    anatomy["sections"] = sections
    anatomy.update(lists(sections))               # a label's section is one that is still in the result
    if _measure(anatomy) > MAX_ANATOMY_BYTES:
        raise ValueError("the anatomy does not fit its byte cap")
    return anatomy, text


def _plain(pages, reason, nul_share=None):
    """No structure and no removal: the pages joined, in eight-page windows. Nothing here can fail on text."""
    text = "\n".join(pages)
    starts, pos = [], 0
    for page in pages:
        starts.append(pos)
        pos += len(page) + 1
    if len(starts) > MAX_PAGES:
        starts = [0]
    n = len(starts)
    sections = []
    if text:
        step = MAX_SECTION_PAGES
        for k in range(0, n, step):
            end = starts[k + step] if k + step < n else len(text)
            title = "Document" if n <= step else f"Document (p. {k + 1}–{min(k + step, n)})"
            sections.append({"id": f"s{len(sections) + 1}", "title": title, "number": "", "level": 1, "path": title,
                             "page_from": k + 1, "page_to": min(k + step, n), "start": starts[k], "end": end, "kind": "window"})
    anatomy = {"version": VERSION, "method": "none", "pages": n, "chars": len(text),
               "languages": {"fa": 0.0, "en": 0.0},
               "signals": {"empty_pages": 0, "nul_share": _nul_share(pages, nul_share), "presentation_forms": 0.0, "short_line_share": 0.0},
               "page_starts": starts, "sections": sections, "tables": [], "figures": [], "appendices": [], "toc_pages": [],
               "toc_offset": None, "toc_entries": 0, "toc_removed": 0, "toc_unplaced": [], "removed_lines": [], "terms": [],
               "opening": "", "degraded": reason}
    return anatomy, text


def _pages_of(pages):
    if isinstance(pages, str):
        return [pages]
    try:
        return [p if isinstance(p, str) else ("" if p is None else str(p)) for p in pages]
    except Exception:
        return []


def _listed(value):
    try:
        return list(islice(value, MAX_RAW_ENTRIES)) if value else []
    except Exception:
        return []


def analyse_document(pages, *, kind, bookmarks=(), headings=(), nul_share=None):
    """The anatomy of a document and its cleaned text: `Analysed(anatomy, text)`. Never raises (module doc).

    `nul_share` is the share of U+0000 characters the page reader (R2) measured before the ingest replaced them by spaces; when it
    is given it is the `signals.nul_share` (the pages passed in no longer hold any)."""
    pages = _pages_of(pages)
    try:
        kind = kind.lower() if isinstance(kind, str) else "txt"
        if len(pages) > MAX_PAGES:
            pages = ["\n".join(pages)]
        if sum(map(len, pages)) > MAX_CHARS:
            return Analysed(*_plain(pages, "too large", nul_share))
        return Analysed(*_analyse(pages, kind, _listed(bookmarks), _listed(headings), nul_share))
    except Exception as exc:                       # any failure: no structure, all the text (STUDY 4.2, "No TOC or anatomy failure drops text")
        try:
            return Analysed(*_plain(pages, type(exc).__name__, nul_share))
        except Exception:
            return Analysed({"version": VERSION, "method": "none", "pages": 0, "chars": 0, "sections": [], "page_starts": [],
                             "degraded": "failure"}, "")


def document_anatomy(pages, *, kind, bookmarks=(), headings=(), nul_share=None):
    """The anatomy dict alone (`sources.anatomy`); see `analyse_document` for the cleaned text its offsets index into."""
    return analyse_document(pages, kind=kind, bookmarks=bookmarks, headings=headings, nul_share=nul_share).anatomy
