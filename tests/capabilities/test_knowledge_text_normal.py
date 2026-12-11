"""Persian search parity: the knowledge text normaliser, its use in chunking, and a stored-vs-query match (offline)."""
from __future__ import annotations

import pytest

from agentogami.capabilities.knowledge.ingest import chunk_document
from agentogami.capabilities.knowledge.text_normal import normalize_knowledge_text as norm
from agentogami.kernel.state.migrate import upgrade
from agentogami.contracts import TenantScope
from agentogami.testing.db import isolated_schema, run_async

IRRIGATION = "\u0622\u0628\u06cc\u0627\u0631\u06cc"                           # آبیاری, Persian letters
IRRIGATION_ARABIC = "\u0622\u0628\u0640\u0640\u064a\u0640\u0640\u0627\u0631\u064a"   # آبــيــاري: tatweel and Arabic yeh
TECHNOLOGY_FORMS = "\ufed3\ufee8\ufe8e\u0648\u0631\u064a \ufee7\ufe8e\ufee7\ufeee"     # presentation forms, as pypdf returns them
TECHNOLOGY = "\u0641\u0646\u0627\u0648\u0631\u06cc \u0646\u0627\u0646\u0648"          # فناوری نانو


def test_presentation_forms_fold_to_plain_persian_letters():
    assert norm(TECHNOLOGY_FORMS) == TECHNOLOGY
    assert not any("\ufb50" <= c <= "\ufdff" or "\ufe70" <= c <= "\ufeff" for c in norm(TECHNOLOGY_FORMS))


def test_arabic_yeh_kaf_and_alef_maksura_become_persian_letters():
    assert norm("\u064a\u0643") == "\u06cc\u06a9"
    assert norm("\u0649") == "\u06cc"
    assert norm("\u06cc\u06a9") == "\u06cc\u06a9"   # already Persian: unchanged


def test_tatweel_is_removed_and_the_word_matches_its_plain_spelling():
    assert norm(IRRIGATION_ARABIC) == IRRIGATION
    assert "\u0640" not in norm("a\u0640b")


def test_zwnj_is_kept_because_persian_spelling_needs_it():
    word = "\u0645\u06cc\u200c\u0631\u0648\u0645"   # می‌روم
    assert norm(word) == word
    assert norm(word.replace("\u06cc", "\u064a")) == word


def test_runs_of_spaces_collapse_but_newlines_and_indentation_stay():
    assert norm("a    b") == "a b"
    assert norm("a\n\n  b\t c") == "a\n\n  b\t c"
    assert norm("    indented  code") == "    indented code"


def test_english_digits_and_mixed_text_are_unchanged_or_only_the_persian_part_moves():
    english = "Annual report 2024: revenue grew 12.5% (see Table 3, p. 7)."
    assert norm(english) == english
    assert norm("\u06f1\u06f2\u06f3 \u0661\u0662\u0663 123") == "\u06f1\u06f2\u06f3 \u0661\u0662\u0663 123"   # digits keep their script
    assert norm("The " + IRRIGATION_ARABIC + " plan for 2024") == "The " + IRRIGATION + " plan for 2024"


@pytest.mark.parametrize("text", [
    "https://client.test/a/b?x=1&y=%D8%A2#frag", "http://127.0.0.1:8080/path_(1)/file.pdf", "user@example.com",
    "C:\\dir\\file.txt", "snake_case.func(arg=1)", "https://example.com/\u0622\u0628\u06cc\u0627\u0631\u06cc",
])
def test_attack_latin_digits_and_urls_never_change_so_citations_stay_exact(text):
    assert norm(text) == text
    assert norm("see " + text + "  now") == "see " + text + " now"   # only the space run moves


def test_attack_every_ascii_character_is_untouched_except_a_run_of_spaces():
    ascii_text = "".join(chr(i) for i in range(32, 127) if chr(i) != " ")
    assert norm(ascii_text) == ascii_text


def test_normalising_twice_is_the_same_as_once():
    for text in (TECHNOLOGY_FORMS, IRRIGATION_ARABIC, "a  b \u0643\u0640 \ufb2a"):
        assert norm(norm(text)) == norm(text)


def test_a_line_of_short_fragments_is_not_joined():
    # not done on purpose (module docstring): "\u0648" (and) alone on a line is a real word
    assert norm("\u062a\u062d\u0635\n\u0648\n\u062f\u0631") == "\u062a\u062d\u0635\n\u0648\n\u062f\u0631"


def test_non_text_is_refused():
    with pytest.raises(TypeError):
        norm(b"bytes")


def test_chunks_hold_the_normalised_text_and_title_but_urls_in_them_stay():
    chunks = chunk_document("\u0643\u062a\u0627\u0628\u0640", f"{TECHNOLOGY_FORMS} {IRRIGATION_ARABIC}\nhttps://client.test/a?b=1")
    assert len(chunks) == 1
    assert chunks[0].startswith("\u06a9\u062a\u0627\u0628\nChunk 1 of 1")
    assert f"{TECHNOLOGY} {IRRIGATION}" in chunks[0] and "https://client.test/a?b=1" in chunks[0]
    assert "\u0640" not in chunks[0] and "\u064a" not in chunks[0]


def test_text_that_is_only_tatweel_is_refused_as_empty():
    with pytest.raises(ValueError):
        chunk_document("t", "\u0640\u0640\n \u0640")


def offline_vector(values):
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    return EmbeddingVector("offline-embedding", 768, tuple(values) + (0.,) * (768 - len(values)))


@pytest.mark.postgres
def test_a_pdf_written_with_arabic_forms_is_found_by_a_query_in_plain_persian_and_the_reverse(pg_schema):
    """Vectors are orthogonal to every query (cosine 0, under the floor), so only the text side can find a chunk."""
    from agentogami.capabilities.retrieval.pgvector import KnowledgeChunk, KnowledgeStore, PgvectorRetriever

    class Embedder:
        async def embed(self, texts):
            return tuple(offline_vector((1., 0., 0.)) for _ in texts)

    pdf_text = f"{IRRIGATION_ARABIC}\n{TECHNOLOGY_FORMS}\nplain english line"
    stored = chunk_document("report.pdf", pdf_text)
    raw = [f"report.pdf\nChunk 1 of 1\n\n{pdf_text}"]

    async def scenario():
        with isolated_schema(pg_schema.url) as schema:
            engine = schema.engine()
            try:
                store = KnowledgeStore(engine)
                await upgrade(engine, contract=True)
                scope = TenantScope(client_id="client", tenant_id="tenant")
                for name, texts in (("normalised", stored), ("raw", raw)):
                    await store.create_index(name, scope=scope, model_id="offline-embedding", dimensions=768)
                    await store.replace_source(name, "doc", scope=scope, kind="document", source="report.pdf",
                        content_sha256="1" * 64, chunks=[KnowledgeChunk(f"{name}-{n}", text, offline_vector((0., 1., 0.)))
                                                           for n, text in enumerate(texts)])
                found = PgvectorRetriever(store, index="normalised", embedder=Embedder(), floor=.1)
                for query in (IRRIGATION, "\u0641\u0646\u0627\u0648\u0631\u06cc", TECHNOLOGY, IRRIGATION_ARABIC, TECHNOLOGY_FORMS):
                    hits = await found.search(query, scope=scope, top_k=3)
                    assert [hit.id for hit in hits] == ["normalised-0"], query
                # attack: without the normaliser the same plain-Persian query finds nothing (the premise of this fix)
                missed = PgvectorRetriever(store, index="raw", embedder=Embedder(), floor=.1)
                assert await missed.search(IRRIGATION, scope=scope, top_k=3) == []
                # a Latin query still matches exactly as before
                assert [h.id for h in await found.search("english", scope=scope, top_k=3)] == ["normalised-0"]
            finally:
                await engine.dispose()

    run_async(scenario())


def test_a_pdf_whose_word_spaces_come_back_as_nul_is_read_but_other_control_bytes_still_refuse(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from agentogami.capabilities.knowledge import ingest

    async def fake(raw, filename):
        return SimpleNamespace(text=raw.decode("utf-8"))

    monkeypatch.setattr(ingest, "convert_attachment", fake)
    assert asyncio.run(ingest.extract_document("a\0b\nc".encode(), "x.pdf")) == "a b\nc"
    with pytest.raises(ValueError, match="binary"):
        asyncio.run(ingest.extract_document("a\x01b".encode(), "x.pdf"))
    with pytest.raises(ValueError, match="binary"):
        asyncio.run(ingest.extract_document("a\0b".encode(), "x.txt"))        # a text file with NUL is refused before conversion
    with pytest.raises(ValueError, match="binary"):
        asyncio.run(ingest.extract_document("a\0b".encode(), "x.docx"))       # NUL is a space only for the PDF reader


def test_world_retriever_embeds_and_searches_the_normalised_query():
    """Removing the normalisation in WorldRetriever.search fails this: the embedder and the backend must see the same plain text."""
    import asyncio
    from contextlib import asynccontextmanager
    from agentogami.adapters.test_world.knowledge import WorldRetriever

    seen = {"embedded": [], "searched": []}

    class Embedder:
        async def embed(self, texts):
            seen["embedded"].append(list(texts))
            return ("vector",)

    class Backend:
        async def search(self, query, *, scope, top_k):
            seen["searched"].append(query)
            assert await self.embedder.embed([query]) == ("vector",)   # the pinned handle answers only the normalised query
            return []

    @asynccontextmanager
    async def access(index, scope, embedder, floor, keyword):
        backend = Backend()
        backend.embedder = embedder
        yield backend

    asyncio.run(WorldRetriever(access, index="manuals", embedder=Embedder()).search(
        IRRIGATION_ARABIC + " " + TECHNOLOGY_FORMS, scope=None, top_k=1))
    assert seen["embedded"] == [[IRRIGATION + " " + TECHNOLOGY]]
    assert seen["searched"] == [IRRIGATION + " " + TECHNOLOGY]


def test_nul_is_a_word_gap_below_thirty_percent_and_binary_above_it(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from agentogami.capabilities.knowledge import ingest

    async def fake(raw, filename):
        return SimpleNamespace(text=raw.decode("utf-8"))

    monkeypatch.setattr(ingest, "convert_attachment", fake)
    real = "\0".join(["\u0633\u0644\u0627\u0645"] * 20)         # about 20% NUL, as a real Persian PDF
    assert "\0" not in asyncio.run(ingest.extract_document(real.encode(), "x.pdf"))
    assert ingest.MAX_NUL_RATIO == 0.30
    just_under = "\0" * 29 + "a" * 71
    just_over = "\0" * 31 + "a" * 69
    assert asyncio.run(ingest.extract_document(just_under.encode(), "x.pdf")).count(" ") == 29
    with pytest.raises(ValueError, match="binary"):
        asyncio.run(ingest.extract_document(just_over.encode(), "x.pdf"))
    with pytest.raises(ValueError, match="binary"):
        asyncio.run(ingest.extract_document(("\0" * 500).encode(), "x.pdf"))


def test_extract_document_with_the_stored_text_does_not_convert_and_still_checks_it(monkeypatch):
    import asyncio
    from agentogami.capabilities.knowledge import ingest

    async def refuse(raw, filename):
        raise AssertionError("converted again")

    monkeypatch.setattr(ingest, "convert_attachment", refuse)
    assert asyncio.run(ingest.extract_document(b"%PDF raw", "x.pdf", "stored\0text")) == "stored text"
    with pytest.raises(ValueError, match="binary"):
        asyncio.run(ingest.extract_document(b"%PDF raw", "x.pdf", "stored\x01text"))


def test_the_knowledge_write_tools_are_bounded_beyond_the_converter_and_the_default():
    from agentogami.capabilities.knowledge.adapter import INGEST_TIMEOUT_S, REMOVAL_TIMEOUT_S, REMOVAL_WAIT_S, make_knowledge_tools
    from agentogami.kernel.dispatch.attachment_conversion import _EXTRACTION_TIMEOUT_SECONDS
    specs = {spec.name: spec for binding in make_knowledge_tools(None, None).toolsets for spec in binding.specs}
    # a converter slot wait plus a conversion (each up to the converter timeout), plus two minutes for the embedding requests
    assert INGEST_TIMEOUT_S == 600.0 and INGEST_TIMEOUT_S >= 2 * _EXTRACTION_TIMEOUT_SECONDS + 120
    for name in ("ingest_pages", "ingest_document"):
        assert specs[name].timeout_s == INGEST_TIMEOUT_S
    # a removal may wait for a running self-test first (REFERENCE-PARAMETERS "A removal while a self-test runs"), then deletes
    assert specs["remove_source"].timeout_s == REMOVAL_TIMEOUT_S == REMOVAL_WAIT_S + 60.0
    assert specs["propose_pages"].timeout_s == 30.0   # the short tool keeps the default
