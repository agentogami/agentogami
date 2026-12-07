"""The document intake's limits (VAULT-AND-CONNECTORS section 8.3), owned by the product that applies them.

Moved verbatim from `agentogami/config.py` in 05.74: the brain's intake (`ext/brain/intake.py`) and the workspace file store
(`ext/workspace.py`, the same per-file ceiling for an upload) are the only readers, so the value has one product owner and no
legacy-core import. The two passage constants at the end are the intake's own copies of `config.RAG_RELEVANCE_FLOOR` and
`config.RAG_PREVIEW_CHARS` (the intake carries its own keyword retriever since 05.73); `tests/retirement/test_brain_lane_repoints.py`
pins them equal until `ext/rag.py` and its `config` rows are deleted."""

# Ingestion — the intake pack's crawl/upload caps (authority:
# VAULT-AND-CONNECTORS.md §8.3, which fixes these as PROPOSED REFERENCE-defaults;
# mirrored in REFERENCE-PARAMETERS §8). Caps are dials — dial down, never delete.
INGEST_MAX_PAGES: int = 200                    # PROPOSED (VAULT §8.3) — crawl page ceiling
INGEST_MAX_DEPTH: int = 3                       # PROPOSED (VAULT §8.3) — crawl depth ceiling
INGEST_MAX_FILE_BYTES: int = 25 * 1024 * 1024  # PROPOSED (VAULT §8.3) — ≤25 MiB per file
INGEST_MAX_CORPUS_BYTES: int = 500 * 1024 * 1024  # PROPOSED (VAULT §8.3) — ≤500 MiB per corpus
# PROPOSED mechanism (VAULT §8.3 "per-page timeout"); the 30 s value is NET-NEW
# conservative — a slow page must not stall the whole crawl.
INGEST_FETCH_TIMEOUT_S: float = 30.0
# PROPOSED (VAULT §8.3 allowlist). Content types we extract text from; anything
# else is refused (no execution, §8.5). MIME forms of html/md/txt/pdf/docx/csv/xlsx.
INGEST_CONTENT_TYPES: frozenset = frozenset({
    "text/html", "text/markdown", "text/plain", "text/csv",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})
# NET-NEW: a modest chunk for the stdlib KeywordRetriever. Chunking quality (overlap,
# semantic splits) belongs behind the RAG seam (ARCHITECTURE §9b), never grown here.
INGEST_CHUNK_CHARS: int = 1_500

# The intake's keyword retriever (copies of config.RAG_*; see the module docstring).
RAG_RELEVANCE_FLOOR: float = 0.1       # OBSERVED (mem0; normalized scale, never raw cosine)
RAG_PREVIEW_CHARS: int = 800           # NET-NEW: inline preview per passage (full via fetch)
