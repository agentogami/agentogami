"""R1 (STUDY-2026-11 6.3, 9, 11; agentic-rag spec 4.1; design 8.1, 10.2): BM25 in Postgres over `chunks.lexical`.

Real Postgres (the `postgres` mark), synthetic offline embeddings. The contract in one place:

- the keyword channel is BM25 over the analyzer's own terms, used only when the retriever is built with keyword='bm25';
  the default runs today's SQL, byte for byte;
- the statistics (N, average length, document frequency) come from the readable scope only, so another tenant's, another
  workspace's or an unlisted source's rows can change neither a score nor the order;
- a row with a NULL `lexical` is never returned by the keyword channel, only by the dense one;
- one statement, Core SQL (the test world's schema map applies), and a query of operators is text, never syntax.
"""
from __future__ import annotations

import ast
import contextlib
import math
import time
from pathlib import Path

import pytest
from sqlalchemy import Text, cast, event, func, select, text, update

from agentogami.capabilities.knowledge import lexical
from agentogami.capabilities.knowledge.store import (KEYWORD_BM25, KEYWORD_LEGACY, KnowledgeChunk, KnowledgeStore,
                                                   PgvectorRetriever, Readable, chunk_rows)
from agentogami.contracts import TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import isolated_schema, run_async

pytestmark = pytest.mark.postgres

OWN = TenantScope(client_id="client", tenant_id="tenant")
FOREIGN = TenantScope(client_id="client", tenant_id="foreign")
ALIGNED, ORTHOGONAL = (1., 0., 0.), (0., 1., 0.)
# Today's keyword statement, with the schema name replaced by its logical name: the legacy path must run exactly this.
LEGACY_UNSCOPED = (
    "SELECT cap_knowledge.chunks.chunk_id \nFROM cap_knowledge.chunks \nWHERE cap_knowledge.chunks.client_id = "
    "%(client_id_1)s::VARCHAR AND cap_knowledge.chunks.tenant_id = %(tenant_id_1)s::VARCHAR AND "
    "cap_knowledge.chunks.index_name = %(index_name_1)s::VARCHAR AND cap_knowledge.chunks.model_id = "
    "%(model_id_1)s::VARCHAR AND cap_knowledge.chunks.dimensions = 768 AND (cap_knowledge.chunks.text_vector @@ "
    "websearch_to_tsquery('simple'::regconfig, %(websearch_to_tsquery_1)s::VARCHAR)) ORDER BY "
    "ts_rank_cd(cap_knowledge.chunks.text_vector, websearch_to_tsquery('simple'::regconfig, "
    "%(websearch_to_tsquery_1)s::VARCHAR)) DESC, cap_knowledge.chunks.chunk_id \n LIMIT %(param_1)s::INTEGER")
LEGACY_READABLE = (
    "SELECT cap_knowledge.chunks.chunk_id \nFROM cap_knowledge.chunks \nWHERE cap_knowledge.chunks.client_id = "
    "%(client_id_1)s::VARCHAR AND cap_knowledge.chunks.tenant_id = %(tenant_id_1)s::VARCHAR AND "
    "cap_knowledge.chunks.index_name = %(index_name_1)s::VARCHAR AND cap_knowledge.chunks.model_id = "
    "%(model_id_1)s::VARCHAR AND cap_knowledge.chunks.dimensions = 768 AND cap_knowledge.chunks.source_id IN "
    "(SELECT cap_knowledge.sources.source_id \nFROM cap_knowledge.sources \nWHERE cap_knowledge.sources.client_id = "
    "%(client_id_2)s::VARCHAR AND cap_knowledge.sources.tenant_id = %(tenant_id_2)s::VARCHAR AND "
    "cap_knowledge.sources.index_name = %(index_name_2)s::VARCHAR AND cap_knowledge.sources.workspace_id IS NOT "
    "DISTINCT FROM %(workspace_id_1)s::VARCHAR AND cap_knowledge.sources.source_id IN (%(source_id_1_1)s::VARCHAR)) "
    "AND (cap_knowledge.chunks.text_vector @@ websearch_to_tsquery('simple'::regconfig, "
    "%(websearch_to_tsquery_1)s::VARCHAR)) ORDER BY ts_rank_cd(cap_knowledge.chunks.text_vector, "
    "websearch_to_tsquery('simple'::regconfig, %(websearch_to_tsquery_1)s::VARCHAR)) DESC, "
    "cap_knowledge.chunks.chunk_id \n LIMIT %(param_1)s::INTEGER")


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


def vector(values, size=768):
    return EmbeddingVector("offline", size, tuple(values) + (0.,) * (size - len(values)))


class Embedder:
    def __init__(self, values=ORTHOGONAL):
        self.values = values

    async def embed(self, texts):
        return (vector(self.values),)


def physical(engine):
    return engine.get_execution_options().get("schema_translate_map", {}).get("cap_knowledge", "cap_knowledge")


async def fresh(engine, scopes=(OWN,), index="manuals"):
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    for scope in scopes:
        await store.create_index(index, scope=scope, model_id="offline", dimensions=768)
    return store


async def put(store, source_id, chunks, *, scope=OWN, index="manuals", workspace=None, vec=ALIGNED):
    """`chunks`: (chunk id, text) pairs; every chunk gets the same synthetic embedding."""
    await store.replace_source(index, source_id, scope=scope, kind="document", source=source_id + ".pdf",
        content_sha256="1" * 64, workspace_id=workspace,
        chunks=[KnowledgeChunk(cid, body, vector(vec)) for cid, body in chunks])


def reference_bm25(corpus, query, k1=1.2, b=0.75):
    """BM25 written out from the formula in the spec, over `corpus` {id: text} only. Independent of the SQL."""
    docs = {cid: lexical.tokens(body) for cid, body in corpus.items()}
    lengths = {cid: len(set(tokens)) for cid, tokens in docs.items()}          # dl: distinct lexemes
    avgdl = sum(lengths.values()) / len(lengths)
    scores = {}
    for term in lexical.query_terms(query):
        holding = [cid for cid, tokens in docs.items() if term in tokens]
        idf = math.log(1 + (len(docs) - len(holding) + .5) / (len(holding) + .5))
        for cid in holding:
            tf = min(docs[cid].count(term), lexical.MAX_POSITIONS_PER_LEXEME)
            scores[cid] = scores.get(cid, 0.) + idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * lengths[cid] / avgdl))
    return scores


def ranked(scores):
    return sorted(scores, key=lambda cid: (-scores[cid], cid))


def run(engine_fixture, scenario):
    async def go():
        engine = engine_fixture.engine()
        try:
            await scenario(engine)
        finally:
            await engine.dispose()
    run_async(go())


def bm25(store, **kwargs):
    return PgvectorRetriever(store, index="manuals", embedder=kwargs.pop("embedder", Embedder()), keyword=KEYWORD_BM25,
                             **kwargs)


CORPUS = [
    ("c-policy", "سیاستگذاری فناوریهای نوین در سند چشم‌انداز تا سال ۲۰۳۰ بررسی می‌شود"),
    ("c-school", "آموزش و پرورش کودکان در مدارس روستایی ایران"),
    ("c-budget", "بودجه سالانه کشور برای حمل‌ونقل عمومی تخصیص می‌یابد"),
    ("c-english", "The national science and technology council NSTC approved the plan for GPT-4 and 1-3-1"),
]


def test_a_search_holds_no_database_connection_while_it_embeds(knowledge_schema):
    """Review 2: a search that embedded with a connection open sat idle in transaction through the provider and any backoff,
    up to the tool's bound. `search` and `search_in` read the index first and close that connection before the embedding call."""
    class CountingEngine:
        def __init__(self, engine):
            self.engine, self.open = engine, 0

        @contextlib.asynccontextmanager
        async def connect(self):
            async with self.engine.connect() as conn:
                self.open += 1
                try:
                    yield conn
                finally:
                    self.open -= 1

        def __getattr__(self, name):
            return getattr(self.engine, name)

    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "doc", CORPUS)
        counting = CountingEngine(engine)
        seen = []

        class Looking(Embedder):
            async def embed(self, texts):
                seen.append(counting.open)
                return await super().embed(texts)

        retriever = PgvectorRetriever(KnowledgeStore(counting), index="manuals", embedder=Looking(), keyword=KEYWORD_BM25)
        await retriever.search("مدارس روستایی", scope=OWN, top_k=1)
        await retriever.search_in("مدارس روستایی", scope=OWN, top_k=1, sources=None)
        assert seen == [0, 0], "no connection stays open across the embedding"
    run(knowledge_schema, scenario)


def test_a_natural_persian_question_gets_keyword_hits_where_the_old_channel_got_none(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "doc", CORPUS)
        question = "سیاست‌گذاری فناوری‌های نوین تا سال 2030 چگونه می‌شود؟"
        new = await bm25(store).search(question, scope=OWN, top_k=3)
        assert [hit.id for hit in new][:1] == ["c-policy"]
        old = await PgvectorRetriever(store, index="manuals", embedder=Embedder()).search(question, scope=OWN, top_k=3)
        assert old == [], "today's AND query finds nothing for a natural question: the reason for R1"
        for query, expected in (("what did NSTC approve", "c-english"), ("gpt-4", "c-english"), ("1-3-1", "c-english"),
                                ("مدارس روستایی", "c-school"), ("بودجه ۱۴۰۰ حمل و نقل", "c-budget")):
            hits = await bm25(store).search(query, scope=OWN, top_k=1)
            assert [hit.id for hit in hits] == [expected], query
    run(knowledge_schema, scenario)


def test_a_question_with_a_code_glued_to_its_word_finds_the_chunk_that_writes_it_apart(knowledge_schema):
    """(2), pilot_client lesson 03 L4: the client asks about `خطا201`; the manual says `خطای ۲۰۱`. Query side only: chunks stored
    before hold their old terms, and the question's digit term reaches them without a re-index."""
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "doc", [("c-error", "اگر خطای ۲۰۱ نمایش داده شد، کارت را دوباره وارد کنید."),
                                 ("c-other", "برای تمدید اشتراک به بخش حساب کاربری بروید."),
                                 ("c-code", "قطعه یدکی با کد AB-1234X در انبار مرکزی موجود است.")])
        hits = await bm25(store).keyword_hits("خطا201 یعنی چه؟", scope=OWN, limit=3)
        assert hits and hits[0][0] == "c-error"
        hits = await bm25(store).keyword_hits("موجودی AB1234X", scope=OWN, limit=3)
        assert hits and hits[0][0] == "c-code"
    run(knowledge_schema, scenario)


def test_the_scores_are_the_bm25_formula_over_the_readable_rows_only(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        corpus = dict(CORPUS) | {"c-long": " ".join(["سیاست"] * 5 + ["word%d" % n for n in range(40)])}
        await put(store, "doc", list(corpus.items()))
        for query in ("سیاست گذاری فناوری نوین", "nstc plan gpt-4", "سیاست کودکان nstc"):
            found = dict(await bm25(store).keyword_hits(query, scope=OWN, limit=50))
            expected = reference_bm25(corpus, query)
            assert set(found) == set(expected) and found, query
            for cid, score in expected.items():
                assert found[cid] == pytest.approx(score, rel=1e-9), (query, cid)
            assert list(found) == ranked(expected), "highest first, ties by chunk id"
    run(knowledge_schema, scenario)


def test_rows_with_a_null_lexical_are_found_by_dense_only(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "old", [("old-dense", "needle one"), ("old-orthogonal", "needle two")], vec=ALIGNED)
        await put(store, "new", [("new-orthogonal", "needle three")], vec=ORTHOGONAL)
        async with engine.begin() as conn:
            await conn.execute(update(chunk_rows).where(chunk_rows.c.chunk_id.in_(["old-dense", "old-orthogonal"]))
                               .values(lexical=None))
            await conn.execute(update(chunk_rows).where(chunk_rows.c.chunk_id == "old-orthogonal")
                               .values(embedding=list(vector(ORTHOGONAL).vector)))
        retriever = bm25(store, embedder=Embedder(ALIGNED), floor=.1)
        keyword = [cid for cid, _ in await retriever.keyword_hits("needle", scope=OWN, limit=10)]
        assert keyword == ["new-orthogonal"], "the keyword channel never returns a NULL-lexical row"
        hits = [hit.id for hit in await retriever.search("needle", scope=OWN, top_k=10)]
        assert set(hits) == {"old-dense", "new-orthogonal"}, "dense reaches the NULL row it likes; the other is nowhere"
    run(knowledge_schema, scenario)


def test_statistics_never_cross_a_tenant_a_workspace_an_index_or_the_source_list(knowledge_schema):
    """The fixture is built so that a leaked document frequency WOULD flip the order: inside the readable scope `alpha` and
    `beta` are equally rare and tie (the chunk id decides: a-beta first); outside it `beta` is everywhere, so a leak would
    cut beta's idf and put z-alpha first."""
    async def scenario(engine):
        store = await fresh(engine, scopes=(OWN, FOREIGN))
        await store.create_index("other", scope=OWN, model_id="offline", dimensions=768)
        mine = [("a-beta", "beta"), ("z-alpha", "alpha")]
        await put(store, "s1", mine, workspace="w1")
        readable = Readable("w1", ("s1",))
        baseline = await bm25(store, readable=readable).keyword_hits("alpha beta", scope=OWN, limit=50)
        assert [cid for cid, _ in baseline] == ["a-beta", "z-alpha"]
        assert baseline[0][1] == baseline[1][1], "the fixture ties inside the scope"
        before = await bm25(store, readable=readable).search("alpha beta", scope=OWN, top_k=10)
        # Everything that is NOT readable, each holding `beta` and long text (it moves df, N and the average length):
        crowd = lambda tag, n: [(f"{tag}-{i}", "beta gamma " + " ".join(f"pad{j}" for j in range(30))) for i in range(n)]
        await put(store, "s2", crowd("same-ws-unlisted", 30), workspace="w1")        # same workspace, not on the list
        await put(store, "s3", crowd("other-ws", 30), workspace="w2")                 # another workspace, same tenant
        await put(store, "s4", crowd("no-ws", 30), workspace=None)                    # outside any workspace
        await put(store, "s1", crowd("foreign", 50), scope=FOREIGN, workspace="w1")   # another tenant, even the same ids
        await put(store, "s5", crowd("other-index", 30), index="other", workspace="w1")
        after = await bm25(store, readable=readable).keyword_hits("alpha beta", scope=OWN, limit=50)
        assert after == baseline, "no foreign row changes a score or the order"
        assert [hit.id for hit in await bm25(store, readable=readable).search("alpha beta", scope=OWN, top_k=10)
                ] == [hit.id for hit in before]
        # The source list narrows the statistics too: reading s1 and s2 changes N, avgdl and df (legitimately).
        wide = await bm25(store, readable=Readable("w1", ("s1", "s2"))).keyword_hits("alpha beta", scope=OWN, limit=100)
        assert dict(wide)["z-alpha"] != dict(baseline)["z-alpha"], "readable.source_ids is part of the statistics"
        whole = await bm25(store, readable=Readable("w1")).keyword_hits("alpha beta", scope=OWN, limit=100)
        assert whole == wide, "an unlisted source adds nothing here: s2 is the only other w1 source"
        # Python reference over exactly the readable rows, for the tenant-wide (readable=None) trusted path too.
        everything = dict(mine) | dict(crowd("same-ws-unlisted", 30)) | dict(crowd("other-ws", 30)) | dict(crowd("no-ws", 30))
        trusted = dict(await bm25(store).keyword_hits("alpha beta", scope=OWN, limit=500))
        expected = reference_bm25(everything, "alpha beta")
        assert set(trusted) == set(expected)
        for cid, score in expected.items():
            assert trusted[cid] == pytest.approx(score, rel=1e-9)
    run(knowledge_schema, scenario)


def test_a_nothing_to_read_scope_pays_for_nothing(knowledge_schema):
    class Fails:
        async def embed(self, texts):
            raise AssertionError("an empty source list must not embed")

    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", CORPUS, workspace="w1")
        assert await bm25(store, embedder=Fails(), readable=Readable("w1", ())).search("nstc", scope=OWN, top_k=3) == []
    run(knowledge_schema, scenario)


def capture(engine, wanted="chunk_id"):
    seen = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        seen.append((statement.replace(physical(engine), "cap_knowledge"), parameters))
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    return seen, lambda: event.remove(engine.sync_engine, "before_cursor_execute", observe)


def test_the_default_runs_todays_sql_exactly_and_bm25_never_parses_the_query(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", [("c1", "needle here")], workspace="w1", vec=ALIGNED)
        for readable, golden in ((None, LEGACY_UNSCOPED), (Readable("w1", ("s1",)), LEGACY_READABLE)):
            for retriever in (PgvectorRetriever(store, index="manuals", embedder=Embedder(ALIGNED), readable=readable),
                              PgvectorRetriever(store, index="manuals", embedder=Embedder(ALIGNED), readable=readable,
                                                keyword=KEYWORD_LEGACY)):
                seen, stop = capture(engine)
                try:
                    hits = await retriever.search("needle", scope=OWN, top_k=3)
                finally:
                    stop()
                keyword = [statement for statement, _ in seen if "websearch_to_tsquery" in statement]
                assert keyword == [golden], "the legacy keyword statement changed"
                assert not any("lexical" in statement for statement, _ in seen)
                assert [hit.id for hit in hits] == ["c1"]
            # With the flag on, Postgres's query parsers are never used and the old column is never read.
            seen, stop = capture(engine)
            try:
                await bm25(store, embedder=Embedder(ALIGNED), readable=readable).search("needle", scope=OWN, top_k=3)
            finally:
                stop()
            statements = [statement for statement, _ in seen]
            assert not any("websearch_to_tsquery" in s or "to_tsquery(" in s or "plainto_tsquery" in s
                           or "to_tsvector(" in s for s in statements)
            assert not any("text_vector @@" in s or "ts_rank_cd" in s for s in statements), "the old channel is not searched"
            [keyword] = [s for s in statements if "lexical" in s]       # one statement for the whole keyword channel
            assert "tsquery" in keyword.lower()
    run(knowledge_schema, scenario)


def test_the_keyword_channel_is_one_scoped_core_statement_that_follows_the_schema_map(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", [("c1", "needle here")], workspace="w1")
        seen, stop = capture(engine)
        try:
            await bm25(store, readable=Readable("w1", ("s1",))).keyword_hits("needle", scope=OWN, limit=5)
        finally:
            stop()
        [(statement, parameters)] = [item for item in seen if "lexical" in item[0]]
        assert physical(engine) != "cap_knowledge", "the fixture really translates the schema"
        assert "cap_knowledge.chunks" in statement and "cap_knowledge.sources" in statement
        for param in ("client_id", "tenant_id"):
            assert statement.count(f"cap_knowledge.chunks.{param} =") >= 1
        assert "workspace_id IS NOT DISTINCT FROM" in statement and "lexical IS NOT NULL" in statement
        assert physical(engine) not in statement
    run(knowledge_schema, scenario)


def test_a_query_of_operators_and_quotes_is_text_and_dense_still_answers(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", [("c1", "needle here")], vec=ALIGNED)
        retriever = bm25(store, embedder=Embedder(ALIGNED))
        seen, stop = capture(engine)
        try:
            hits = await retriever.search("' & | ! : * ( ) \\ <-> \"", scope=OWN, top_k=3)
        finally:
            stop()
        assert [hit.id for hit in hits] == ["c1"], "no term, no keyword statement, dense results"
        assert not any("lexical" in statement for statement, _ in seen)
        # Quotes and operators beside real words are text, not syntax.
        hits = await bm25(store, embedder=Embedder(ORTHOGONAL)).search("needle' & !( | ) :* <->", scope=OWN, top_k=3)
        assert [hit.id for hit in hits] == ["c1"]
        # A very long hostile query is bounded and does not raise.
        await retriever.search("w" * 100_000 + " " + "needle " * 30_000, scope=OWN, top_k=3)
        assert await bm25(store, embedder=Embedder(ORTHOGONAL)).search("", scope=OWN, top_k=3) == []
    run(knowledge_schema, scenario)


def test_the_stored_literal_round_trips_through_postgres_exactly(knowledge_schema):
    async def scenario(engine):
        await upgrade(engine, contract=True)
        samples = [lexical.tokens("GPT-4 1-3-1 فناوری‌های ۲۰۳۰ nstc nstc"), ["a"] * 300, [], ["it's", "a\\b", 'q"x'],
                   [f"t{n}" for n in range(16_383)] + ["late"], ["ا" * 1023]]
        async with engine.connect() as conn:
            for terms in samples:
                literal = lexical.lexical_literal(terms)
                back = (await conn.execute(text("SELECT lexeme, positions FROM unnest(CAST(:v AS tsvector))"),
                                           {"v": literal})).all()
                expected = {}
                for place, term in enumerate(terms, 1):
                    if place <= lexical.MAX_TSVECTOR_POSITION:
                        expected.setdefault(term, []).append(place)
                assert {lexeme: list(positions) for lexeme, positions in back} == {
                    term: places[:lexical.MAX_POSITIONS_PER_LEXEME] for term, places in expected.items()}
            # And the query side: a quoted OR list casts, and matches exactly the lexeme (hyphens included).
            query = lexical.tsquery_text(["1", "3", "gpt", "it's", "a\\b"])
            assert (await conn.execute(text("SELECT CAST(:l AS tsvector) @@ CAST(:q AS tsquery)"),
                                       {"l": lexical.lexical_literal(["it's"]), "q": query})).scalar_one() is True
            assert (await conn.execute(text("SELECT CAST(:l AS tsvector) @@ CAST(:q AS tsquery)"),
                                       {"l": lexical.lexical_literal(["zzz"]), "q": query})).scalar_one() is False
    run(knowledge_schema, scenario)


def test_hyphenated_and_numeric_terms_match_the_same_on_both_sides(knowledge_schema):
    """Postgres's own parser reads `1-3-1` as '-1' '-3' '1' and `to_tsquery('1-3')` as '1' <-> '-3'; ours do neither."""
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", [("c-ref", "see section 1-3-1 and model GPT-4 for details"),
                                ("c-other", "section 2 covers the budget")])
        for query in ("1-3-1", "GPT-4", "gpt 4", "section 1 3 1"):
            keyword = await bm25(store).keyword_hits(query, scope=OWN, limit=5)
            assert keyword and keyword[0][0] == "c-ref", query
    run(knowledge_schema, scenario)


def test_the_store_writes_lexical_for_every_writer_and_keeps_text_vector(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", [("c1", "فناوری‌های ۲۰۳۰ NSTC")])      # no lexical given: the store computes it, off the loop
        given = lexical.lexical_literal(["given"])
        await store.replace_source("manuals", "s2", scope=OWN, kind="document", source="b.pdf", content_sha256="2" * 64,
            chunks=[KnowledgeChunk("c2", "ignored text", vector(ORTHOGONAL), given)])
        async with engine.connect() as conn:
            rows = {cid: (lex, tv) for cid, lex, tv in (await conn.execute(select(
                chunk_rows.c.chunk_id, cast(chunk_rows.c.lexical, Text), cast(chunk_rows.c.text_vector, Text)))).all()}
        # parts first, then the joined word if its stem is not already a part (review R1: `فناوری` once, not at 1 and 3);
        # positions are the places in that list
        assert set(rows["c1"][0].split()) == {"'2030':3", "'nstc':4", "'های':2", "'فناوری':1"}
        assert rows["c2"][0] == "'given':1", "a literal the caller supplies is stored as given"
        assert rows["c1"][1], "text_vector is still generated from the text"
    run(knowledge_schema, scenario)


def test_the_chunk_analysis_runs_off_the_event_loop(knowledge_schema, monkeypatch):
    import threading
    seen = []
    original = lexical.lexical_literals

    def spy(texts):
        seen.append(threading.current_thread() is threading.main_thread())
        return original(texts)
    monkeypatch.setattr("agentogami.capabilities.knowledge.store.lexical_literals", spy)

    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", [("c1", "needle")])
        assert seen and seen == [False], "the CPU-bound analysis must not run on the loop's thread"
    run(knowledge_schema, scenario)


# ---- the switch is threaded through every rebuild ----------------------------------------------------------------------

# Every class a retriever is built from. The scan also finds, by itself, any class under agentogami/ whose `__init__` takes a
# `keyword` parameter, so a new retriever class cannot be left out of the list by forgetting it here.
CONSTRUCTED = {"PgvectorRetriever", "WorkspaceRetriever", "WorldRetriever", "LocalRetrieval", "_WorldRetrieval"}
# The root sites that may build a retriever without `keyword=`. R6 bound the flag everywhere (the descriptor's `_with_keyword` for a spec that
# sets `retrieval.tools`, and both root ports name `keyword=KEYWORD_LEGACY` explicitly), so nothing is allowed: a new build that forgets
# the flag fails the scan.
KEYWORD_NOT_YET_BOUND: set = set()


def _keyword_classes(trees):
    """CONSTRUCTED plus every class whose `__init__` has a `keyword` parameter."""
    found = set(CONSTRUCTED)
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "__init__" and any(
                            arg.arg == "keyword" for arg in item.args.kwonlyargs + item.args.args):
                        found.add(node.name)
    return found


def retriever_builds(source, classes):
    """`(checked, missing)`: how many calls build a retriever, and `(line, enclosing function, callee)` of every call in `source` that builds one of `classes` without `keyword=`: a call
    to the class by name (`Name` or `module.Name`), and `type(self)(...)`, `self.__class__(...)` or `cls(...)` inside one."""
    tree = ast.parse(source)
    missing, checked = [], []

    def callee(call, inside):
        func = call.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name in classes:
            return name
        if inside in classes:
            if isinstance(func, ast.Call) and isinstance(func.func, ast.Name) and func.func.id == "type":
                return "type(self)"
            if isinstance(func, ast.Attribute) and func.attr == "__class__":
                return "self.__class__"
            if isinstance(func, ast.Name) and func.id == "cls":
                return "cls"
        return None

    def visit(node, inside, function):
        if isinstance(node, ast.ClassDef):
            inside = node.name
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            name = callee(node, inside)
            if name is not None:
                checked.append((node.lineno, function, name))
                if "keyword" not in {kw.arg for kw in node.keywords}:
                    missing.append((node.lineno, function, name))
        for child in ast.iter_child_nodes(node):
            visit(child, inside, function)

    visit(tree, None, None)
    return checked, missing


def test_the_scan_flags_a_rebuild_that_forgets_the_keyword_flag():
    """The negative case: the checker itself must catch each way of rebuilding a retriever without `keyword=`."""
    source = (
        "class PgvectorRetriever:\n"
        "    def __init__(self, store, *, keyword='legacy'):\n"
        "        self.keyword = keyword\n"
        "    def with_top_k(self, k):\n"                       # a rebuilder the old scan did not know by name
        "        return PgvectorRetriever(self.store, top_k=k)\n"
        "    def copy_a(self):\n"
        "        return type(self)(self.store)\n"
        "    def copy_b(self):\n"
        "        return self.__class__(self.store)\n"
        "    def copy_ok(self):\n"
        "        return type(self)(self.store, keyword=self.keyword)\n"
        "class Other:\n"
        "    def make(self):\n"
        "        return type(self)()\n"                         # not a retriever class: not flagged
        "def build(store):\n"
        "    return mod.PgvectorRetriever(store)\n")
    checked, flagged = retriever_builds(source, _keyword_classes([ast.parse(source)]))
    assert len(checked) == 5
    assert flagged == [(5, "with_top_k", "PgvectorRetriever"), (7, "copy_a", "type(self)"), (9, "copy_b", "self.__class__"),
                       (16, "build", "PgvectorRetriever")], flagged
    assert retriever_builds("class A:\n    def __init__(self, *, keyword=1): ...\n    def f(self):\n"
                            "        return A(keyword=self.keyword)\n", {"A"})[1] == []


def test_every_construction_of_a_retriever_in_agentogami_passes_the_keyword_flag():
    """The ratchet for the failure the review named: a rebuild that forgets the flag silently turns BM25 off. EVERY call in
    agentogami/ that builds a retriever class (any method name, any spelling) names `keyword=` (R6 removed the two root-site exceptions)."""
    root = Path(__file__).resolve().parents[2] / "agentogami"
    sources = {path.relative_to(root.parent).as_posix(): path.read_text(encoding="utf-8") for path in root.rglob("*.py")}
    classes = _keyword_classes([ast.parse(source) for source in sources.values()])
    assert CONSTRUCTED <= classes
    missing, seen, passing = [], set(), 0
    for relative, source in sources.items():
        checked, flagged = retriever_builds(source, classes)
        passing += len(checked)
        for line, function, name in flagged:
            if (relative, function, name) in KEYWORD_NOT_YET_BOUND:
                seen.add((relative, function, name))
            else:
                missing.append(f"{relative}:{line} in {function}: {name}(...)")
    assert passing >= 8, f"the scan looks at too little ({passing} construction sites)"
    assert not missing, "these builds of a retriever do not carry the keyword flag: " + ", ".join(missing)
    assert seen == KEYWORD_NOT_YET_BOUND, f"an allowlist entry no longer matches a call (remove it): {KEYWORD_NOT_YET_BOUND - seen}"


def test_the_flag_survives_with_sources_and_the_cosine_floor_in_descriptor_order(knowledge_schema):
    """RetrievalDescriptor.build runs `_with_sources(backend, listed)` and then `with_cosine_floor(floor)`."""
    from agentogami.capabilities.retrieval.descriptor import _with_sources
    from agentogami.hosts.knowledge_scope import WorkspaceRetriever
    from agentogami.hosts.knowledge_wiring import LocalRetrieval

    async def scenario(engine):
        for keyword in (KEYWORD_BM25, KEYWORD_LEGACY):
            root = WorkspaceRetriever(engine, index="manuals", embedder=Embedder(), audience="internal", keyword=keyword)
            built = _with_sources(root, ("s1",)).with_cosine_floor(.2)
            assert built.keyword == keyword and built.floor == .2
            assert _with_sources(root.with_cosine_floor(.3), None).keyword == keyword
            assert root.with_sources(("a",)).with_sources(("b",)).with_cosine_floor(0).keyword == keyword
            port = LocalRetrieval(engine, keyword=keyword)
            assert port.for_audience("customer").for_index("manuals", embedder=Embedder()).keyword == keyword
            assert port.for_index("manuals", embedder=Embedder()).keyword == keyword
            plain = PgvectorRetriever(KnowledgeStore(engine), index="manuals", embedder=Embedder(), keyword=keyword)
            assert plain.with_cosine_floor(.4).keyword == keyword
        # A WorkspaceRetriever built without the flag keeps today's channel.
        assert WorkspaceRetriever(engine, index="manuals", embedder=Embedder()).with_cosine_floor(.5).keyword == KEYWORD_LEGACY
        assert PgvectorRetriever(KnowledgeStore(engine), index="m", embedder=None).keyword == KEYWORD_LEGACY
        for bad in ("BM25", "", None, "fts", 1):
            with pytest.raises((ValueError, TypeError)):
                PgvectorRetriever(KnowledgeStore(engine), index="m", embedder=None, keyword=bad)
            with pytest.raises((ValueError, TypeError)):
                WorkspaceRetriever(engine, index="m", embedder=None, keyword=bad)
    run(knowledge_schema, scenario)


def test_the_production_bound_retriever_carries_the_flag_into_the_store_search(knowledge_schema, monkeypatch):
    """`WorkspaceRetriever._bound` builds the PgvectorRetriever that really runs: it must have the flag."""
    from types import SimpleNamespace
    from agentogami.hosts import knowledge_scope

    async def scenario(engine):
        async def workspace(connection, scope, run_id):
            return True, "w1"
        monkeypatch.setattr(knowledge_scope, "run_workspace", workspace)
        monkeypatch.setattr(knowledge_scope, "authorized_action", lambda: SimpleNamespace(
            prepared=SimpleNamespace(tool="search_knowledge", call_key=("run-1",))))
        store = await fresh(engine)
        await put(store, "s1", CORPUS, workspace="w1")
        for keyword in (KEYWORD_BM25, KEYWORD_LEGACY):
            retriever = knowledge_scope.WorkspaceRetriever(engine, index="manuals", embedder=Embedder(),
                                                           audience="internal", keyword=keyword)
            bound = await retriever.with_sources(("s1",)).with_cosine_floor(.1)._bound(OWN)
            assert bound.keyword == keyword and bound.readable == Readable("w1", ("s1",))
        hits = await knowledge_scope.WorkspaceRetriever(engine, index="manuals", embedder=Embedder(), audience="internal",
                                                        keyword=KEYWORD_BM25).search("NSTC GPT-4", scope=OWN, top_k=2)
        assert [hit.id for hit in hits] == ["c-english"]
    run(knowledge_schema, scenario)


def test_the_test_world_retriever_threads_the_flag_to_every_access(knowledge_schema):
    from contextlib import asynccontextmanager
    from agentogami.adapters.test_world.knowledge import WorldRetriever

    calls = []

    @asynccontextmanager
    async def access(index, scope, embedder, floor, keyword):
        calls.append((index, floor, keyword))

        class Backend:
            async def search(self, query, *, scope, top_k):
                return []

            async def fetch(self, passage_id, *, scope):
                return None
        yield Backend()

    async def scenario(engine):
        for keyword in (KEYWORD_BM25, KEYWORD_LEGACY):
            calls.clear()
            retriever = WorldRetriever(access, index="manuals", embedder=Embedder(), keyword=keyword).with_cosine_floor(.3)
            assert retriever.keyword == keyword
            await retriever.search("q", scope=OWN, top_k=1)
            await retriever.fetch("c", scope=OWN)
            assert calls == [("manuals", .3, keyword)] * 3
        assert WorldRetriever(access, index="m", embedder=None).with_cosine_floor(.2).keyword == KEYWORD_LEGACY
    run(knowledge_schema, scenario)


# ---- the test world's copy -----------------------------------------------------------------------------------------------

def test_the_test_world_copy_carries_lexical_and_its_search_reads_it(knowledge_schema):
    from agentogami.hosts.test_world_knowledge import copy_knowledge, knowledge_bytes_expression

    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", CORPUS, workspace="w1")
        target = "quality_" + "ab" * 16
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{target}"'))
            digest = "1" * 64   # what put() stores for every source
            count, size = (await conn.execute(select(func.count(), knowledge_bytes_expression()).select_from(chunk_rows))).one()
            await copy_knowledge(conn, target, OWN, [{"index_name": "manuals", "source_id": "s1", "content_sha256": digest,
                                                      "chunk_count": int(count), "byte_count": int(size)}],
                                 workspace_id="w1")
            copied = (await conn.execute(text(f'SELECT chunk_id, lexical::text FROM "{target}".chunks ORDER BY chunk_id'))).all()
            original = (await conn.execute(text(f'SELECT chunk_id, lexical::text FROM "{physical(engine)}".chunks '
                                                'ORDER BY chunk_id'))).all()
            await conn.execute(text(f'DROP SCHEMA "{target}" CASCADE'))
        assert copied == original and all(lex for _, lex in copied), "the world's copy holds the same lexical column"
    run(knowledge_schema, scenario)


# ---- a latency check at about 20,000 chunks ---------------------------------------------------------------------------------

@pytest.mark.slow
def test_bm25_latency_at_twenty_thousand_chunks_is_recorded_and_bounded(knowledge_schema, capsys):
    import random
    # A realistic chunk: about 400 words, about 250 distinct lexemes, Persian and English mixed (even ids Persian, odd English).
    CHUNKS, VOCAB, WORDS = 20_000, 6_000, 400
    rng = random.Random(7)
    zipf = [1 / (n + 1) for n in range(VOCAB)]
    vocabulary = [("واژه" if n % 2 == 0 else "word") + str(n) for n in range(VOCAB)]

    async def scenario(engine):
        store = await fresh(engine)
        async with engine.begin() as conn:
            await conn.execute(text(f'''INSERT INTO "{physical(engine)}".sources (client_id, tenant_id, index_name, source_id, kind,
                source, content_sha256, workspace_id) VALUES ('client', 'tenant', 'manuals', 'big', 'document', 'big.pdf',
                '1111111111111111111111111111111111111111111111111111111111111111', 'w1')'''))
            for start in range(0, CHUNKS, 2_000):
                literals = [lexical.lexical_literal(rng.choices(vocabulary, zipf, k=WORDS)) for _ in range(2_000)]
                await conn.execute(text(f'''INSERT INTO "{physical(engine)}".chunks (client_id, tenant_id, index_name, chunk_id,
                    source_id, position, total, text, model_id, dimensions, embedding, lexical)
                    SELECT 'client', 'tenant', 'manuals', 'c' || (CAST(:base AS int) + u.n), 'big', CAST(:base AS int) + u.n::int,
                        :total, 'x', 'offline', 768, CAST(array_fill(0.5::float4, ARRAY[768]) AS public.vector(768)),
                        CAST(u.l AS tsvector)
                    FROM unnest(CAST(:lits AS text[])) WITH ORDINALITY AS u(l, n)'''),
                    {"base": start, "total": CHUNKS, "lits": literals})
            await conn.execute(text("ANALYZE " + f'"{physical(engine)}".chunks'))
            distinct = (await conn.execute(text(f'SELECT avg(length(lexical)) FROM "{physical(engine)}".chunks'))).scalar_one()
        retriever = bm25(store, readable=Readable("w1", ("big",)))
        timings = {}
        for label, query in (("short agent query", "word17 واژه400"), ("long question", " ".join(vocabulary[n * 37] for n in range(40))),
                             ("very common term", "واژه0"), ("rare terms", "واژه5000 word5501")):
            laps = []
            for _ in range(5):
                started = time.perf_counter()
                hits = await retriever.keyword_hits(query, scope=OWN, limit=100)
                laps.append(time.perf_counter() - started)
            timings[label] = (min(laps), sorted(laps)[2], len(hits))
        seen, stop = capture(engine)
        try:
            await retriever.keyword_hits("word17 واژه400", scope=OWN, limit=100)
        finally:
            stop()
        [(statement, parameters)] = [item for item in seen if "lexical" in item[0]]
        async with engine.connect() as conn:
            plan = (await conn.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + statement.replace("cap_knowledge", physical(engine)),
                                               parameters)).scalars().all()
        with capsys.disabled():
            print("\nPLAN\n" + "\n".join(plan))
            print("\nBM25 at %d chunks x %d words (%.0f distinct lexemes each), readable scope of one source:" % (CHUNKS, WORDS, distinct))
            for label, (best, median, n) in timings.items():
                print(f"  {label}: best {best * 1000:.0f} ms, median {median * 1000:.0f} ms, {n} hits")
        # Review R1: medians were 2.1 to 2.9 s with the window carrying the whole `lexical` and every lexeme unnested; the bound
        # now catches that return (a sort of wide rows that spills, an unnest of every lexeme) without being a slow-machine test.
        assert all(median < 3. for _, median, _ in timings.values()), timings
        assert not any("Disk:" in line for line in plan), "a sort in the BM25 statement spilled to disk:\n" + "\n".join(plan)
    run(knowledge_schema, scenario)


def test_a_retriever_without_the_flag_returns_what_the_old_code_returned(knowledge_schema):
    """`tools`-less search: no keyword argument, the same fixture, the same ids and scores as before R1 (the literals below were
    taken by running the code at HEAD, before this change, on the same fixture: dense ranks a1 c2 b3, the old keyword ranks
    d1 a2 c3, fused by RRF .7/.3 with k 60)."""
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, "s1", [("a", "needle alpha beta"), ("c", "needle")], vec=ALIGNED)
        await put(store, "s2", [("b", "other words only")], vec=(.8, .6, 0.))
        await put(store, "s3", [("d", "needle needle needle")], vec=ORTHOGONAL)
        plain = PgvectorRetriever(store, index="manuals", embedder=Embedder(ALIGNED))
        explicit = PgvectorRetriever(store, index="manuals", embedder=Embedder(ALIGNED), keyword=KEYWORD_LEGACY)
        expected = [("a", 0.016314119513), ("c", 0.016052227343), ("b", 0.011111111111), ("d", 0.004918032787)]
        for retriever in (plain, explicit):
            assert [(hit.id, round(hit.score, 12)) for hit in await retriever.search("needle", scope=OWN, top_k=4)] == expected
    run(knowledge_schema, scenario)


def test_the_bm25_tier_fuses_with_equal_weights_and_the_legacy_channel_keeps_d147s(knowledge_schema):
    """R7b follow-up (measured with the production embedder on the first customer's 8 Persian documents: 0.698 against 0.642 whole
    questions found in the top 5, 0.868 against 0.774 for short queries to one document): `keyword='bm25'` fuses 0.5 / 0.5, the legacy
    channel 0.7 / 0.3 (R1's test above pins its scores to the digit). The fixture is one where the two weightings order two chunks
    differently: p is dense rank 1 and keyword rank 4, q dense rank 3 and keyword rank 1."""
    from agentogami.capabilities.knowledge.store import FUSION_WEIGHTS
    assert FUSION_WEIGHTS[KEYWORD_LEGACY] == (.7, .3) and FUSION_WEIGHTS[KEYWORD_BM25] == (.5, .5)
    texts = {"p": "needle pad pad pad pad pad pad pad pad", "x": "needle needle pad pad", "q": "needle needle needle",
             "z": "needle needle pad pad pad"}
    vectors = {"p": (1., 0., 0.), "x": (.95, .312, 0.), "q": (.9, .436, 0.), "z": (.8, .6, 0.)}   # dense order p x q z
    dense = {"p": 1, "x": 2, "q": 3, "z": 4}

    async def scenario(engine):
        store = await fresh(engine)
        for cid, body in texts.items():
            await put(store, "s-" + cid, [(cid, body)], vec=vectors[cid])
        keyword = {cid: rank for rank, cid in enumerate(ranked(reference_bm25(texts, "needle")), 1)}
        assert keyword["q"] == 1 and keyword["p"] == 4, keyword

        def fused(weights, cid):
            return weights[0] * (1 / (60 + dense[cid])) + weights[1] * (1 / (60 + keyword[cid]))
        assert fused((.7, .3), "p") > fused((.7, .3), "q") and fused((.5, .5), "q") > fused((.5, .5), "p"), "the fixture must tell them apart"
        hits = await bm25(store, embedder=Embedder(ALIGNED)).search("needle", scope=OWN, top_k=4)
        assert [hit.id for hit in hits] == sorted(texts, key=lambda cid: (-fused((.5, .5), cid), cid))
        assert [hit.id for hit in hits].index("q") < [hit.id for hit in hits].index("p")
        for hit in hits:
            assert hit.score == pytest.approx(fused((.5, .5), hit.id), abs=1e-12)
        # the same fixture on the legacy channel: its own order and weights (the ranks there come from ts_rank_cd, which is not
        # BM25, so only the weights are checked: every score is a 0.7 / 0.3 sum of the two reciprocal ranks)
        legacy = await PgvectorRetriever(store, index="manuals", embedder=Embedder(ALIGNED)).search("needle", scope=OWN, top_k=4)
        for hit in legacy:
            assert any(hit.score == pytest.approx(.7 / (60 + dense[hit.id]) + .3 / (60 + rank), abs=1e-12) for rank in range(1, 5)), hit
    run(knowledge_schema, scenario)


def test_the_test_world_path_keeps_the_flag_from_its_port_to_the_pinned_copys_retriever(knowledge_schema, monkeypatch):
    """`_WorldRetrieval.for_index` -> `WorldRetriever` -> `TestWorldHost.knowledge_access` -> the `PgvectorRetriever` that reads the
    pinned copy: the descriptor's order (`_with_sources`, then `with_cosine_floor`) on the way, the flag unchanged at the end."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from agentogami.capabilities.retrieval.descriptor import _validate_retriever, _with_sources
    from agentogami.hosts import test_world

    async def scenario(engine):
        copy_schema = physical(engine)
        monkeypatch.setattr(test_world, "authorized_action", lambda: SimpleNamespace(
            prepared=SimpleNamespace(tool="search_knowledge")))

        @asynccontextmanager
        async def access(action, *, reading=False):
            yield SimpleNamespace(resource_name=copy_schema), SimpleNamespace(knowledge_refs=[{"index_name": "manuals"}]), None
        world = SimpleNamespace(access=access, scope=SimpleNamespace(client_id="client", tenant_id="tenant"),
                                host=SimpleNamespace(engine=engine))
        for keyword in (KEYWORD_BM25, KEYWORD_LEGACY):
            port = test_world._WorldRetrieval(lambda *args: test_world.TestWorldHost.knowledge_access(world, *args),
                                              index="manuals", keyword=keyword)
            retriever = port.for_index("manuals", embedder=Embedder())
            _validate_retriever(retriever)
            built = _with_sources(retriever, ("ignored",)).with_cosine_floor(.25)
            assert built.keyword == keyword and built.floor == .25
            async with built._access("manuals", OWN, None, built.floor, built.keyword) as backend:
                assert isinstance(backend, PgvectorRetriever) and backend.keyword == keyword and backend.floor == .25
        assert test_world._WorldRetrieval(None, index="manuals").for_index("manuals", embedder=None).keyword == KEYWORD_LEGACY
    run(knowledge_schema, scenario)
