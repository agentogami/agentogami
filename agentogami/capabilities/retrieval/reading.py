"""R6 / STUDY-2026-11 5, 9, 12 / agentic-rag spec AR.5: the pure part of the reading tools (`read_section`, `read_pages`, `read_around`).

The backend hands over chunks (`structure.Piece`), each the exact cleaned text at its span (R4, `ingest.chunk_body`). Everything here
is positions and slices of that one text: stitch the chunks of a section or a window into contiguous runs with the overlap removed
(`ingest.stitch_spans`, the helper `assemble_section` uses), cut the runs by absolute position (a page, a window), and find the chunk
a position falls in, so a read cites the chunk where its text starts. No I/O and no rendering; nothing here parses document text as
anything but text.

Benchmark: character windows with a "continue at" offset -> onyx@23be912 backend/onyx/tools/tool_implementations/file_reader/
file_reader_tool.py (`start_char`, a maximum, "use start_char=B to continue") and codex@a956835 codex-rs/ext/history-notes/src/tools.rs:
HistoryReadItem (`offset_chars`, `limit_chars`) -> read a stored item by character offset -> `read_section(offset=N)` is a character
offset into the assembled section and every cut names the exact next call; `read_around` takes a passage and two sizes.
"""
from __future__ import annotations

from collections.abc import Sequence

from agentogami.capabilities.knowledge.ingest import stitch_spans

from .structure import PagesRead, Piece

Run = tuple[int, int, str]      # (start, end, text): exactly the cleaned text at [start, end)


def stitched(pieces: Sequence[Piece]) -> list[Run] | None:
    """The contiguous runs of `pieces`, overlap removed; None when a stored span is not a body (the source cannot be read this way)."""
    try:
        return stitch_spans([(piece.start, piece.end, piece.text) for piece in pieces])
    except ValueError:
        return None


def joined(runs: Sequence[Run]) -> str:
    """The runs as one text: a gap between two runs held blank lines only, and stays one line break (`ingest.assemble_section`)."""
    return "\n".join(text for _, _, text in runs)


def slice_runs(runs: Sequence[Run], low: int, high: int) -> str:
    """The cleaned text at `[low, high)` that the runs hold, runs joined as in `joined`."""
    parts = []
    for start, end, text in runs:
        a, b = max(start, low), min(end, high)
        if a < b:
            parts.append(text[a - start:b - start])
    return "\n".join(parts)


def absolute_at(runs: Sequence[Run], index: int) -> int:
    """Where in the cleaned text the character at `index` of `joined(runs)` came from."""
    consumed = 0
    for start, end, text in runs:
        if index < consumed + len(text):
            return start + (index - consumed)
        consumed += len(text) + 1
    return runs[-1][1] - 1 if runs else 0


def piece_at(pieces: Sequence[Piece], position: int) -> Piece | None:
    """The chunk whose body holds the cleaned-text position `position`; else the first one that ends after it; else the first."""
    for piece in pieces:
        if piece.start <= position < piece.end:
            return piece
    return next((piece for piece in pieces if piece.end > position), pieces[0] if pieces else None)


def page_bounds(read: PagesRead, page: int) -> tuple[int, int]:
    """`[low, high)` of page `page` (1-based) in the cleaned text: a page begins at `page_starts[page - 1]` and the next begins one
    character (the joining line break) after this one's last."""
    low = read.page_starts[page - 1]
    return low, (read.page_starts[page] - 1 if page < read.pages else read.chars)


def in_contents(read: PagesRead, page: int) -> bool:
    return read.toc is not None and read.toc[0] <= page <= read.toc[1]
