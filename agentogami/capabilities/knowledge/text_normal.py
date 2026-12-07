"""Persian search parity for knowledge text: one small, pure, idempotent normaliser.

Applied to a document's (or page's) text before it is chunked and embedded (`ingest.chunk_document`), and to a search QUERY
before it is embedded or matched (`PgvectorRetriever.search`, `WorldRetriever.search`), so both sides of a match agree.

Why: PDF extraction returns Arabic PRESENTATION-FORM glyphs (U+FB50-U+FDFF, U+FE70-U+FEFF), which NFKC folds back to the
ordinary letters; many PDFs also spell Persian with the Arabic yeh U+064A / kaf U+0643 and stretch words with tatweel U+0640.
A client who searches "آبیاری" or "فناوری" matched none of that lexically (`text_vector` is `to_tsvector('simple')`), and embeddings
of the odd code points are worse.

Benchmark: Persian/Arabic text normalisation -> hermes-agent@0a374d16 tools/threat_patterns.py:scan_for_threats (NFKC to fold compatibility
variants, with a comment that it must not hide invisible characters) and tools/approval_detection.py:_normalize_command_for_detection
-> only NFKC is reusable (Hermes has no yeh/kaf/tatweel folding; it normalises for security matching, not search) -> NFKC plus
the four Persian-specific steps below; ZWNJ is kept, because it is meaningful in Persian -> focused tests in
tests/capabilities/test_knowledge_text_normal.py.

Out on purpose: rejoining word fragments that a PDF splits across lines ("ﺗﺤﺼ | ﯿ | ﻠ | ﯽ"). A line of one to three letters can be a
whole word ("و", "در", "از") on its own line, and without a word list the join cannot tell the two apart, so a wrong join would
corrupt real text. Not done.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

# NET-NEW (Persian search parity for PDFs that carry Arabic code points; no value in REFERENCE-PARAMETERS): the letter mapping
# is Unicode's own pairing of the Arabic letter with the Persian one the keyboard layout produces. Applied after NFKC, which
# first folds the presentation forms to these base letters.
_LETTERS = str.maketrans({
    "ي": "ی",   # ARABIC LETTER YEH -> FARSI YEH
    "ى": "ی",   # ARABIC LETTER ALEF MAKSURA -> FARSI YEH (Persian PDFs use it as a dotless yeh)
    "ك": "ک",   # ARABIC LETTER KAF -> KEHEH
    "ـ": None,       # ARABIC TATWEEL (kashida) is a stretch, never a letter
})
# a run of spaces after text collapses to one; indentation at a line start (a table, a code block) is kept
_SPACES = re.compile(r"(?<=\S) {2,}")


def normalize_knowledge_text(text):
    """NFKC, Arabic yeh/alef-maksura/kaf to the Persian letters, tatweel removed, runs of spaces collapsed.

    ZWNJ (U+200C) is kept. Newlines and tabs are not touched, and ASCII (Latin text, digits, URLs) is unchanged because NFKC
    leaves it alone. Pure and idempotent: normalising a normalised text returns it.
    """
    if not isinstance(text, str):
        raise TypeError("knowledge text must be str")
    return _SPACES.sub(" ", unicodedata.normalize("NFKC", text).translate(_LETTERS))


# The version of the normal form above. Bump it when the form changes. It is part of every chunk id, so
# a source chunked under an older form (the first form, ingested before this existed, has ids without it) is recognisable
# from its first chunk id and is re-chunked on a re-upload or a P70 Replace, with no new column. NET-NEW: 1 is the first version.
KNOWLEDGE_TEXT_FORM = 1
# R4 (STUDY-2026-11 4.5, 11; agentic-rag spec 3.3): the form of a source chunked by section (`ingest.chunk_structured`): a header line
# with the section path and pages, chunks cut at section borders, spans into the cleaned text. NET-NEW: 2 follows 1. ONLY a source that
# is really chunked this way carries it; a CSV, a web page and any document that falls back keep form 1 and their chunk ids, so
# an unchanged re-ingest of them still skips (no paid re-embed), while a PDF ingested under form 1 re-chunks once.
STRUCTURED_TEXT_FORM = 2
# The form of a web page cut at its h1-h3 headings (`ingest.chunk_page`) or a CSV cut at its records (`ingest.chunk_csv`): each
# chunk's first line is `title › heading path` or `title › column names`. NET-NEW: 3 follows 2. A page without headings and a CSV the
# csv module cannot read keep form 1 and their chunk ids; a page or CSV ingested under form 1 is cut again once on its next reading.
HEADED_TEXT_FORM = 3


def chunk_id(source_id, digest, position, form=KNOWLEDGE_TEXT_FORM):
    """The id of chunk `position` (one-based) of a source whose raw text has `digest`, under text form `form`."""
    return hashlib.sha256(f"{source_id}{digest}f{form}:{position}".encode()).hexdigest()
