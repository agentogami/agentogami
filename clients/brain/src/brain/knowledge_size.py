"""R7b (STUDY-2026-11 5, 7.1, 7.2, 10 Q7/Q8/Q11; design 10.1): how big an agent's knowledge is, and what that sets.

Pure rules, no I/O (product code imports only agentogami.api). `add_knowledge` (hosts/brain_designer_ops) measures the sources an agent
may read with these and writes `retrieval.tools` itself: the model has no field for it, so it can neither pick nor lower the tier.

Counted in documents: a website is ONE document however many pages were read (Q8, built here for the tier and the limit; the cards and
refs of the tools still list each URL, which has no group column yet). A page's site is its origin (scheme, host, non-default port).
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

# OBSERVED from "basic up to 3 documents and 150,000 characters; the full set above".
BASIC_MAX_DOCUMENTS = 3
BASIC_MAX_CHARS = 150_000
# Q11, the owner's "up to a maximum of 20" (STUDY-2026-11 10): a new design refuses more documents than this. The source-id bound of the
# op (MAX_AGENT_SOURCES 100) is a different, older limit and stays.
MAX_DOCUMENTS = 20
# NET-NEW: a source written before structure reading has no `anatomy.chars`, so it counts by its chunks. The chunker packs at most
# CHUNK_BYTES 1,600 with OVERLAP_BYTES 320 (capabilities/knowledge/ingest.py), so a chunk adds at most 1,280 new characters; the high
# estimate can only move an agent up to `full`, a superset of `basic`, never down.
CHARS_PER_CHUNK = 1_280
# STUDY-2026-11 7.1 (Q7): about 200 words a document for 4 to 8, 100 for 9 to 12 and 60 for 13 to 20, which keeps the guide under
# 's about 6,000 tokens (a Persian word is about 3.75 tokens: 8 x 200, 12 x 100, 20 x 60 are 6,000, 4,500 and 4,500). 1 to 3 documents
# get a short line each. NET-NEW at 9 and above (a reading of 's 200 words), OBSERVED from at 200.
GUIDE_TOKENS = 6_000

# NET-NEW: the bytes of the cards in an add_knowledge result (JSON-encoded, as sent). One card per document is about 1,600 bytes at its
# fullest in Persian (name 160, five titles of 80, twelve terms of 60, a note of 300), so 20 documents would be about 32,000 of
# `propose_agent_ops`'s 40,000-byte result; 16 KiB keeps the rest of the result (the guide rules, the validation, the spec hash) well inside it.
KNOWLEDGE_CARDS_BYTES = 16_384

BASIC, FULL = 'basic', 'full'


@dataclass(frozen=True)
class SourceFacts:
    """What the host read about one ready source: its kind ('page' or 'document'), the characters its anatomy recorded (None: no
    anatomy, a source written before structure reading, a web page or a CSV), its chunk count, and the bounded card fields
    (`structured_read.card_anatomy`: pages, languages, top sections, terms) the guide is written from."""
    kind: str
    chars: int | None
    chunks: int = 0
    card: dict | None = None
    # Read only for a source a batch pins: its stored content hash, and the estimated tokens of its pinned block (None: the
    # host could not read it whole). `add_knowledge` pins it only within the limits, by these numbers, never by `chars`.
    sha256: str | None = None
    pin_tokens: int | None = None

    @property
    def structured(self) -> bool:
        """Read with an anatomy (structure reading): only these answer the outline, mention and page tools. A web page, a CSV and a
        source written before structure reading have none."""
        return self.chars is not None or self.card is not None

    def size(self) -> int:
        return self.chars if self.chars is not None else self.chunks * CHARS_PER_CHUNK


def _origin(name: str) -> str | None:
    try:
        parts = urlsplit(name)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return None
    default = 80 if parts.scheme == 'http' else 443
    return f'{parts.scheme}://{parts.hostname.lower()}' + (f':{port}' if port not in (None, default) else '')


def is_site(key: str) -> bool:
    return key.startswith(('http://', 'https://'))


def document_keys(chosen: dict[str, str], facts: dict[str, SourceFacts]) -> dict[str, str]:
    """{source id: the document it counts toward}. A page is its site's origin; a document is its name, so the same file uploaded twice
    is one document (the client sees one file; `knowledge_sources` already names both uploads for one name); a source with no name is
    itself. Without facts, a source whose name is a web address is a page."""
    keys = {}
    for source_id, name in chosen.items():
        found = facts.get(source_id)
        origin = _origin(name) if found is None or found.kind == 'page' else None
        keys[source_id] = origin or (f'name:{name}' if name else source_id)
    return keys


def document_groups(chosen: dict[str, str], facts: dict[str, SourceFacts]) -> dict[str, list[str]]:
    """{document key: its source ids, by (name, id)}, the documents in the order of their first source (name, id)."""
    keys = document_keys(chosen, facts)
    groups: dict[str, list[str]] = {}
    for source_id in sorted(chosen, key=lambda item: (chosen[item], item)):
        groups.setdefault(keys[source_id], []).append(source_id)
    return groups


def count_documents(chosen: dict[str, str], facts: dict[str, SourceFacts]) -> int:
    return len(set(document_keys(chosen, facts).values()))


def tier_for(chosen: dict[str, str], facts: dict[str, SourceFacts]) -> str | None:
    """`basic` up to 3 documents and 150,000 characters in all, else `full`; None when the host gave no size for some source (nothing
    to measure: the agent keeps today's tools). Only sources with an anatomy count toward `full` (R7b review): the reading tools
    answer "unstructured" for the others, so an agent with no structured source is `basic`, and the others do not push one up."""
    if not chosen or any(source_id not in facts for source_id in chosen):
        return None
    structured = {source_id: name for source_id, name in chosen.items() if facts[source_id].structured}
    chars = sum(facts[source_id].size() for source_id in structured)
    return BASIC if count_documents(structured, facts) <= BASIC_MAX_DOCUMENTS and chars <= BASIC_MAX_CHARS else FULL


def guide_words(documents: int) -> int | None:
    """About how many words the guide gives each document (STUDY-2026-11 7.1); None for 1 to 3, a short line each."""
    if documents <= BASIC_MAX_DOCUMENTS:
        return None
    return 200 if documents <= 8 else 100 if documents <= 12 else 60


def refuse_over_limit(chosen: dict[str, str], facts: dict[str, SourceFacts], held: dict[str, str]) -> int | None:
    """The document count to refuse, else None. At most MAX_DOCUMENTS, but an agent approved earlier with more (`held`: its sources
    that are still in the workspace) is never forced under 20: it may be edited so long as it does not read more documents than it did
    (Q11: "for new designs only"; STUDY-2026-11 10)."""
    found = count_documents(chosen, facts)
    return found if found > max(MAX_DOCUMENTS, count_documents(held, facts)) else None


def too_many_message(documents: int) -> str:
    return (f'This agent would read {documents} documents (a website counts as one), and an agent reads at most {MAX_DOCUMENTS}. '
            f'Tell the client plainly: split this into two agents, or pick the {MAX_DOCUMENTS} documents that matter most. Nothing was set.')
