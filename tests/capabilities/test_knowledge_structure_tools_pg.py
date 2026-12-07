"""R5 (STUDY-2026-11 5, 9, 12; agentic-rag spec AR.5; design 5/I3, 8.1, 10.2/I4): the structure tools over the real store.

Real Postgres (the `postgres` mark, `pg_schema`, `run_async`), synthetic offline embeddings. What is proved, attacks first:

- another tenant's source, another workspace's source, a source of the agent's workspace that is not on its list, and an unknown
  one are ONE answer, for every method; a foreign source can neither make a name ambiguous nor change a count;
- `find_mentions` is literal (regex-shaped text and a catastrophic-backtracking pattern stay text), counts a place in two overlapping
  chunks once, never counts a header, labels a legacy source approximate, folds Persian and case on both sides, and stops at its budget
  with a note;
- a call outside dispatch reads nothing; the wrapper only gives the new methods to the knowledge tools;
- search v2 narrows, counts per source and says where each passage sits; cards, outlines and the test world's copy serve the same data.
"""
from __future__ import annotations

import time
from html import escape
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from agentogami.capabilities.knowledge import structured_read
from agentogami.capabilities.knowledge.ingest import chunk_document, structured_document
from agentogami.capabilities.knowledge.lexical import fold_literal
from agentogami.capabilities.knowledge.store import (KEYWORD_BM25, KnowledgeChunk, KnowledgeStore, PgvectorRetriever, Readable,
                                                   chunk_rows)
from agentogami.capabilities.retrieval import tools as tools_module
from agentogami.capabilities.retrieval.adapter import make_retrieval_tools
from agentogami.capabilities.retrieval.descriptor import _validate_retriever, _with_sources
from agentogami.capabilities.retrieval.structure import Outline, SearchIn, Unreadable, check_structured
from agentogami.contracts import TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import isolated_schema, run_async

pytestmark = pytest.mark.postgres

OWN = TenantScope(client_id="client", tenant_id="tenant")
FOREIGN = TenantScope(client_id="client", tenant_id="foreign")
ALIGNED = (1., 0., 0.)

# source ids are hex like the real ones; the first 12 characters are the ref
ALPHA, BETA, UNLISTED, OTHER_WORKSPACE, FOREIGN_TENANT = (c * 12 + "0001" for c in "abcde")
UNKNOWN = "f" * 16

INTRO = "# Intro\nAlpha report introduces the needle topic.\n"
METHODS = "## Methods\n" + "\n".join(f"row {i:03d}: the needle appears in this line of the methods" for i in range(120))
RESULTS = "# Results\nThe needle result, GPT-4 and a Persian فناوریهای نوین in 2030.\n"
LEGACY_TEXT = "\n".join(f"row {i:03d}: the needle appears" for i in range(120))


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


def vector(values=ALIGNED, size=768):
    return EmbeddingVector("offline", size, tuple(values) + (0.,) * (size - len(values)))


class Embedder:
    async def embed(self, texts):
        return (vector(),)


def run(engine_fixture, scenario):
    async def go():
        engine = engine_fixture.engine()
        try:
            await scenario(engine)
        finally:
            await engine.dispose()
    run_async(go())


async def put_structured(store, source_id, name, pages, *, scope=OWN, workspace="w1", kind="md", anatomy=None):
    document = structured_document(name, pages, kind=kind)
    assert document is not None
    chunks = [KnowledgeChunk(f"{source_id}-{n}", c.text, vector(), None, c.section_id, c.start_char, c.end_char, c.page_from, c.page_to)
              for n, c in enumerate(document.chunks, 1)]
    await store.replace_source("manuals", source_id, scope=scope, kind="document", source=name, content_sha256="1" * 64,
                               chunks=chunks, workspace_id=workspace, anatomy=document.anatomy if anatomy is None else anatomy)
    return document


async def put_legacy(store, source_id, name, text, *, scope=OWN, workspace="w1"):
    chunks = [KnowledgeChunk(f"{source_id}-{n}", body, vector()) for n, body in enumerate(chunk_document(name, text), 1)]
    await store.replace_source("manuals", source_id, scope=scope, kind="document", source=name, content_sha256="2" * 64,
                               chunks=chunks, workspace_id=workspace)
    return chunks


async def world(engine):
    """Alpha (structured) and Beta (legacy) are on the agent's list; Unlisted is in its workspace, not on its list; one source is in
    another workspace and one in another tenant. The foreign tenant's is also called 'Alpha report'."""
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    for scope in (OWN, FOREIGN):
        await store.create_index("manuals", scope=scope, model_id="offline", dimensions=768)
    await put_structured(store, ALPHA, "Alpha report", [INTRO, METHODS, RESULTS])
    await put_legacy(store, BETA, "Beta legacy", LEGACY_TEXT)
    await put_structured(store, UNLISTED, "Unlisted notes", ["# Notes\nThe needle in the unlisted notes, secret-unlisted.\n"])
    await put_structured(store, OTHER_WORKSPACE, "Other workspace plan", ["# Plan\nThe needle in another workspace, secret-workspace.\n"],
                         workspace="w2")
    await put_structured(store, FOREIGN_TENANT, "Alpha report", ["# Secret\nThe needle of another tenant, secret-tenant.\n"],
                         scope=FOREIGN)
    return store


def agent(store, **kwargs):
    return PgvectorRetriever(store, index="manuals", embedder=Embedder(), readable=Readable("w1", (ALPHA, BETA)), floor=0, **kwargs)


def unreadable(value):
    return Unreadable(unknown=(value,))


# -- foreign, unlisted and unknown ----------------------------------------------------------------------------------------------

def test_every_method_gives_the_same_answer_for_a_foreign_an_unlisted_and_an_unknown_source(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)
        values = [FOREIGN_TENANT, FOREIGN_TENANT[:12], OTHER_WORKSPACE, OTHER_WORKSPACE[:12], "Other workspace plan", UNLISTED,
                  UNLISTED[:12], "Unlisted notes", UNKNOWN, UNKNOWN[:12], "no such document"]
        for value in values:
            assert await retriever.outline(value, scope=OWN, kind="sections", depth=2, offset=0) == Outline(refusal=unreadable(value))
            found = await retriever.search_in("needle", scope=OWN, top_k=5, sources=[value])
            assert found == SearchIn(refusal=unreadable(value)), value
            result = await retriever.mentions("needle", scope=OWN, sources=[value], offset=0, limit=20)
            assert result.refusal == unreadable(value) and result.counts == () and result.locations == () and result.total == 0
        # none of the three leaves a trace in what IS readable
        cards = (await retriever.catalog(scope=OWN, offset=0)).cards
        assert sorted(c.name for c in cards) == ["Alpha report", "Beta legacy"]
        everything = await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=100)
        assert {c.name for c in everything.counts} == {"Alpha report", "Beta legacy"}
        assert all("secret" not in m.snippet for m in everything.locations)
        searched = await retriever.search_in("needle secret", scope=OWN, top_k=25, sources=None)
        assert all("secret" not in p.passage.text for p in searched.passages)
        assert {h.name for h in searched.hits} <= {"Alpha report", "Beta legacy"}
    run(knowledge_schema, scenario)


def test_a_foreign_source_cannot_make_a_name_ambiguous_or_change_a_count(knowledge_schema):
    """The other tenant's source is also called 'Alpha report' and its id shares a prefix with Alpha's: that must change nothing."""
    async def scenario(engine):
        store = await world(engine)
        before = await agent(store).mentions("needle", scope=OWN, sources=["Alpha report"], offset=0, limit=100)
        assert before.refusal is None and [c.count for c in before.counts] == [122]     # 1 + 120 + 1 body lines, never the foreign one
        twin = "a" * 12 + "ffff"                              # shares Alpha's ref: a prefix that is ambiguous only if foreign counts
        await put_structured(store, twin, "Alpha twin", ["# Twin\nneedle needle needle\n"], scope=FOREIGN, workspace="w1")
        await put_structured(store, "a" * 12 + "eeee", "Alpha twin", ["# Twin\nneedle needle needle\n"], workspace="w2")
        after = await agent(store).mentions("needle", scope=OWN, sources=["a" * 12], offset=0, limit=100)
        assert after.refusal is None and [c.count for c in after.counts] == [122] and after.counts[0].ref == ALPHA[:12]
        for call in (await agent(store).outline("a" * 12, scope=OWN, kind="sections", depth=2, offset=0),):
            assert call.refusal is None and call.name == "Alpha report"
    run(knowledge_schema, scenario)


def test_two_readable_sources_sharing_a_ref_or_a_name_are_refused_with_their_full_ids(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        await put_structured(store, "a" * 12 + "0002", "Alpha report", ["# Second\nneedle\n"])
        retriever = PgvectorRetriever(store, index="manuals", embedder=Embedder(), floor=0,
                                      readable=Readable("w1", (ALPHA, "a" * 12 + "0002", BETA)))
        for value in ("a" * 12, "Alpha report"):
            refused = await retriever.mentions("needle", scope=OWN, sources=[value], offset=0, limit=5)
            [(asked, candidates)] = refused.refusal.ambiguous
            assert asked == value and sorted(c.source_id for c in candidates) == [ALPHA, "a" * 12 + "0002"]
            assert refused.counts == () and refused.unscanned == 0
        outline = await retriever.outline("a" * 12, scope=OWN, kind="sections", depth=2, offset=0)
        assert outline.refusal is not None and len(outline.refusal.ambiguous[0][1]) == 2
        assert (await retriever.outline(ALPHA, scope=OWN, kind="sections", depth=2, offset=0)).refusal is None
    run(knowledge_schema, scenario)


def test_a_foreign_passage_id_is_not_found_through_the_fetch_tool(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)
        for chunk_id in (f"{FOREIGN_TENANT}-1", f"{OTHER_WORKSPACE}-1", f"{UNLISTED}-1", "no-such-chunk"):
            assert await retriever.fetch(chunk_id, scope=OWN) is None, chunk_id
        assert await retriever.fetch(f"{ALPHA}-1", scope=OWN) is not None
    run(knowledge_schema, scenario)


# -- find_mentions --------------------------------------------------------------------------------------------------------------

def test_an_overlap_is_counted_once_a_header_never_and_a_legacy_source_is_approximate(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)
        result = await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=100)
        by_name = {c.name: c for c in result.counts}
        alpha, beta = by_name["Alpha report"], by_name["Beta legacy"]
        assert alpha.count == 1 + 120 + 1 and alpha.approximate is False, "every line once, though the chunks overlap"
        assert beta.approximate is True and beta.count >= 120, "a legacy source cannot tell its overlap from new text"
        # the naive count over chunk bodies is larger: the test would not notice a missing dedupe otherwise
        async with engine.connect() as conn:
            from sqlalchemy import select
            rows = (await conn.execute(select(chunk_rows.c.text, chunk_rows.c.start_char, chunk_rows.c.end_char).where(
                chunk_rows.c.source_id == ALPHA))).all()
        from agentogami.capabilities.knowledge.ingest import chunk_body
        assert sum(fold_literal(chunk_body(t, a, b)).count("needle") for t, a, b in rows) > 122
        # headers: every chunk of Methods carries 'Alpha report › Intro › Methods', no body does
        header = await retriever.mentions("Intro › Methods", scope=OWN, sources=None, offset=0, limit=100)
        assert header.total == 0 and all(c.count == 0 for c in header.counts)
        assert (await retriever.mentions("Beta legacy", scope=OWN, sources=None, offset=0, limit=100)).total == 0
        assert (await retriever.mentions("Chunk 1 of", scope=OWN, sources=None, offset=0, limit=100)).total == 0
        # a title that is also a body line counts that line only: 'Methods' is one heading line and three chunk headers
        methods = await retriever.mentions("methods", scope=OWN, sources=[ALPHA], offset=0, limit=100)
        assert methods.total == 1 + 120, "the heading line and the 120 rows that say 'of the methods'"
    run(knowledge_schema, scenario)


def test_locations_are_paged_complete_and_carry_pages_and_sections(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)
        first = await retriever.mentions("needle", scope=OWN, sources=[ALPHA], offset=0, limit=5)
        second = await retriever.mentions("needle", scope=OWN, sources=[ALPHA], offset=5, limit=5)
        assert first.total == second.total == 122 and [c.count for c in first.counts] == [122] == [c.count for c in second.counts]
        assert len(first.locations) == len(second.locations) == 5
        assert first.locations[0].pages == (1, 1) and "Intro" in first.locations[0].section and first.locations[0].ref == ALPHA[:12]
        assert first.locations[1].pages == (2, 2) and first.locations[1].section.endswith("Methods")
        assert "needle" in first.locations[0].snippet.lower() and len(first.locations[0].snippet) <= 220
        everything = []
        for offset in range(0, 125, 25):
            page = await retriever.mentions("needle", scope=OWN, sources=[ALPHA], offset=offset, limit=25)
            everything += page.locations
        assert len(everything) == 122 and len({(m.chunk_id, m.snippet) for m in everything}) == 122
        assert [m.snippet for m in everything[:3]] != [m.snippet for m in everything[3:6]]
        assert (await retriever.mentions("needle", scope=OWN, sources=[ALPHA], offset=500, limit=25)).locations == ()
    run(knowledge_schema, scenario)


def test_regex_shaped_phrases_are_text_and_a_backtracking_pattern_is_fast(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        trap = "a" * 3000 + "!"
        await put_structured(store, "9" * 12 + "0009", "Patterns", ["# Patterns\nUse (a+)+$ or .* or [ or \\ or a|b here. " + trap + "\n"],
                             workspace="w1")
        retriever = PgvectorRetriever(store, index="manuals", embedder=Embedder(), floor=0,
                                      readable=Readable("w1", ("9" * 12 + "0009",)))
        for phrase, expected in (("(a+)+$", 1), (".*", 1), ("[ or", 1), ("\\ or", 1), ("a|b", 1), ("^$", 0), ("a+", 1), ("(?i)", 0),
                                 ("\\d", 0), ("x*", 0)):
            started = time.perf_counter()
            result = await retriever.mentions(phrase, scope=OWN, sources=None, offset=0, limit=5)
            assert result.total == expected, (phrase, result.total)
            assert time.perf_counter() - started < 5
        # the catastrophic input: a literal search over 3,000 'a' followed by '!' returns at once
        started = time.perf_counter()
        assert (await retriever.mentions("(a+)+$", scope=OWN, sources=None, offset=0, limit=5)).total == 1
        assert (await retriever.mentions("aaaa!", scope=OWN, sources=None, offset=0, limit=5)).total == 1
        assert time.perf_counter() - started < 5
    run(knowledge_schema, scenario)


def test_the_fold_is_the_same_on_both_sides_for_persian_case_digits_and_line_breaks(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)
        for phrase in ("gpt-4", "GPT-4", "فناوری‌های نوین", "فناوريهاي نوين", "فناوریهای نوین", "۲۰۳۰", "٢٠٣٠", "2030", "report\nintroduces"):
            result = await retriever.mentions(phrase, scope=OWN, sources=[ALPHA], offset=0, limit=5)
            assert result.total == 1, phrase
        assert (await retriever.mentions("gpt-5", scope=OWN, sources=[ALPHA], offset=0, limit=5)).total == 0
        match = (await retriever.mentions("فناوری‌های", scope=OWN, sources=[ALPHA], offset=0, limit=5)).locations[0]
        assert "فناوریهای" in match.snippet, "the snippet is the document's own text, not the folded form"
    run(knowledge_schema, scenario)


def test_a_scan_that_runs_out_of_time_says_so_and_keeps_what_it_found(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)
        original = structured_read.scan_batch

        def slow(rows, needle, previous_end):
            time.sleep(.4)
            return original(rows, needle, previous_end)
        monkeypatch.setattr(structured_read, "scan_batch", slow)
        monkeypatch.setattr(structured_read, "MENTION_BATCH", 1)
        monkeypatch.setattr(structured_read, "MENTION_BUDGET_S", .5)
        result = await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=5)
        assert result.stopped_early is True and result.unscanned >= 1
        assert 0 < result.total < 122 + 120, "a partial count, not the whole"
        monkeypatch.setattr(structured_read, "MENTION_BUDGET_S", 0.)
        nothing = await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=5)
        assert nothing.stopped_early and nothing.counts == () and nothing.unscanned == 2
    run(knowledge_schema, scenario)


def test_a_statement_timeout_is_a_stop_not_an_error(knowledge_schema, monkeypatch):
    from sqlalchemy.exc import OperationalError

    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)

        class Canceled(Exception):
            sqlstate = structured_read.QUERY_CANCELED
        calls = {"n": 0}
        from sqlalchemy import event

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def cancel(conn, cursor, statement, parameters, context, executemany):
            if ".position >" in statement and "LIMIT" in statement:      # the scan's keyset statement (the schema name is translated)
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OperationalError(statement, parameters, Canceled())
        result = await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=5)
        assert result.stopped_early is True and result.unscanned >= 1 and calls["n"] == 2
    run(knowledge_schema, scenario)


# -- search v2, cards, outlines -------------------------------------------------------------------------------------------------

def test_search_in_narrows_counts_hits_per_source_and_places_each_passage(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        retriever = agent(store)
        plain = await retriever.search("needle", scope=OWN, top_k=3)
        wide = await retriever.search_in("needle", scope=OWN, top_k=3, sources=None)
        assert [p.passage.id for p in wide.passages] == [p.id for p in plain], "no source filter: the very search"
        assert [p.passage.score for p in wide.passages] == [p.score for p in plain]
        assert sum(h.hits for h in wide.hits) > len(wide.passages), "hit counts are over the fused candidates, before the cut"
        assert {h.name for h in wide.hits} == {"Alpha report", "Beta legacy"}
        only_beta = await retriever.search_in("needle", scope=OWN, top_k=5, sources=["Beta legacy"])
        assert {p.ref for p in only_beta.passages} == {BETA[:12]} and [h.name for h in only_beta.hits] == ["Beta legacy"]
        assert all(p.section is None and p.pages is None for p in only_beta.passages), "a legacy chunk has neither"
        only_alpha = await retriever.search_in("needle", scope=OWN, top_k=25, sources=[ALPHA[:12], "Beta legacy"][:1])
        placed = {p.passage.id: p for p in only_alpha.passages}
        assert placed[f"{ALPHA}-2"].section.endswith("Methods") and placed[f"{ALPHA}-2"].pages == (2, 2)
        assert placed[f"{ALPHA}-1"].section == "Intro" and placed[f"{ALPHA}-1"].pages == (1, 1)
        two = await retriever.search_in("needle", scope=OWN, top_k=5, sources=[ALPHA, BETA])
        assert {p.ref for p in two.passages} <= {ALPHA[:12], BETA[:12]}
        assert (await retriever.search_in("needle", scope=OWN, top_k=5, sources=[])).passages == ()
        with pytest.raises(ValueError):
            await retriever.search_in("needle", scope=OWN, top_k=0, sources=None)
    run(knowledge_schema, scenario)


def test_cards_hold_the_anatomy_and_a_source_without_one_gets_a_minimal_card(knowledge_schema):
    async def scenario(engine):
        store = await world(engine)
        catalog = await agent(store).catalog(scope=OWN, offset=0)
        assert catalog.total == 2 and [c.name for c in catalog.cards] == ["Alpha report", "Beta legacy"]
        alpha, beta = catalog.cards
        assert alpha.ref == ALPHA[:12] and alpha.kind == "document" and alpha.chunks == 7 and alpha.first_chunk_id == f"{ALPHA}-1"
        assert alpha.first_chunk_label == "Alpha report (chunk 1 of 7)"
        assert alpha.anatomy["pages"] == 3 and alpha.anatomy["sections"] == 3 and alpha.anatomy["top"] == ["Intro", "Results"]
        assert alpha.anatomy["tables"] == 0 and isinstance(alpha.anatomy["languages"], dict) and "terms" in alpha.anatomy
        assert beta.anatomy is None and beta.chunks == 3 and beta.first_chunk_id == f"{BETA}-1"
        assert (await agent(store).catalog(scope=OWN, offset=1)).cards == (beta,)
        assert (await agent(store).catalog(scope=OWN, offset=9)).cards == () and (await agent(store).catalog(scope=OWN, offset=9)).total == 2
        # nothing readable: no cards, no statement
        assert (await PgvectorRetriever(store, index="manuals", embedder=Embedder(), readable=Readable("w1", ())).catalog(
            scope=OWN, offset=0)).total == 0
        # the keyword channel is BM25 and a chunk has no terms: the card says so
        async with engine.begin() as conn:
            from sqlalchemy import update
            await conn.execute(update(chunk_rows).where(chunk_rows.c.source_id == BETA).values(lexical=None))
        dense = await agent(store, keyword=KEYWORD_BM25).catalog(scope=OWN, offset=0)
        assert [c.dense_only for c in dense.cards] == [False, True]
        assert [c.dense_only for c in (await agent(store).catalog(scope=OWN, offset=0)).cards] == [False, False]
    run(knowledge_schema, scenario)


def test_outlines_of_every_kind_page_and_a_source_without_structure_says_so(knowledge_schema):
    anatomy = {"version": 1, "method": "toc", "pages": 9,
               "sections": [{"id": f"s{n}", "title": f"Chapter {n}", "number": str(n), "level": 1 + n % 3, "path": f"Chapter {n}",
                             "page_from": n, "page_to": n + 1, "start": n * 10, "end": n * 10 + 10} for n in range(1, 8)],
               "tables": [{"label": "Table 1", "title": "Prices", "page": 3, "section": "s2"}],
               "figures": [{"label": "Figure 2", "title": "Map", "page": 5, "section": "s4"}], "appendices": []}

    async def scenario(engine):
        store = await world(engine)
        await put_structured(store, "7" * 12 + "0007", "Handbook", ["# H\ntext\n"], anatomy=anatomy)
        retriever = PgvectorRetriever(store, index="manuals", embedder=Embedder(), floor=0,
                                      readable=Readable("w1", ("7" * 12 + "0007", BETA)))
        top = await retriever.outline("Handbook", scope=OWN, kind="sections", depth=1, offset=0)
        assert top.structured and [e.title for e in top.entries] == ["Chapter 3", "Chapter 6"] and top.total == 2
        deep = await retriever.outline("7" * 12, scope=OWN, kind="sections", depth=3, offset=0)
        assert deep.total == 7 and deep.entries[0].number == "1"
        assert (deep.entries[0].page_from, deep.entries[0].page_to, deep.entries[0].section_id) == (1, 2, "s1")
        assert [e.title for e in (await retriever.outline("Handbook", scope=OWN, kind="sections", depth=3, offset=5)).entries] == [
            "Chapter 6", "Chapter 7"]
        tables = await retriever.outline("Handbook", scope=OWN, kind="tables", depth=2, offset=0)
        assert [(e.number, e.title, e.page_from, e.section_id) for e in tables.entries] == [("Table 1", "Prices", 3, "s2")]
        assert (await retriever.outline("Handbook", scope=OWN, kind="figures", depth=2, offset=0)).entries[0].number == "Figure 2"
        empty = await retriever.outline("Handbook", scope=OWN, kind="appendices", depth=2, offset=0)
        assert empty.structured and empty.total == 0 and empty.entries == ()
        assert tables.first_chunk_label == "Handbook (chunk 1 of 1)" and tables.ref == "7" * 12
        legacy = await retriever.outline("Beta legacy", scope=OWN, kind="sections", depth=2, offset=0)
        assert legacy.structured is False and legacy.entries == () and legacy.refusal is None
        with pytest.raises(ValueError):
            await retriever.outline("Handbook", scope=OWN, kind="chapters", depth=2, offset=0)
        with pytest.raises(ValueError):
            await retriever.outline("Handbook", scope=OWN, kind="sections", depth=9, offset=0)
    run(knowledge_schema, scenario)


# -- the host: outside dispatch, the list, the world ------------------------------------------------------------------------------

def test_the_workspace_retriever_reads_nothing_outside_dispatch_and_for_any_other_tool(knowledge_schema, monkeypatch):
    from agentogami.hosts import knowledge_scope

    async def scenario(engine):
        store = await world(engine)
        listed = knowledge_scope.WorkspaceRetriever(engine, index="manuals", embedder=Embedder(), audience="customer", floor=0,
                                                    listed=(ALPHA, BETA))
        assert check_structured(listed) is True
        _validate_retriever(listed)
        _validate_retriever(_with_sources(listed, (ALPHA,)))

        async def workspace(connection, scope, run_id):
            return True, "w1"
        monkeypatch.setattr(knowledge_scope, "run_workspace", workspace)

        async def everything(retriever):
            return (await retriever.catalog(scope=OWN, offset=0), await retriever.outline(ALPHA, scope=OWN, kind="sections", depth=2, offset=0),
                    await retriever.search_in("needle", scope=OWN, top_k=3, sources=[ALPHA]),
                    await retriever.search_in("needle", scope=OWN, top_k=3, sources=None),
                    await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=5),
                    await retriever.mentions("needle", scope=OWN, sources=[ALPHA], offset=0, limit=5))

        for action in (None, SimpleNamespace(prepared=SimpleNamespace(tool="run_sql", call_key=("run-1",))),
                       SimpleNamespace(prepared=SimpleNamespace(tool="ask_critic", call_key=("run-1",)))):
            monkeypatch.setattr(knowledge_scope, "authorized_action", lambda action=action: action)
            catalog, outline, narrowed, wide, anywhere, named = await everything(listed)
            assert catalog.cards == () and catalog.total == 0
            assert outline.refusal == unreadable(ALPHA) and narrowed == SearchIn(refusal=unreadable(ALPHA))
            assert wide == SearchIn() and anywhere.total == 0 and anywhere.locations == () and anywhere.refusal is None
            assert named.refusal == unreadable(ALPHA)
        # a knowledge tool in dispatch reads, inside the list: the unlisted source is not there, narrowing intersects the list
        for tool in ("find_mentions", "list_knowledge", "get_outline", "search_knowledge", "fetch_passage"):
            monkeypatch.setattr(knowledge_scope, "authorized_action",
                                lambda tool=tool: SimpleNamespace(prepared=SimpleNamespace(tool=tool, call_key=("run-1",))))
            catalog, *_ = await everything(listed)
            assert [c.name for c in catalog.cards] == ["Alpha report", "Beta legacy"], tool
            narrowed = listed.with_sources((ALPHA,))
            assert [c.name for c in (await narrowed.catalog(scope=OWN, offset=0)).cards] == ["Alpha report"]
            assert (await narrowed.outline("Beta legacy", scope=OWN, kind="sections", depth=2, offset=0)).refusal == unreadable("Beta legacy")
            assert (await narrowed.mentions("needle", scope=OWN, sources=[UNLISTED], offset=0, limit=5)).refusal == unreadable(UNLISTED)
        # a customer-facing agent with no list reads nothing; an internal one reads its whole workspace
        customer = knowledge_scope.WorkspaceRetriever(engine, index="manuals", embedder=Embedder(), audience="customer", floor=0)
        assert (await customer.catalog(scope=OWN, offset=0)).cards == ()
        assert (await customer.mentions("needle", scope=OWN, sources=[ALPHA], offset=0, limit=5)).refusal == unreadable(ALPHA)
        internal = knowledge_scope.WorkspaceRetriever(engine, index="manuals", embedder=Embedder(), audience="internal", floor=0)
        assert [c.name for c in (await internal.catalog(scope=OWN, offset=0)).cards] == ["Alpha report", "Beta legacy", "Unlisted notes"]
        # a run whose origin cannot be read
        async def lost(connection, scope, run_id):
            return False, None
        monkeypatch.setattr(knowledge_scope, "run_workspace", lost)
        assert (await internal.catalog(scope=OWN, offset=0)).cards == ()
    run(knowledge_schema, scenario)


def test_the_knowledge_tool_list_in_the_scope_guard_fails_closed_for_any_other_name():
    from agentogami.hosts import knowledge_scope
    from agentogami.capabilities.retrieval.structure import KNOWLEDGE_TOOL_NAMES
    assert knowledge_scope._KNOWLEDGE_TOOLS == KNOWLEDGE_TOOL_NAMES
    assert not {"run_sql", "read_file", "final_result", "web_fetch", "propose_pages"} & knowledge_scope._KNOWLEDGE_TOOLS


def test_the_test_world_serves_the_new_tools_from_its_copy(knowledge_schema):
    from contextlib import asynccontextmanager
    from agentogami.adapters.test_world.knowledge import WorldRetriever

    async def scenario(engine):
        store = await world(engine)
        seen = []

        @asynccontextmanager
        async def access(index, scope, embedder, floor, keyword):
            seen.append((index, type(embedder).__name__))
            # the copy holds only what the agent may read: no readable list, as in the real pinned copy
            yield PgvectorRetriever(store, index=index, embedder=embedder, floor=floor, keyword=keyword,
                                    readable=Readable("w1", (ALPHA, BETA)))
        retriever = WorldRetriever(access, index="manuals", embedder=Embedder(), floor=0)
        assert check_structured(retriever) is True
        _validate_retriever(retriever)
        assert [c.name for c in (await retriever.catalog(scope=OWN, offset=0)).cards] == ["Alpha report", "Beta legacy"]
        assert (await retriever.outline("Alpha report", scope=OWN, kind="sections", depth=1, offset=0)).total == 2
        assert (await retriever.mentions("needle", scope=OWN, sources=["Alpha report"], offset=0, limit=3)).total == 122
        found = await retriever.search_in("needle", scope=OWN, top_k=3, sources=["Alpha report"])
        assert found.passages and {p.ref for p in found.passages} == {ALPHA[:12]}
        assert (await retriever.search_in("needle", scope=OWN, top_k=3, sources=["Unlisted notes"])).refusal == unreadable("Unlisted notes")
        # the embedding is the world's one governed query: `search_in` hands the copy an already embedded query, never the provider
        assert ("manuals", "_EmbeddedQuery") in seen and ("manuals", "NoneType") in seen
        assert retriever.with_cosine_floor(.2).floor == .2 and check_structured(retriever.with_cosine_floor(.2)) is True
    run(knowledge_schema, scenario)


def test_the_tools_run_over_the_real_store_end_to_end_with_citations(knowledge_schema, monkeypatch):
    """The four tools, built by the factory over a real retriever, with dispatch's two checks recorded: the data blocks parse, the
    foreign source is refused in the same words as an unknown one, and each tool cites what it showed."""
    async def scenario(engine):
        store = await world(engine)
        citations = []
        state = {"args": None}

        class Cite:
            async def cite(self, source_id, source):
                citations.append((source_id, source))
        monkeypatch.setattr(tools_module, "authorized_for", lambda spec, ctx: SimpleNamespace(prepared=SimpleNamespace(args=state["args"])))
        monkeypatch.setattr(tools_module, "tool_context_for", lambda spec, ctx: Cite())
        parts = make_retrieval_tools(agent(store), top_k=25, floor=None, index="manuals", tier="full")
        [binding] = parts.toolsets
        tools = binding.toolset.tools
        ctx = SimpleNamespace(deps=SimpleNamespace(identity=SimpleNamespace(principal=SimpleNamespace(client_id="client", tenant_id="tenant"))),
                              tool_call_id="call-1")

        async def call(name, args):
            state["args"] = args
            citations.clear()
            return await tools[name].function(ctx, **args)

        listed = ET.fromstring(await call("list_knowledge", {}))
        assert [c.attrib["name"] for c in listed.iter("card")] == ["Alpha report", "Beta legacy"]
        assert citations == [(f"{ALPHA}-1", "Alpha report (chunk 1 of 7)"), (f"{BETA}-1", "Beta legacy (chunk 1 of 3)")]
        beta_card = [c for c in listed.iter("card") if c.attrib["name"] == "Beta legacy"][0]
        assert "replac" in beta_card.find("note").text.lower() and "pages" not in beta_card.attrib
        outline = ET.fromstring(await call("get_outline", {"source": ALPHA[:12]}))
        assert [e.attrib["title"] for e in outline.iter("entry")] == ["Intro", "Methods", "Results"] and citations == [
            (f"{ALPHA}-1", "Alpha report (chunk 1 of 7)")]
        mentions = ET.fromstring(await call("find_mentions", {"phrase": "NEEDLE", "source": "Alpha report", "max_results": 3}))
        assert mentions.attrib["total"] == "122" and len(list(mentions.iter("mention"))) == 3
        assert mentions.find("counts/source").attrib["count"] == "122" and "find_mentions(" in "".join(mentions.itertext())
        assert [c[0] for c in citations] == sorted({c[0] for c in citations}, key=[c[0] for c in citations].index) and len(citations) <= 3
        searched = ET.fromstring(await call("search_knowledge", {"query": "needle", "source": "Alpha report", "top_k": 2}))
        passages = list(searched.iter("passage"))
        assert len(passages) == 2 and {p.attrib["ref"] for p in passages} == {ALPHA[:12]} and "section" in passages[0].attrib
        assert [c[0] for c in citations] == [p.attrib["id"] for p in passages]
        foreign = [await call(name, {**extra, "source": FOREIGN_TENANT}) for name, extra in (
            ("search_knowledge", {"query": "needle"}), ("get_outline", {}), ("find_mentions", {"phrase": "needle"}))]
        unknown = [await call(name, {**extra, "source": UNKNOWN}) for name, extra in (
            ("search_knowledge", {"query": "needle"}), ("get_outline", {}), ("find_mentions", {"phrase": "needle"}))]
        assert [f.replace(escape(FOREIGN_TENANT), "V") for f in foreign] == [u.replace(escape(UNKNOWN), "V") for u in unknown]
        assert all("secret" not in text for text in foreign + unknown) and citations == []
    run(knowledge_schema, scenario)


# -- R5 review: past the per-call source bound --------------------------------------------------------------------------------------

def test_a_name_or_ref_is_resolved_in_sql_so_a_source_past_the_bound_is_still_found(knowledge_schema, monkeypatch):
    """Three readable sources, a bound of two. Before: `readable_rows` held the first two, so the third (by name) was "unknown" while
    list_knowledge counted all three. LIKE metacharacters in a ref are text."""
    async def scenario(engine):
        store = await world(engine)
        retriever = PgvectorRetriever(store, index="manuals", embedder=Embedder(), floor=0, readable=Readable("w1", None))
        monkeypatch.setattr(structured_read, "MAX_OWN_SOURCES", 2)
        by_name = await retriever.mentions("secret-unlisted", scope=OWN, sources=["Unlisted notes"], offset=0, limit=5)
        assert by_name.refusal is None and by_name.total == 1 and by_name.stopped_early is False
        by_ref = await retriever.mentions("secret-unlisted", scope=OWN, sources=[UNLISTED[:12]], offset=0, limit=5)
        assert by_ref.total == 1 and by_ref.refusal is None
        by_id = await retriever.mentions("secret-unlisted", scope=OWN, sources=[UNLISTED], offset=0, limit=5)
        assert by_id.total == 1
        assert (await retriever.outline("Unlisted notes", scope=OWN, kind="sections", depth=2, offset=0)).refusal is None
        for hostile in ("c%%%", "_ccc", "%", "c" * 3, "cccc%", "\\"):
            answer = await retriever.mentions("needle", scope=OWN, sources=[hostile], offset=0, limit=5)
            assert answer.refusal is not None and answer.refusal.unknown == (hostile,), hostile
        catalog = await retriever.catalog(scope=OWN, offset=0)
        assert catalog.total == 3, "the list counts every readable source"
    run(knowledge_schema, scenario)


def test_find_mentions_over_every_source_past_the_bound_says_it_stopped_and_how_many_were_not_read(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store = await world(engine)
        retriever = PgvectorRetriever(store, index="manuals", embedder=Embedder(), floor=0, readable=Readable("w1", None))
        whole = await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=5)
        assert whole.stopped_early is False and whole.unscanned == 0 and len(whole.counts) == 3
        monkeypatch.setattr(structured_read, "MAX_OWN_SOURCES", 2)
        capped = await retriever.mentions("needle", scope=OWN, sources=None, offset=0, limit=5)
        assert capped.stopped_early is True and capped.unscanned == 1 and len(capped.counts) == 2
        assert [c.name for c in capped.counts] == ["Alpha report", "Beta legacy"], "the first in name order; the rest are said, not hidden"
        from agentogami.capabilities.retrieval import render_structure
        text = render_structure.render_mentions(capped, len(capped.locations), phrase="needle", source=None, limit=5)
        assert 'stopped_early="true"' in text and "1 sources were not read" in text and "(All " not in text
    run(knowledge_schema, scenario)


# -- R5 review: find_mentions at the 20-document scale ----------------------------------------------------------------------------

PERSIAN_WORDS = ("سیاست‌گذاری فناوری‌های نوین در آموزش عالی کشور برنامه‌ریزی توسعه پایدار نظام آموزشی دانشگاه‌ها پژوهش و كتاب ي "
                 "راهبردی علوم پایه مهندسی ارزیابی کیفیت").split()
PHRASE = "فناوری‌های نوین"
LATENCY_BOUND_S = 9.0     # measured 4.4 s (10.3 s and stopped early before the fix); the scan's own budget is 10 s


def persian_body(size=1500, every=6):
    """About `size` characters of Persian prose holding the phrase every `every` words, with half-spaces and Arabic letter variants."""
    out, length, number = [], 0, 0
    while length < size:
        word = PHRASE if number % every == 0 else PERSIAN_WORDS[(number * 7 + number // 3) % len(PERSIAN_WORDS)]
        out.append(word)
        length += len(word) + 1
        number += 1
    return " ".join(out)[:size]


async def put_synthetic_library(engine, *, sources=20, chunks=960, body=None):
    """`sources` documents of `chunks` chunks each (one stored through the store, the rest copied by the database), each chunk a
    1,500-character Persian body with a span that follows the one before (no overlap)."""
    from sqlalchemy import Text, cast, func, insert, literal, select, update
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    await store.create_index("manuals", scope=OWN, model_id="offline", dimensions=768)
    body = body or persian_body()
    ids = []
    for number in range(sources):
        source_id = f"{number:02d}" * 6 + "0001"
        ids.append(source_id)
        text = f"Document {number} › Section\nChunk 1 of {chunks}\n\n{body}"
        await store.replace_source("manuals", source_id, scope=OWN, kind="document", source=f"Document {number:02d}",
                                   content_sha256="3" * 64, workspace_id="w1", anatomy=None,
                                   chunks=[KnowledgeChunk(f"{source_id}-1", text, vector(), None, None, 0, len(body), None, None)])
    first, n = chunk_rows.alias("first"), func.generate_series(2, chunks).column_valued("n")
    copy = insert(chunk_rows).from_select(
        ["client_id", "tenant_id", "index_name", "chunk_id", "source_id", "position", "total", "text", "model_id", "dimensions",
         "embedding", "start_char", "end_char"],
        select(first.c.client_id, first.c.tenant_id, first.c.index_name, first.c.source_id + "-" + cast(n, Text), first.c.source_id, n,
               literal(chunks), first.c.text, first.c.model_id, first.c.dimensions, first.c.embedding, (n - 1) * len(body),
               n * len(body)).where(first.c.position == 1))
    async with engine.begin() as conn:
        await conn.execute(copy)
        await conn.execute(update(chunk_rows).values(total=chunks))
    return ids


@pytest.mark.slow
def test_find_mentions_over_twenty_documents_of_persian_finishes_inside_its_budget_with_complete_counts(knowledge_schema):
    """R5 review: ~19,200 chunks of ~1,500 characters and a phrase that is in every chunk used to take ~14 s (a per-character Python
    fold of every chunk and a snippet for every match), so the 10 s budget stopped the scan. Measured with the fix: 4.4 s for 595,200
    mentions. The scan's own 10 s budget would end it early, so the bound is below that; the counts must be complete."""
    async def scenario(engine):
        ids = await put_synthetic_library(engine)
        retriever = PgvectorRetriever(KnowledgeStore(engine), index="manuals", embedder=Embedder(), floor=0, readable=Readable("w1", tuple(ids)))
        per_chunk = fold_literal(persian_body()).count(fold_literal(PHRASE))
        assert per_chunk >= 3
        started = time.perf_counter()
        result = await retriever.mentions(PHRASE, scope=OWN, sources=None, offset=0, limit=100)
        elapsed = time.perf_counter() - started
        print(f"find_mentions over {20 * 960} chunks: {elapsed:.2f} s, {result.total} mentions, stopped_early={result.stopped_early}")
        assert result.stopped_early is False and result.unscanned == 0
        assert len(result.counts) == 20 and all(c.count == 960 * per_chunk for c in result.counts)
        assert result.total == 20 * 960 * per_chunk and len(result.locations) == 100
        assert elapsed < LATENCY_BOUND_S, f"{elapsed:.1f} s"
    run(knowledge_schema, scenario)

