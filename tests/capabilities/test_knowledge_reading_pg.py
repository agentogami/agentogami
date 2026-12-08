"""R6 (STUDY-2026-11 5, 9, 11, 12; agentic-rag spec AR.5; design 5/I3, 8.1, 10.2/I4): the reading tools over the real store.

Real Postgres (`pg_schema`), synthetic offline embeddings, real chunks written by `structured_document` the way ingest writes them. Attacks
first, then the facts the study asks for:

- another tenant's section, another workspace's, an unlisted source's and an unknown one are ONE answer, and a foreign source with the
  same name and the same section titles neither makes a title ambiguous nor leaks a line;
- an assembled section equals the cleaned text's section slice (blank lines apart); a window equals the cleaned text between its ends;
- windows clamp at both ends with the right footer; every result fits dispatch's limit in Persian; the next calls read it all once;
- out-of-range pages name the page count; an ambiguous title lists its candidates; the contents run is said to be contents; a
  Markdown source says reading by page is not possible; a source older than R4 says how to fix it, and `fetch_passage` still works;
- every read cites one chunk (the one at its start) and the production wrapper reads nothing outside dispatch.
"""
from __future__ import annotations

import re
from html import unescape
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from agentogami.capabilities.knowledge.ingest import structured_document
from agentogami.capabilities.knowledge.store import KnowledgeStore, PgvectorRetriever, Readable
from agentogami.capabilities.retrieval import tools as tools_module
from agentogami.capabilities.retrieval.adapter import make_retrieval_tools
from agentogami.capabilities.retrieval.fit import fits
from agentogami.capabilities.retrieval.reading import joined, slice_runs, stitched
from agentogami.capabilities.retrieval.structure import AroundRead, PagesRead, SectionRead, Unreadable, ref_of
from agentogami.kernel.state.migrate import upgrade

from test_knowledge_anatomy import persian_report
from test_knowledge_structure_tools_pg import (FOREIGN, OWN, Embedder, knowledge_schema, put_legacy, put_structured, run,  # noqa: F401
                                               vector)

pytestmark = pytest.mark.postgres

FA_LINE = "داده‌های مربوط به فناوری آبیاری هوشمند در کشاورزی ایران و اثر آن بر مصرف آب شماره {n}"
REPORT, ENGLISH, LONG, PAGED, LEGACY, UNLISTED, OTHER_WORKSPACE, FOREIGN_TENANT = (c * 12 + "0001" for c in "abcdefgh")
UNKNOWN = "9" * 16

ENGLISH_PAGE = ("# Part A\n## Results\nThe first results say alpha-needle plainly.\n" + "\n".join(f"A line {i} of part A results." for i in range(80))
                + "\n# Part B\n## Results\nThe second results say beta-needle plainly.\n" + "\n".join(f"B line {i} of part B results." for i in range(80))
                + "\n## Methods\nHow it was done.\n")
LONG_PAGE = "# بخش بلند\n" + "\n".join(FA_LINE.format(n=n) for n in range(400))
PAGED_PAGES = ["\n".join(FA_LINE.format(n=p * 100 + i) for i in range(22)) for p in range(6)]


def cleaned(document):
    return document.text


def lines(text):
    return [line for line in text.split("\n") if line.strip()]


async def reading_world(engine):
    """Report (Persian, with a contents run), English (two sections called Results), Long (one 30,000-character Persian section), Paged
    (six Persian pages), Legacy (chunked before R4), all on the agent's list; Unlisted is in its workspace but not on its list, one source
    is in another workspace and one in another tenant (that one has the report's name and the English document's section titles)."""
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    for scope in (OWN, FOREIGN):
        await store.create_index("manuals", scope=scope, model_id="offline", dimensions=768)
    pages, _, _ = persian_report()
    documents = {
        "report": await put_structured(store, REPORT, "گزارش فناوری", pages, kind="pdf"),
        "english": await put_structured(store, ENGLISH, "English study", [ENGLISH_PAGE]),
        "long": await put_structured(store, LONG, "گزارش بلند", [LONG_PAGE]),
        "paged": await put_structured(store, PAGED, "گزارش صفحه‌دار", PAGED_PAGES, kind="pdf"),
    }
    await put_legacy(store, LEGACY, "Old notes", "\n".join(f"old line {i} about the needle" for i in range(60)))
    await put_structured(store, UNLISTED, "Unlisted notes", ["# Notes\nsecret-unlisted text.\n"])
    await put_structured(store, OTHER_WORKSPACE, "Other plan", ["# Results\nsecret-workspace text.\n"], workspace="w2")
    await put_structured(store, FOREIGN_TENANT, "گزارش فناوری", ["# Results\nsecret-tenant text.\n## Results\nsecret-tenant again.\n"], scope=FOREIGN)
    return store, documents


def agent(store):
    return PgvectorRetriever(store, index="manuals", embedder=Embedder(), floor=0,
                             readable=Readable("w1", (REPORT, ENGLISH, LONG, PAGED, LEGACY)))


class Rig:
    """The tools over a real retriever, with dispatch's two checks recorded."""

    def __init__(self, retriever, monkeypatch):
        self.citations, self.state = [], {"args": None}
        outer = self

        class Cite:
            async def cite(self, source_id, source):
                outer.citations.append((source_id, source))
        monkeypatch.setattr(tools_module, "authorized_for", lambda spec, ctx: SimpleNamespace(prepared=SimpleNamespace(args=self.state["args"])))
        monkeypatch.setattr(tools_module, "tool_context_for", lambda spec, ctx: Cite())
        parts = make_retrieval_tools(retriever, top_k=25, floor=None, index="manuals", tier="full")
        [self.binding] = parts.toolsets
        self.tools = self.binding.toolset.tools
        self.specs = {spec.name: spec for spec in self.binding.specs}
        self.ctx = SimpleNamespace(deps=SimpleNamespace(identity=SimpleNamespace(principal=SimpleNamespace(client_id="client",
                                   tenant_id="tenant"))), tool_call_id="call-1")

    async def call(self, name, args):
        self.state["args"] = args
        self.citations.clear()
        text = await self.tools[name].function(self.ctx, **args)
        assert fits(text, self.specs[name], "call-1"), f"{name} result is over dispatch's limit ({len(text.encode())} bytes)"
        return text


def block(text):
    root = ET.fromstring(text)
    assert root.tag == "text", text[:300]
    parts = (root.text or "").strip("\n").split("\n")
    return root.attrib, "\n".join(parts[:-1]), parts[-1]


# -- foreign, unlisted and unknown ------------------------------------------------------------------------------------------

def test_every_reading_method_gives_one_answer_for_a_foreign_an_unlisted_and_an_unknown_source(knowledge_schema):
    async def scenario(engine):
        store, _ = await reading_world(engine)
        retriever = agent(store)
        for value in (FOREIGN_TENANT, FOREIGN_TENANT[:12], OTHER_WORKSPACE, OTHER_WORKSPACE[:12], "Other plan", UNLISTED, UNLISTED[:12],
                      "Unlisted notes", UNKNOWN, UNKNOWN[:12], "no such document"):
            refusal = Unreadable(unknown=(value,))
            assert await retriever.read_section(value, "s1", scope=OWN) == SectionRead(refusal=refusal), value
            assert await retriever.read_pages(value, 1, 3, scope=OWN) == PagesRead(refusal=refusal), value
        # a passage of another tenant, of another workspace, of an unlisted source, and an absent id are one answer
        for passage_id in (f"{FOREIGN_TENANT}-1", f"{OTHER_WORKSPACE}-1", f"{UNLISTED}-1", "no-such-passage"):
            assert await retriever.read_around(passage_id, scope=OWN, before=100, after=100) == AroundRead(), passage_id
        # the same-named foreign source changes nothing readable: the report's name still resolves to the agent's own
        found = await retriever.read_section("گزارش فناوری", "s1", scope=OWN)
        assert found.refusal is None and found.ref == ref_of(REPORT)
    run(knowledge_schema, scenario)


def test_an_internal_agent_reads_its_whole_workspace_and_not_another_workspaces_or_tenants(knowledge_schema):
    """No source list (an internal agent): the workspace predicate alone keeps another workspace out, as the tenant scope keeps another tenant."""
    async def scenario(engine):
        store, _ = await reading_world(engine)
        retriever = PgvectorRetriever(store, index="manuals", embedder=Embedder(), floor=0, readable=Readable("w1", None))
        assert (await retriever.read_section(UNLISTED, "s1", scope=OWN)).refusal is None, "the workspace's own unlisted source is readable here"
        for value in (OTHER_WORKSPACE, OTHER_WORKSPACE[:12], "Other plan", FOREIGN_TENANT, UNKNOWN):
            refusal = Unreadable(unknown=(value,))
            assert await retriever.read_section(value, "s1", scope=OWN) == SectionRead(refusal=refusal), value
            assert await retriever.read_pages(value, 1, 2, scope=OWN) == PagesRead(refusal=refusal), value
        for passage_id in (f"{OTHER_WORKSPACE}-1", f"{FOREIGN_TENANT}-1", "absent"):
            assert await retriever.read_around(passage_id, scope=OWN, before=5, after=5) == AroundRead(), passage_id
        assert (await retriever.read_around(f"{UNLISTED}-1", scope=OWN, before=5, after=5)).found
    run(knowledge_schema, scenario)


def test_a_foreign_source_with_the_same_section_titles_cannot_make_a_title_ambiguous_or_leak_a_line(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        rig = Rig(agent(store), monkeypatch)
        # the foreign source has TWO sections called Results, and so does the agent's own English document: "Results" is ambiguous
        # between the agent's own two only (never counting a foreign one)
        ambiguous = ET.fromstring(await rig.call("read_section", {"source": "English study", "section": "Results"}))
        assert ambiguous.tag == "knowledge_error" and len(ambiguous.findall("candidate")) == 2
        # the agent's report has the foreign source's name and no Results: the answer is about ITS sections, with no foreign line
        report = unescape(await rig.call("read_section", {"source": "گزارش فناوری", "section": "Results"}))
        assert "secret" not in report and report.startswith("<knowledge_error>") and "No section matches" in report
        for tool, args in (("read_section", {"source": FOREIGN_TENANT, "section": "Results"}),
                           ("read_pages", {"source": FOREIGN_TENANT, "first": 1, "last": 1}),
                           ("read_around", {"passage_id": f"{FOREIGN_TENANT}-1"})):
            assert "secret" not in await rig.call(tool, args)
    run(knowledge_schema, scenario)


# -- read_section --------------------------------------------------------------------------------------------------------------

def test_an_assembled_section_equals_the_cleaned_texts_section_slice(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        retriever = agent(store)
        for key, source in (("report", REPORT), ("english", ENGLISH), ("long", LONG), ("paged", PAGED)):
            document = documents[key]
            sections = document.anatomy["sections"]
            assert sections
            for section in sections:
                found = await retriever.read_section(source[:12], section["id"], scope=OWN)
                assert found.refusal is None and found.section.id == section["id"] and not found.truncated
                runs = stitched(found.pieces)
                assembled = joined(runs) if runs else ""
                expected = cleaned(document)[section["start"]:section["end"]]
                assert lines(assembled) == lines(expected), (key, section["id"])
                assert all(p.start >= section["start"] and p.end <= section["end"] for p in found.pieces), "no chunk crosses a section"
    run(knowledge_schema, scenario)


def test_a_long_persian_section_is_read_through_the_tool_in_pieces_that_fit_and_read_once(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        rig = Rig(agent(store), monkeypatch)
        [section] = documents["long"].anatomy["sections"]
        whole = cleaned(documents["long"])[section["start"]:section["end"]]
        offset, shown, steps = 0, [], 0
        while True:
            text = await rig.call("read_section", {"source": "گزارش بلند", "section": section["id"], "offset": offset})
            attributes, part, footer = block(text)
            shown.append(part)
            assert len(rig.citations) == 1 and rig.citations[0][0].startswith(LONG)
            steps += 1
            if footer == "(End of section.)":
                break
            found = re.fullmatch(r"\(Showing characters (\d+)-(\d+) of (\d+)\. Continue: read_section\(source=\"%s\", section=\"%s\", "
                                 r"offset=(\d+)\)\.\)" % (ref_of(LONG), section["id"]), footer)
            assert found and int(found[4]) == int(found[2]) > offset
            offset = int(found[4])
            assert steps < 40
        assert steps >= 4
        assert "".join("".join(shown).split("\n")) == "".join(whole.split("\n")), "nothing lost, nothing repeated"
    run(knowledge_schema, scenario)


def test_a_section_is_named_by_id_number_or_title_and_an_ambiguous_title_lists_its_candidates(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        rig = Rig(agent(store), monkeypatch)
        sections = {s["title"]: s for s in documents["report"].anatomy["sections"] if s["number"]}
        number = next(s for s in documents["report"].anatomy["sections"] if s["number"] == "1-2")
        by_number = await rig.call("read_section", {"source": ref_of(REPORT), "section": "1.2"})
        by_id = await rig.call("read_section", {"source": ref_of(REPORT), "section": number["id"]})
        by_title = await rig.call("read_section", {"source": "گزارش فناوری", "section": number["title"]})
        assert block(by_number)[1] == block(by_id)[1] == block(by_title)[1] and block(by_id)[0]["section"] == number["id"]
        ambiguous = ET.fromstring(await rig.call("read_section", {"source": "English study", "section": "Results"}))
        assert ambiguous.tag == "knowledge_error" and len(ambiguous.findall("candidate")) == 2 and rig.citations == []
        first = ambiguous.findall("candidate")[0].attrib["id"]
        chosen = block(await rig.call("read_section", {"source": "English study", "section": first}))
        assert "alpha-needle" in chosen[1] and "beta-needle" not in chosen[1] and chosen[2] == "(End of section.)"
        assert "nothing" in unescape(await rig.call("read_section", {"source": "English study", "section": "nothing"})).lower()
    run(knowledge_schema, scenario)


# -- read_pages ----------------------------------------------------------------------------------------------------------------

def test_pages_come_back_marked_in_persian_within_the_limit_and_out_of_range_names_the_count(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        rig = Rig(agent(store), monkeypatch)
        first, seen = 1, []
        while first <= 6:
            attributes, shown, footer = block(await rig.call("read_pages", {"source": "گزارش صفحه‌دار", "first": first, "last": 6}))
            pages = [int(n) for n in re.findall(r"^--- page (\d+) ---$", shown, re.M)]
            assert pages[0] == first and len(rig.citations) == 1
            seen += pages
            if footer.startswith("(End of the document"):
                break
            first = int(re.search(r"first=(\d+), last=6", footer)[1])
        assert seen == [1, 2, 3, 4, 5, 6]
        page = block(await rig.call("read_pages", {"source": ref_of(PAGED), "first": 3, "last": 3}))[1]
        assert page == "--- page 3 ---\n" + PAGED_PAGES[2], "the page's own text"
        for first, last in ((7, 9), (50, 60), (4, 2)):
            text = unescape(await rig.call("read_pages", {"source": ref_of(PAGED), "first": first, "last": last}))
            assert "has 6 pages" in text and text.startswith("<knowledge_error>")
        assert rig.citations == []
    run(knowledge_schema, scenario)


def test_a_page_of_the_contents_run_is_said_to_be_contents_and_a_markdown_source_has_no_pages(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        rig = Rig(agent(store), monkeypatch)
        assert documents["report"].anatomy["toc_pages"] == [2, 3]
        for page in (2, 3):
            text = block(await rig.call("read_pages", {"source": ref_of(REPORT), "first": page, "last": page}))[1]
            assert "table of contents" in text and "get_outline" in text and "......" not in text
        body = block(await rig.call("read_pages", {"source": ref_of(REPORT), "first": 6, "last": 6}))[1]
        assert "table of contents" not in body
        text = unescape(await rig.call("read_pages", {"source": ref_of(ENGLISH), "first": 1, "last": 1}))
        assert "no pages to read by" in text and "read_section" in text and rig.citations == []
    run(knowledge_schema, scenario)


# -- read_around ---------------------------------------------------------------------------------------------------------------

def test_a_window_equals_the_cleaned_text_between_its_ends_and_clamps_at_both_ends_with_the_right_footer(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        retriever = agent(store)
        document = documents["english"]
        text, total = cleaned(document), document.anatomy["chars"]
        chunks = [f"{ENGLISH}-{n}" for n in range(1, len(document.chunks) + 1)]
        for index, before, after in ((0, 6000, 50), (len(chunks) - 1, 50, 6000), (len(chunks) // 2, 40, 40), (len(chunks) // 2, 0, 0),
                                     (len(chunks) // 2, 6000, 6000)):
            chunk = document.chunks[index]
            found = await retriever.read_around(chunks[index], scope=OWN, before=before, after=after)
            assert found.found and found.structured and found.chars == total
            assert (found.low, found.high) == (max(0, chunk.start_char - before), min(total, chunk.end_char + after))
            runs = stitched(found.pieces)
            assert lines(slice_runs(runs, found.low, found.high)) == lines(text[found.low:found.high]), (index, before, after)
            assert (found.following is None) == (found.high == total)
            if found.following is not None:
                assert found.following.start >= found.high
    run(knowledge_schema, scenario)


def test_windows_through_the_tool_say_start_end_or_continue_and_every_result_fits(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, documents = await reading_world(engine)
        rig = Rig(agent(store), monkeypatch)
        document = documents["english"]
        total = document.anatomy["chars"]
        last = len(document.chunks)
        first_text = await rig.call("read_around", {"passage_id": f"{ENGLISH}-1", "before": 3000, "after": 100})
        attributes, shown, footer = block(first_text)
        found = re.fullmatch(r'\(Characters 0-(\d+) of %d\. Start of the document\. Continue: read_around\(passage_id="%s-(\d+)", before=0, after=1500\)\.\)'
                             % (total, ENGLISH), unescape(footer))
        assert found and attributes["from"] == "0" and attributes["to"] == found[1]
        assert document.chunks[int(found[2]) - 1].start_char >= int(found[1]), "the named chunk starts at or after the window's end"
        assert rig.citations == [(f"{ENGLISH}-1", f"English study (chunk 1 of {last})")]
        end_text = await rig.call("read_around", {"passage_id": f"{ENGLISH}-{last}", "before": 100, "after": 6000})
        assert block(end_text)[2].endswith("End of the document.)") and block(end_text)[0]["to"] == str(total)
        assert rig.citations[0][0].startswith(f"{ENGLISH}-")
        middle = await rig.call("read_around", {"passage_id": f"{ENGLISH}-{last // 2}", "before": 200, "after": 200})
        footer = block(middle)[2]
        assert "Start of the document" not in footer and "End of the document" not in footer and "Continue: read_around(passage_id=" in unescape(footer)
        # Persian, the biggest window the schema allows: cut between chunks, continued at the chunk the footer names, fits
        long_document = documents["long"]
        big = await rig.call("read_around", {"passage_id": f"{LONG}-5", "before": 6000, "after": 6000})
        footer = unescape(block(big)[2])
        named = re.search(r'Continue: read_around\(passage_id="([^"]+)", before=0, after=(\d+)\)', footer)
        assert named and "The window you asked for runs to" in footer
        nxt = long_document.chunks[int(named[1].rsplit("-", 1)[1]) - 1]
        assert nxt.start_char <= int(block(big)[0]["to"]) and rig.citations[0][0].startswith(LONG)
        # following the named chunk goes on; a read never invents text: it is a slice of the cleaned text
        again = block(await rig.call("read_around", {"passage_id": named[1], "before": 0, "after": int(named[2])}))
        assert int(again[0]["from"]) == nxt.start_char
        assert lines(again[1])[0] in lines(cleaned(long_document)[nxt.start_char:nxt.end_char])
    run(knowledge_schema, scenario)


# -- a source older than R4 ---------------------------------------------------------------------------------------------------

def test_a_source_older_than_structure_reading_says_how_to_fix_it_and_fetch_passage_still_works(knowledge_schema, monkeypatch):
    async def scenario(engine):
        store, _ = await reading_world(engine)
        retriever = agent(store)
        rig = Rig(retriever, monkeypatch)
        for tool, args in (("read_section", {"source": "Old notes", "section": "s1"}), ("read_pages", {"source": ref_of(LEGACY), "first": 1, "last": 2}),
                           ("read_around", {"passage_id": f"{LEGACY}-1"})):
            text = unescape(await rig.call(tool, args))
            assert text.startswith("<knowledge_error>") and "added before structure reading" in text and "Replacing the document" in text, tool
            assert "fetch_passage still reads" in text and rig.citations == []
        passage = await retriever.fetch(f"{LEGACY}-1", scope=OWN)
        assert passage is not None and "old line 0" in passage.text
    run(knowledge_schema, scenario)


# -- dispatch and the production wrapper ------------------------------------------------------------------------------------------

def test_outside_dispatch_the_production_wrapper_reads_nothing_for_the_reading_tools(knowledge_schema, monkeypatch):
    from agentogami.hosts import knowledge_scope
    from agentogami.capabilities.retrieval.structure import check_structured, has_reading

    async def scenario(engine):
        store, _ = await reading_world(engine)
        internal = knowledge_scope.WorkspaceRetriever(engine, index="manuals", embedder=Embedder(), audience="internal", floor=0)
        assert check_structured(internal) is True and has_reading(internal)
        # no authorized action: nothing is read, and the answers are the unknown ones
        assert await internal.read_section(REPORT, "s1", scope=OWN) == SectionRead(refusal=Unreadable(unknown=(REPORT,)))
        assert await internal.read_pages(REPORT, 1, 2, scope=OWN) == PagesRead(refusal=Unreadable(unknown=(REPORT,)))
        assert await internal.read_around(f"{REPORT}-1", scope=OWN, before=1, after=1) == AroundRead()
        # inside a call of another tool it is the same
        monkeypatch.setattr(knowledge_scope, "authorized_action", lambda: SimpleNamespace(prepared=SimpleNamespace(tool="run_sql", call_key=("r",))))
        assert await internal.read_around(f"{REPORT}-1", scope=OWN, before=1, after=1) == AroundRead()
        # inside a reading call it reads, narrowed to the workspace
        async def workspace(connection, scope, run_id):
            return True, "w1"
        monkeypatch.setattr(knowledge_scope, "run_workspace", workspace)
        monkeypatch.setattr(knowledge_scope, "authorized_action", lambda: SimpleNamespace(prepared=SimpleNamespace(tool="read_around", call_key=("r",))))
        assert (await internal.read_around(f"{REPORT}-1", scope=OWN, before=1, after=1)).found
        assert (await internal.read_around(f"{OTHER_WORKSPACE}-1", scope=OWN, before=1, after=1)) == AroundRead()
    run(knowledge_schema, scenario)


def test_the_test_world_retriever_serves_the_reading_tools_from_its_copy(knowledge_schema):
    from contextlib import asynccontextmanager
    from agentogami.adapters.test_world.knowledge import WorldRetriever
    from agentogami.capabilities.retrieval.descriptor import _validate_retriever
    from agentogami.capabilities.retrieval.structure import has_reading

    async def scenario(engine):
        store, documents = await reading_world(engine)
        seen = []

        @asynccontextmanager
        async def access(index, scope, embedder, floor, keyword):
            seen.append(keyword)
            yield PgvectorRetriever(store, index=index, embedder=embedder, floor=floor, keyword=keyword,
                                    readable=Readable("w1", (REPORT, ENGLISH, LONG, PAGED, LEGACY)))
        retriever = WorldRetriever(access, index="manuals", embedder=Embedder(), floor=0).with_keyword("bm25").with_cosine_floor(.2)
        _validate_retriever(retriever)
        assert has_reading(retriever) and retriever.keyword == "bm25"
        section = documents["english"].anatomy["sections"][0]
        assert (await retriever.read_section("English study", section["id"], scope=OWN)).section.id == section["id"]
        assert (await retriever.read_pages("گزارش صفحه‌دار", 1, 2, scope=OWN)).pages == 6
        assert (await retriever.read_around(f"{ENGLISH}-1", scope=OWN, before=10, after=10)).found
        assert (await retriever.read_section(UNLISTED, "s1", scope=OWN)).refusal == Unreadable(unknown=(UNLISTED,))
        assert seen == ["bm25"] * 4
    run(knowledge_schema, scenario)


def test_the_bm25_flag_survives_the_descriptor_order_on_the_production_and_test_world_paths(knowledge_schema):
    """`descriptor.build` for a spec that sets `tools`: sources, then the keyword channel, then the floor; the production wrapper and the
    test world's port both end on a retriever whose keyword channel is BM25. Without `tools` they keep the legacy channel."""
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor, _validate_retriever, _with_keyword, _with_sources
    from agentogami.hosts import knowledge_scope, test_world
    from agentogami.hosts.knowledge_wiring import LocalRetrieval

    async def scenario(engine):
        production = LocalRetrieval(engine).for_audience("internal").for_index("manuals", embedder=Embedder())
        assert production.keyword == "legacy"
        bound = _with_keyword(_with_sources(production, ("a" * 12 + "0001",)), "bm25").with_cosine_floor(.2)
        assert bound.keyword == "bm25" and bound.floor == .2 and isinstance(bound, knowledge_scope.WorkspaceRetriever)
        port = test_world._WorldRetrieval(lambda *args: None, index="manuals", keyword="legacy")
        world_retriever = port.for_index("manuals", embedder=Embedder())
        _validate_retriever(world_retriever)
        built = _with_keyword(_with_sources(world_retriever, ("ignored",)), "bm25").with_cosine_floor(.25)
        assert built.keyword == "bm25" and built.floor == .25
        # the whole build, through the descriptor, for a spec with `tools` and for one without
        for tools, expected in (("full", "bm25"), (None, "legacy")):
            seen = []
            real = tools_module.structured_tools
            tools_module.structured_tools, saved = (lambda retriever, **kw: (seen.append(retriever.keyword), real(retriever, **kw))[1]), real
            try:
                config = {"index": "manuals", "sources": ("a" * 12 + "0001",), **({} if tools is None else {"tools": tools})}
                ctx = SimpleNamespace(config=config, binding={}, _retrieval=SimpleNamespace(
                    for_index=lambda index, embedder: LocalRetrieval(engine, audience="internal").for_index(index, embedder=embedder)),
                    models=lambda role: Embedder())
                parts = RetrievalDescriptor().build(ctx)
            finally:
                tools_module.structured_tools = saved
            [binding] = parts.toolsets
            assert [s.name for s in binding.specs] == (["search_knowledge", "fetch_passage"] if tools is None else [
                "search_knowledge", "fetch_passage", "list_knowledge", "get_outline", "find_mentions", "read_section", "read_pages", "read_around"])
            if tools is not None:
                assert seen == [expected]
    run(knowledge_schema, scenario)
