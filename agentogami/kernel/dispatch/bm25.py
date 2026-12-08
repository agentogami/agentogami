
"""Small, versioned BM25 index used by stored attachment retrieval.

This deliberately has no external search-service dependency.  Sidecar indexes
remain portable JSON bytes and can be rebuilt from the authoritative page
sidecar whenever the normalization contract changes.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

BM25_INDEX_VERSION = 1
_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
_CHAR_TRANSLATION = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ؤ": "و",
        "ة": "ه",
        "ۀ": "ه",
        "\u200c": " ",
        "\u200d": " ",
        "۰": "0",
        "۱": "1",
        "۲": "2",
        "۳": "3",
        "۴": "4",
        "۵": "5",
        "۶": "6",
        "۷": "7",
        "۸": "8",
        "۹": "9",
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
    }
)


def normalize_search_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = normalized.translate(_CHAR_TRANSLATION).casefold()
    return " ".join(normalized.split())


def tokenize_search_text(text: str) -> tuple[str, ...]:
    return tuple(_TOKEN_RE.findall(normalize_search_text(text)))


@dataclass(frozen=True, slots=True)
class BM25Document:
    document_id: str
    text: str
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class BM25Hit:
    document_id: str
    score: float
    text: str
    metadata: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class BM25Index:
    documents: tuple[BM25Document, ...]
    term_frequencies: tuple[dict[str, int], ...]
    document_lengths: tuple[int, ...]
    document_frequencies: dict[str, int]
    average_document_length: float
    version: int = BM25_INDEX_VERSION
    k1: float = 1.5
    b: float = 0.75

    @classmethod
    def build(
        cls,
        documents: Sequence[BM25Document],
        *,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> "BM25Index":
        docs = tuple(documents)
        frequencies: list[dict[str, int]] = []
        lengths: list[int] = []
        document_frequencies: Counter[str] = Counter()
        for document in docs:
            terms = tokenize_search_text(document.text)
            term_counts = Counter(terms)
            frequencies.append(dict(term_counts))
            lengths.append(len(terms))
            document_frequencies.update(term_counts.keys())
        average = (sum(lengths) / len(lengths)) if lengths else 0.0
        return cls(
            documents=docs,
            term_frequencies=tuple(frequencies),
            document_lengths=tuple(lengths),
            document_frequencies=dict(document_frequencies),
            average_document_length=average,
            k1=float(k1),
            b=float(b),
        )

    def search(self, query: str, *, top_k: int = 5) -> list[BM25Hit]:
        query_terms = tuple(dict.fromkeys(tokenize_search_text(query)))
        if not query_terms or not self.documents:
            return []

        total_documents = len(self.documents)
        average_length = self.average_document_length or 1.0
        scored: list[BM25Hit] = []
        for index, document in enumerate(self.documents):
            document_length = self.document_lengths[index]
            frequencies = self.term_frequencies[index]
            score = 0.0
            for term in query_terms:
                term_frequency = frequencies.get(term, 0)
                if term_frequency <= 0:
                    continue
                containing_documents = self.document_frequencies.get(term, 0)
                inverse_document_frequency = math.log(
                    1
                    + (
                        total_documents
                        - containing_documents
                        + 0.5
                    )
                    / (containing_documents + 0.5)
                )
                denominator = term_frequency + self.k1 * (
                    1 - self.b + self.b * document_length / average_length
                )
                score += inverse_document_frequency * (
                    term_frequency * (self.k1 + 1)
                ) / denominator
            if score > 0:
                scored.append(
                    BM25Hit(
                        document_id=document.document_id,
                        score=score,
                        text=document.text,
                        metadata=document.metadata,
                    )
                )
        scored.sort(key=lambda hit: (-hit.score, hit.document_id))
        return scored[: max(0, int(top_k))]

    def dumps(self) -> bytes:
        payload = {
            "version": self.version,
            "k1": self.k1,
            "b": self.b,
            "documents": [
                {
                    "document_id": document.document_id,
                    "text": document.text,
                    "metadata": document.metadata,
                }
                for document in self.documents
            ],
            "term_frequencies": list(self.term_frequencies),
            "document_lengths": list(self.document_lengths),
            "document_frequencies": self.document_frequencies,
            "average_document_length": self.average_document_length,
        }
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def loads(cls, raw: bytes | str) -> "BM25Index":
        payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        version = int(payload.get("version", 0))
        if version != BM25_INDEX_VERSION:
            raise ValueError(
                f"Unsupported BM25 index version {version}; expected {BM25_INDEX_VERSION}"
            )
        documents = tuple(
            BM25Document(
                document_id=str(item["document_id"]),
                text=str(item["text"]),
                metadata=item.get("metadata"),
            )
            for item in payload["documents"]
        )
        frequencies = tuple(
            {str(term): int(count) for term, count in item.items()}
            for item in payload["term_frequencies"]
        )
        lengths = tuple(int(value) for value in payload["document_lengths"])
        if len(documents) != len(frequencies) or len(documents) != len(lengths):
            raise ValueError("Corrupt BM25 index: document arrays have different lengths")
        return cls(
            documents=documents,
            term_frequencies=frequencies,
            document_lengths=lengths,
            document_frequencies={
                str(term): int(count)
                for term, count in payload["document_frequencies"].items()
            },
            average_document_length=float(payload["average_document_length"]),
            version=version,
            k1=float(payload.get("k1", 1.5)),
            b=float(payload.get("b", 0.75)),
        )


def build_bm25_index(
    documents: Iterable[BM25Document],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> BM25Index:
    return BM25Index.build(tuple(documents), k1=k1, b=b)


_CHUNK_CHARS = 1200
_CHUNK_OVERLAP_CHARS = 150



def chunk_text(text: str) -> list[tuple[int, str]]:
    """Split into overlapping chunks, returning ``(start_char, text)`` pairs.

    Overlap keeps a sentence that straddles a boundary findable from either
    side. Offsets are absolute in the stored text so a passage can always be
    located in the original.
    """
    body = text or ""
    if not body:
        return []
    stride = max(1, _CHUNK_CHARS - _CHUNK_OVERLAP_CHARS)
    chunks: list[tuple[int, str]] = []
    start = 0
    while start < len(body):
        piece = body[start : start + _CHUNK_CHARS]
        if piece.strip():
            chunks.append((start, piece))
        if start + _CHUNK_CHARS >= len(body):
            break
        start += stride
    return chunks



def ranked_passages(
    index: BM25Index, questions: Sequence[str], *, top_k_per_query: int = 5
) -> list[BM25Hit]:
    """Keep the best hit per stored offset across questions, in stable order.

    The caller owns authorization, bounded question validation, sidecar reads,
    and final response framing. This helper never reads artifacts or truncates
    their contents. Use the versioned index built once during conversion.
    """
    scored: dict[int, BM25Hit] = {}
    for query in questions:
        cleaned = " ".join((query or "").split())[:500]
        if not cleaned:
            continue
        for hit in index.search(cleaned, top_k=top_k_per_query):
            meta = hit.metadata or {}
            try:
                start = int(meta.get("start_char") or 0)
                int(meta.get("end_char") or 0)
            except (TypeError, ValueError):
                continue
            previous = scored.get(start)
            if previous is None or hit.score > previous.score:
                scored[start] = hit
    return sorted(scored.values(), key=lambda hit: (-hit.score, int((hit.metadata or {}).get("start_char") or 0)))
