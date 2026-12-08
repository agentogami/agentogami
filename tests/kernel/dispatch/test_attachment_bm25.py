"""04.39: inherited reference search guarantees and passage adaptation."""

import json

import pytest

from agentogami.kernel.dispatch import bm25


def test_attachment_bm25_normalization_scoring_and_stable_ties():
    index = bm25.build_bm25_index([
        bm25.BM25Document("b", "كيان ۱۲۳ safety"),
        bm25.BM25Document("a", "کیان 123 safety"),
        bm25.BM25Document("c", "unrelated text"),
    ])
    assert bm25.tokenize_search_text("كيان\u200c۱۲۳ ＳＡＦＥＴＹ") == ("کیان", "123", "safety")
    hits = index.search("کیان ١٢٣")
    assert [hit.document_id for hit in hits] == ["a", "b"]
    assert hits[0].score == hits[1].score > 0
    assert index.search("کیان کیان") == index.search("کیان")
    assert index.search("  !!! ") == []
    assert index.search("safety", top_k=0) == []
    assert bm25.build_bm25_index([]).search("safety") == []


def test_attachment_bm25_versioned_roundtrip_and_corrupt_array_refusal():
    index = bm25.build_bm25_index([
        bm25.BM25Document("c0", "درود safety", {"start_char": 0, "end_char": 10})
    ])
    raw = index.dumps()
    assert bm25.BM25Index.loads(raw).dumps() == raw
    assert bm25.BM25Index.loads(raw).search("درود") == index.search("درود")
    assert "درود".encode() in raw
    payload = json.loads(raw)
    payload["version"] = 2
    with pytest.raises(ValueError, match="Unsupported BM25 index version"):
        bm25.BM25Index.loads(json.dumps(payload))
    payload["version"] = 1
    payload["document_lengths"] = []
    with pytest.raises(ValueError, match="different lengths"):
        bm25.BM25Index.loads(json.dumps(payload))


def test_attachment_bm25_chunks_preserve_offsets_and_overlap():
    text = "A" * 1190 + " boundary needle " + "B" * 1400
    chunks = bm25.chunk_text(text)
    assert [start for start, _ in chunks] == [0, 1050, 2100]
    for start, piece in chunks:
        assert piece == text[start : start + 1200]
    assert chunks[0][1][-150:] == chunks[1][1][:150]
    assert "boundary needle" in chunks[1][1]
    assert bm25.chunk_text("") == []
    assert bm25.chunk_text(" " * 1300) == []


def test_attachment_bm25_multiple_questions_deduplicate_by_best_offset():
    index = bm25.build_bm25_index([
        bm25.BM25Document("z", "alpha beta", {"start_char": 20, "end_char": 30}),
        bm25.BM25Document("a", "alpha beta", {"start_char": 0, "end_char": 10}),
        bm25.BM25Document("x", "gamma", {"start_char": 40, "end_char": 45}),
    ])
    hits = bm25.ranked_passages(index, ["alpha", "beta", " "])
    assert [hit.metadata["start_char"] for hit in hits] == [0, 20]
    assert len(hits) == 2
    assert bm25.ranked_passages(index, ["missing"]) == []
    assert bm25.ranked_passages(index, []) == []
