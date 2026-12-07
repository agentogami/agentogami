"""P39 (rung 2): a finished answer gives back where it came from (hosts/run_citations.py).

The runtime writes `citation.emitted` events; every delivery surface now returns them as `[{title, url}]`:

- `test_citations_of_*` (no database): a source once however many of its chunks were cited, the chunk range off, a link
  only for an `http(s)` page, the first eight, and the inverse of the label the knowledge store writes.
- `test_widget_run_read_returns_the_sources_of_a_done_answer`: two chunks of one page and a document are two entries in
  the order cited; a run that cited nothing is `[]`; a run that is not done is `[]` too.
- `test_widget_visitor_cannot_read_another_visitors_sources`: another visitor's run is the same 404 as a missing one, and
  the helper itself refuses a subject that does not own the run.
- `test_openai_endpoint_returns_the_sources_in_x_agentogami`: the staff endpoint, streamed and not.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from delivery_harness import delivery_client, serving_delivery, working
from sqlalchemy import insert, select, text
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from test_delivery_openai import chat, sse_chunks, user
from test_delivery_widget import auth, open_session
from wiring_harness import settings_for

from agentogami.capabilities.knowledge.store import PgvectorRetriever, cited_name
from agentogami.contracts import NotFound, Principal
from agentogami.hosts.run_citations import MAX_CITATIONS, citations_of, run_citations
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
PRICING = "https://www.acme-demo.test/pricing/"
GUIDE = "Setup guide.pdf"


def payload(source: str, source_id: str, tool: str = "search_knowledge") -> dict:
    return {"tool": tool, "source": source, "source_id": source_id, "tool_call_id": f"call-{source_id}"}


def test_citations_of_gives_a_source_once_with_its_chunk_range_off() -> None:
    cited = citations_of([
        payload(f"{PRICING} (chunk 1 of 2)", "chunk-a"), payload(f"{PRICING} (chunk 2 of 2)", "chunk-b"),
        payload(f"{GUIDE} (chunk 3 of 9)", "chunk-c"), payload(f"{PRICING} (chunk 1 of 2)", "chunk-a")])
    assert [(each.title, each.url) for each in cited] == [(PRICING, PRICING), (GUIDE, None)]


def test_citations_of_links_only_http_pages_and_never_keeps_passage_text() -> None:
    cited = citations_of([
        payload("javascript:alert(1) (chunk 1 of 1)", "a"), payload("http://example.test/a b", "b"),
        payload("  ", "c"), {"source_id": "d"}, "not a payload", payload("https://example.test/web", "https://example.test/web", "web_fetch")])
    assert [(each.title, each.url) for each in cited] == [
        ("javascript:alert(1)", None), ("http://example.test/a b", None), ("https://example.test/web", "https://example.test/web")]
    assert set(cited[0].model_dump()) == {"title", "url"}


def test_citations_of_reads_the_scheme_in_any_case_so_a_page_is_never_taken_for_a_document() -> None:
    """review: `HTTP://Example.com/a` is a page (a link, `url` set), not a document: the scheme's case does not matter, or
    the web address would be taken for a document's name and reach the chat's `source` frame."""
    cited = citations_of([payload("HTTP://Example.com/a (chunk 1 of 2)", "a"), payload("Https://Example.com/b", "b", "web_fetch")])
    assert [(each.title, each.url) for each in cited] == [("HTTP://Example.com/a", "HTTP://Example.com/a"),
                                                          ("Https://Example.com/b", "Https://Example.com/b")]


def test_citations_of_keeps_the_first_eight() -> None:
    cited = citations_of([payload(f"https://example.test/{n} (chunk 1 of 1)", f"c{n}") for n in range(20)])
    assert len(cited) == MAX_CITATIONS == 8 and cited[0].url == "https://example.test/0" and cited[-1].url == "https://example.test/7"


def test_citations_of_skips_the_library_map_and_the_outline_so_the_sources_are_the_ones_the_answer_used() -> None:
    """R5 review: `list_knowledge` cites one card per document (up to 40) and `get_outline` one chunk; a run that listed the library
    and then searched showed the first 8 documents by name, not the ones used. Only the sources of the other tools are shown."""
    listing = [payload(f"Library {n:02d}.pdf (chunk 1 of 9)", f"card-{n}", "list_knowledge") for n in range(40)]
    outline = [payload("Outline.pdf (chunk 1 of 9)", "outline-1", "get_outline")]
    searched = [payload(f"{GUIDE} (chunk 3 of 9)", "chunk-c"), payload(f"{PRICING} (chunk 1 of 2)", "chunk-a")]
    cited = citations_of([*listing, *outline, *searched])
    assert [(each.title, each.url) for each in cited] == [(GUIDE, None), (PRICING, PRICING)]
    assert citations_of([*listing, *outline]) == [], "a run that only listed and outlined names no source"
    assert [each.title for each in citations_of([{"source": "No tool.pdf (chunk 1 of 1)", "source_id": "x"}])] == ["No tool.pdf"]


def test_cited_name_is_the_inverse_of_the_label_the_knowledge_store_writes() -> None:
    for place in (PRICING, GUIDE, "https://a.test/x?y=(chunk 1 of 2)"):
        passage = PgvectorRetriever._passage({"source": place, "position": 2, "total": 3, "chunk_id": "c", "text": "t", "tenant_id": "t1"}, 1.0)
        assert passage.source == f"{place} (chunk 2 of 3)" and cited_name(passage.source) == place
    assert cited_name("https://example.test/web") == "https://example.test/web"


async def cite(api, run_id: str, sources: list[tuple], *, base_seq: int = 1000) -> None:
    """Write `citation.emitted` events for a run as dispatch does: a copy of its `run.admitted` row with a new type,
    payload and sequence number. An item is `(source, source_id)` or `(source, source_id, tool)`."""
    events = tables.outbox_events
    async with api.host.engine.begin() as connection:
        found = dict((await connection.execute(select(events).where(
            events.c.client_id == api.kernel.host.settings.client_id, events.c.run_id == run_id,
            events.c.type == "run.admitted"))).mappings().one())
        for index, (source, source_id, *tool) in enumerate(sources):
            await connection.execute(insert(events).values(**{
                **found, "event_id": uuid4().hex, "seq": base_seq + index, "type": "citation.emitted",
                "payload": payload(source, source_id, *tool), "exported_at": None}))


@postgres
def test_widget_run_read_returns_the_sources_of_a_done_answer(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("It costs 10."), Text("No sources here.")]) as api:
            seen: dict = {}
            one = await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(one), json={"input": "price?", "request_key": "k-1"})
            cited_run = sent.json()["run_id"]
            await cite(api, cited_run, [(f"{PRICING} (chunk 1 of 2)", "chunk-a"), (f"{PRICING} (chunk 2 of 2)", "chunk-b"),
                                        (f"{GUIDE} (chunk 1 of 4)", "chunk-c")])
            # Not done yet: nothing is claimed for an answer that does not exist.
            seen["working"] = await api.client.get(f"/widget/v1/runs/{cited_run}", headers=auth(one))
            async with working(api.kernel):
                for _ in range(300):
                    seen["cited"] = await api.client.get(f"/widget/v1/runs/{cited_run}", headers=auth(one))
                    if seen["cited"].json()["state"] == "done":
                        break
                    await asyncio.sleep(0.05)
                second = await api.client.post("/widget/v1/messages", headers=auth(one), json={
                    "input": "anything else?", "request_key": "k-2", "conversation_id": sent.json()["conversation_id"]})
                plain_run = second.json()["run_id"]
                for _ in range(300):
                    seen["plain"] = await api.client.get(f"/widget/v1/runs/{plain_run}", headers=auth(one))
                    if seen["plain"].json()["state"] == "done":
                        break
                    await asyncio.sleep(0.05)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["working"].json()["state"] != "done" and seen["working"].json()["citations"] == []
    body = seen["cited"].json()
    assert body["state"] == "done" and body["answer"] == "It costs 10."
    assert body["citations"] == [{"title": PRICING, "url": PRICING}, {"title": GUIDE, "url": None}], "one entry per source, in the order cited"
    assert seen["plain"].json()["state"] == "done" and seen["plain"].json()["citations"] == []


@postgres
def test_widget_visitor_cannot_read_another_visitors_sources(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("It costs 10.")]) as api:
            seen: dict = {}
            one, two = await open_session(api), await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(one), json={"input": "price?", "request_key": "k-1"})
            run_id = sent.json()["run_id"]
            await cite(api, run_id, [(f"{PRICING} (chunk 1 of 2)", "chunk-a")])
            async with working(api.kernel):
                for _ in range(300):
                    seen["mine"] = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(one))
                    if seen["mine"].json()["state"] == "done":
                        break
                    await asyncio.sleep(0.05)
            seen["theirs"] = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(two))
            async with api.host.engine.connect() as connection:
                owner = (await connection.execute(text("SELECT principal FROM runs WHERE run_id = :r"), {"r": run_id})).scalar_one()
            owner = Principal.model_validate(owner)
            stranger = owner.model_copy(update={"subject_id": "widget-visitor:someone-else"})
            seen["helper_owner"] = [each.url for each in await run_citations(api.kernel, owner, run_id)]
            try:
                await run_citations(api.kernel, stranger, run_id)
                seen["helper_stranger"] = "read"
            except NotFound:
                seen["helper_stranger"] = "not found"
            return seen

    seen = on_the_host(root, scenario())
    assert seen["mine"].json()["citations"] == [{"title": PRICING, "url": PRICING}]
    assert seen["theirs"].status_code == 404 and PRICING not in seen["theirs"].text, "another visitor's run is a plain 404"
    assert seen["helper_owner"] == [PRICING]
    assert seen["helper_stranger"] == "not found", "the helper reads only what the principal may read"


@postgres
def test_openai_endpoint_returns_the_sources_in_x_agentogami(api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    cited = [[(f"{PRICING} (chunk 2 of 2)", "chunk-b"), (f"{GUIDE} (chunk 1 of 4)", "chunk-c"), (f"{PRICING} (chunk 1 of 2)", "chunk-a")],
             [(f"{PRICING} (chunk 1 of 2)", "chunk-a")], []]

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("It costs 10."), Text("streamed"), Text("none")]) as api:
            runs: list[str] = []
            real = api.kernel.runtime._start_authenticated

            async def start(*args, **kwargs):
                # The sources are written before the request can see its run finished, however fast the worker is.
                run_id = await real(*args, **kwargs)
                await cite(api, run_id, cited[len(runs)])
                runs.append(run_id)
                return run_id

            monkeypatch.setattr(api.kernel.runtime, "_start_authenticated", start)
            async with working(api.kernel):
                return {"runs": runs,
                        "plain": await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("price?"), user="end-user-1")),
                        "stream": await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("again?"), stream=True, user="end-user-2")),
                        "none": await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("hello"), user="end-user-3"))}

    seen = on_the_host(root, scenario())
    plain = seen["plain"]
    assert plain.status_code == 200, plain.text
    assert plain.json()["x_agentogami"] == {"run_id": seen["runs"][0], "status": "completed", "citations": [
        {"title": PRICING, "url": PRICING}, {"title": GUIDE, "url": None}]}
    chunks = sse_chunks(seen["stream"].text)
    assert chunks[-1] == "[DONE]" and chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-2]["x_agentogami"] == {"run_id": seen["runs"][1], "status": "completed", "citations": [{"title": PRICING, "url": PRICING}]}
    assert all("x_agentogami" not in each for each in chunks[:-2]), "the sources ride on the last chunk only"
    assert seen["none"].json()["x_agentogami"]["citations"] == []


@postgres
def test_studio_agent_run_read_returns_the_sources_of_a_completed_answer(
        api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Try-it chat's read, `GET /api/workspaces/{ws}/agent/runs/{id}`, adds `citations` once the run is completed. The
    workspace's built agent is not the subject here, so a plain run of the host stands in for one: only the check that the
    run belongs to the workspace's request chain (`verified_workspace`) is stood in for."""
    from types import SimpleNamespace

    from test_api import BOB, api_client
    from test_workspace_deletion_host import serving

    import agentogami.kernel.runtime.workspace_reads as reads

    root = api_client(tmp_path)

    async def scenario() -> dict:
        async with serving(settings_for(api_db, tmp_path, root), root, model=CensusTransport("anthropic", [Text("It costs 10.")])) as api:
            seen: dict = {}
            wid = (await api.client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]

            async def verified(uow, run):
                return SimpleNamespace(workspace_id=wid)

            monkeypatch.setattr(reads, "verified_workspace", verified)
            started = await api.client.post("/api/sessions/studio-citations/runs", headers=ALICE, json={"input": "price?", "request_key": "k-1"})
            assert started.status_code == 202, started.text
            run_id = started.json()["run_id"]
            await cite(api, run_id, [(f"{PRICING} (chunk 1 of 2)", "chunk-a"), (f"{PRICING} (chunk 2 of 2)", "chunk-b")])
            path = f"/api/workspaces/{wid}/agent/runs/{run_id}"
            seen["before"] = await api.client.get(path, headers=ALICE)
            [lease] = await api.kernel.runtime._claim_for_worker("studio-citations-worker", 1)
            await api.kernel.runtime.execute(lease)
            seen["after"] = await api.client.get(path, headers=ALICE)
            seen["other"] = await api.client.get(path, headers=BOB)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["before"].status_code == 200 and "citations" not in seen["before"].json(), "an unfinished answer has no sources"
    assert seen["after"].json()["status"] == "completed" and seen["after"].json()["citations"] == [{"title": PRICING, "url": PRICING}]
    assert seen["other"].status_code == 404


@postgres
def test_the_sources_of_a_run_leave_out_the_library_map_even_past_the_read_window(api_db: PgSchema, tmp_path: Path) -> None:
    """R5 review, through the two readers (`run_citations` and the staff `citations_by_run`): 250 `list_knowledge` events come
    first, more than the 200-event read window, then one search citation. The search's source is still the answer's source."""
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("It costs 10.")]) as api:
            one = await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(one), json={"input": "price?", "request_key": "k-1"})
            run_id = sent.json()["run_id"]
            await cite(api, run_id, [(f"Library {n:03d}.pdf (chunk 1 of 9)", f"card-{n}", "list_knowledge") for n in range(250)]
                       + [("Outline.pdf (chunk 1 of 9)", "outline-1", "get_outline"), (f"{PRICING} (chunk 1 of 2)", "chunk-a")])
            async with working(api.kernel):
                for _ in range(300):
                    seen = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(one))
                    if seen.json()["state"] == "done":
                        break
                    await asyncio.sleep(0.05)
            async with api.host.engine.connect() as connection:
                owner = Principal.model_validate((await connection.execute(
                    text("SELECT principal FROM runs WHERE run_id = :r"), {"r": run_id})).scalar_one())
            by_run = await citations_by_run_for(api, owner, run_id)
            return {"widget": seen, "helper": [each.url for each in await run_citations(api.kernel, owner, run_id)], "by_run": by_run}

    seen = on_the_host(root, scenario())
    assert seen["widget"].json()["citations"] == [{"title": PRICING, "url": PRICING}]
    assert seen["helper"] == [PRICING]
    assert [each.url for each in seen["by_run"]] == [PRICING]


async def citations_by_run_for(api, principal, run_id: str):
    from agentogami.hosts.conversations import citations_by_run
    from agentogami.kernel.policy import scope_of
    async with api.kernel.host.units(scope_of(principal)) as uow:
        return (await citations_by_run(uow.session, uow.scope, [run_id])).get(run_id, [])
