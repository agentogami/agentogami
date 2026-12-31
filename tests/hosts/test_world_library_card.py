"""gap 1: a test world shows the built agent the same library card production does, from the WORLD's own pinned documents.

Before: the test world's retrieval port (`hosts/test_world._WorldRetrieval`) had no `library` hook, so compose gave a self-test case and a
`try_draft` trial no card at all (`kernel/compose/composer._library_card` returns None for a port without the hook): the self-test ran
in a different world than the one the live agent sees. Now the port renders the card through the one renderer
(`retrieval.library.render_library`) from the catalog of the world's own pinned copy.

The world-level test below uses real Postgres and the real copy (`copy_knowledge`): production holds four documents of the workspace
and one of another workspace; the world pins two. Attacks: a document of the workspace that the world did not pin, and another
workspace's document, never appear on the card, even when a row of each is planted in the world's own schema; a run the world was not
prepared for, and a run of another tenant, get no card.

The end-to-end test (`try_draft` through the packaged brain, the real kernel, gateway and dispatch) proves the card reaches the draft's
request tail and the search passage carries its address, and that the card is request-tail text only: the trial's spec hash, the
world's spec ref and fixture hash and the system prompt are the same with and without the card.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows, metadata as knowledge_metadata
from agentogami.contracts import Principal, PrincipalKind, RunIdentity, TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import isolated_schema, run_async

pytestmark = pytest.mark.postgres

OWN = TenantScope(client_id="client", tenant_id="tenant")
WORKSPACE, OTHER = "w1", "w2"
INDEX = "manuals"
ANATOMY = {"version": 1, "method": "toc", "pages": 2, "chars": 40, "languages": {"en": 1.0},
           "sections": [{"id": "s1", "title": "Travel", "level": 1, "start": 0, "end": 40, "page_from": 1, "page_to": 2}]}


@pytest.fixture
def knowledge_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        yield schema


def _vector():
    return EmbeddingVector("offline", 768, (1.0,) + (0.0,) * 767)


async def _production(engine):
    """Four documents of the workspace (two will be pinned) and one of another workspace, all in one index."""
    await upgrade(engine, contract=True)
    store = KnowledgeStore(engine)
    await store.create_index(INDEX, scope=OWN, model_id="offline", dimensions=768)
    for source_id, workspace in (("expenses", WORKSPACE), ("holidays", WORKSPACE), ("wages", WORKSPACE),
                                 ("board-minutes", WORKSPACE), ("foreign", OTHER)):
        await store.replace_source(INDEX, source_id, scope=OWN, kind="document", source=source_id + ".pdf",
            content_sha256="a" * 64, workspace_id=workspace, anatomy=ANATOMY,
            chunks=[KnowledgeChunk(source_id + "-1", "Travel\n\nthe hotel limit is 140 pounds", _vector())])
    return store


async def _pins(engine, ids):
    from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression
    out = []
    async with engine.connect() as conn:
        for source_id in ids:
            count, size = (await conn.execute(select(func.count(), knowledge_bytes_expression()).select_from(chunk_rows)
                .where(chunk_rows.c.source_id == source_id))).one()
            out.append({"index_name": INDEX, "source_id": source_id, "content_sha256": "a" * 64,
                        "chunk_count": int(count), "byte_count": int(size)})
    return out


def _identity(run_id="run-1", generation=0, tenant="tenant"):
    principal = Principal(client_id="client", tenant_id=tenant, subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset())
    return RunIdentity(principal=principal, acting_as=None, session_id="s1", run_id=run_id, segment_id="seg-1",
                       root_run_id=run_id, parent_run_id=None, policy_revision=0, generation=generation)


def _world(engine, target, pins, *, audience="internal"):
    """A TestWorldHost holding one prepared world for run-1 (the record and frozen payload `_prepare` registers), and its retrieval port
    as `bind_host` builds it. Only the lease lifecycle is skipped: the port reads the world's registry and its own copy."""
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.contracts import SpecRef
    from agentogami.hosts import test_world

    async def authorize(connection, selected):
        raise AssertionError("the card reads the pinned copy only")
    scope = QualityScope(client_id=OWN.client_id, tenant_id=OWN.tenant_id, workspace_id=WORKSPACE, subject_id="u1")
    world = test_world.TestWorldHost(QualityHostStore(None, authorize=authorize), scope=scope,
                                     target_ref=SpecRef(client_id=scope.client_id, name="agent", version="1", spec_hash="0" * 64))
    world.host = SimpleNamespace(engine=engine)
    world.client = SimpleNamespace(spec=SimpleNamespace(audience=audience))
    world._active[("run-1", 0)] = (SimpleNamespace(resource_name=target), SimpleNamespace(knowledge_refs=pins))
    port = test_world._WorldRetrieval(world.knowledge_access, index=INDEX, library=world.library_catalog)
    return world, port


def test_a_world_card_lists_only_the_worlds_own_pinned_documents_as_production_renders_them(knowledge_schema):
    from agentogami.capabilities.knowledge.store import PgvectorRetriever, Readable
    from agentogami.capabilities.retrieval.library import render_library
    from agentogami.hosts.test_world_knowledge import copy_knowledge

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            store = await _production(engine)
            target = "quality_" + "ab" * 16
            pins = await _pins(engine, ["expenses", "holidays"])
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{target}"'))
                await copy_knowledge(conn, target, OWN, pins, workspace_id=WORKSPACE)
            try:
                world, port = _world(engine, target, pins)
                card = await port.library(_identity(), index=INDEX, sources=None)
                # production's card of exactly those two documents, by the same renderer: the same bytes
                live = PgvectorRetriever(store, index=INDEX, embedder=None, readable=Readable(WORKSPACE, ("expenses", "holidays")))
                assert card == render_library(await live.catalog(scope=OWN, offset=0))
                assert '<knowledge_library documents="2">' in card and 'name="expenses.pdf"' in card and 'name="holidays.pdf"' in card
                assert "<section>Travel</section>" in card, card
                assert "wages" not in card and "board-minutes" not in card, "a document the world did not pin is not on its card"
                assert "foreign" not in card, "another workspace's document never is"

                # attack: rows of an unpinned document and of another workspace planted in the world's own schema stay off the card
                physical = engine.get_execution_options().get("schema_translate_map", {}).get("cap_knowledge", "cap_knowledge")
                columns = [column.name for column in knowledge_metadata.tables["cap_knowledge.sources"].columns
                           if not column.computed]
                listed = ", ".join(f'"{name}"' for name in columns)
                async with engine.begin() as conn:
                    await conn.execute(text(f'INSERT INTO "{target}".sources ({listed}) SELECT {listed} FROM "{physical}".sources '
                                            "WHERE source_id IN ('wages', 'foreign')"))
                planted = await port.library(_identity(), index=INDEX, sources=None)
                assert planted == card, "the card is the world's pins of its own workspace, never whatever its schema holds"

                # the agent's own list narrows the pins as production's does
                only = await port.library(_identity(), index=INDEX, sources=("holidays", "wages"))
                assert '<knowledge_library documents="1">' in only and "holidays.pdf" in only and "wages" not in only
                customer_world, customer_port = _world(engine, target, pins, audience="customer")
                assert await customer_port.library(_identity(), index=INDEX, sources=None) is None, \
                    "a customer agent without a list reads nothing, so it is shown nothing"

                # attack: a run this world was not prepared for, another tenant's run, another index: no card
                assert await port.library(_identity(run_id="run-2"), index=INDEX, sources=None) is None
                assert await port.library(_identity(generation=1), index=INDEX, sources=None) is None
                assert await port.library(_identity(tenant="other"), index=INDEX, sources=None) is None
                assert await port.library(_identity(), index="another-index", sources=None) is None
            finally:
                async with engine.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA "{target}" CASCADE'))
        finally:
            await engine.dispose()
    run_async(scenario())


def test_d630_a_world_places_the_agents_pinned_documents_from_its_own_copy_as_production_renders_them(knowledge_schema):
    """A self-test case and a trial are shown the same pinned block the live agent is, from the WORLD's own copy: only a pin
    the world holds at the pinned content, of its own workspace and the agent's list; nothing for a run it was not prepared for."""
    from agentogami.capabilities.knowledge.store import PgvectorRetriever, Readable
    from agentogami.capabilities.retrieval.pinned import render_pinned
    from agentogami.hosts import test_world
    from agentogami.hosts.test_world_knowledge import copy_knowledge

    async def scenario():
        engine = knowledge_schema.engine()
        try:
            store = await _production(engine)
            target = "quality_" + "cd" * 16
            pins = await _pins(engine, ["expenses", "holidays"])
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{target}"'))
                await copy_knowledge(conn, target, OWN, pins, workspace_id=WORKSPACE)
            try:
                world, _ = _world(engine, target, pins)
                port = test_world._WorldRetrieval(world.knowledge_access, index=INDEX, pinned=world.pinned_documents)
                pinned = (("expenses", "a" * 64),)
                block = await port.pinned(_identity(), index=INDEX, sources=None, pins=pinned)
                live = PgvectorRetriever(store, index=INDEX, embedder=None, readable=Readable(WORKSPACE, ("expenses",)))
                assert block.text == render_pinned(await live.pinned_documents(scope=OWN, pins=pinned))
                assert 'name="expenses.pdf"' in block.text and "the hotel limit is 140 pounds" in block.text
                assert block.documents == (("expenses", "expenses.pdf"),)
                # a pin the world does not hold, one at other content, another workspace's, an unlisted one: nothing placed
                for pins_, sources in (((("wages", "a" * 64),), None), ((("expenses", "b" * 64),), None),
                                       ((("foreign", "a" * 64),), None), (pinned, ("holidays",))):
                    assert await port.pinned(_identity(), index=INDEX, sources=sources, pins=pins_) is None, pins_
                # the document was replaced since the build and its owner confirmed this content for the live agent: placed here too
                replaced = (("expenses", "b" * 64),)
                world.approved_documents = (*replaced, ("expenses", "a" * 64))
                assert await port.pinned(_identity(), index=INDEX, sources=None, pins=replaced) == block
                world.approved_documents = ()
                assert await port.pinned(_identity(run_id="run-2"), index=INDEX, sources=None, pins=pinned) is None
                assert await port.pinned(_identity(tenant="other"), index=INDEX, sources=None, pins=pinned) is None
            finally:
                async with engine.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA "{target}" CASCADE'))
        finally:
            await engine.dispose()
    run_async(scenario())


# --- end to end: try_draft, whose world is the self-test's TestWorldHost --------------------------------------------------

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: E402,F401
from test_api import no_network  # noqa: E402,F401


def _system_and_tail(request):
    body = json.loads(request.body)
    system = json.dumps(body.get("system"), ensure_ascii=False)
    last = body["messages"][-1]["content"]
    tail = "\n".join(block["text"] for block in (last if isinstance(last, list) else [{"text": last}])
                     if isinstance(block, dict) and block.get("type", "text") == "text")
    return system, tail


def test_a_trial_world_shows_the_draft_its_library_card_and_the_card_changes_no_binding(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    from test_draft_trial_documents import MENU, OTHER, QUESTION, _api, _document, _knowledge_draft
    from test_draft_trial_journey import _offer_at_p12, _parsed, _results, _say, _staff, _trial_runs
    from test_home_conversation import person
    from agentogami.capabilities.quality.tables import worlds
    from agentogami.hosts import test_world
    _staff(brain_client, "alice")
    _offer_at_p12(brain_client, monkeypatch)
    seen = {"first": [], "search": []}

    async def searches(sent):
        seen["first"].append(_system_and_tail(sent))
        return ToolCall("search_knowledge", {"query": "bread price", "top_k": 3})

    async def answers(sent):
        seen["search"].append(json.dumps(json.loads(sent.body)["messages"][-1], ensure_ascii=False))
        return Text("Bread costs two coins.")
    script = [ToolCall("try_draft", {"question": QUESTION}), searches, answers, Text("Tried without the card."),
              ToolCall("try_draft", {"question": QUESTION}), searches, answers, Text("Tried with the card.")]

    async def scenario():
        async with _api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, wire, s):
            alice = person(s.client_id)
            mine, other = products.create(alice), products.create(alice)
            await _document(kernel, mine, "menu", "menu.md", MENU)
            await _document(kernel, mine, "notes", "staff-notes.md", "Staff notes: the oven is cleaned on Mondays.")
            await _document(kernel, other, "wages", "wages.md", OTHER)
            _knowledge_draft(products, mine, ["menu", "wages"])   # names a document of another workspace too
            # "before": the port as it was, with no library hook
            saved = test_world._WorldRetrieval.__dict__.get("library")
            if saved is not None:
                del test_world._WorldRetrieval.library
            try:
                await _say(api, kernel, mine, "Try it.", "lib-1")
            finally:
                if saved is not None:
                    test_world._WorldRetrieval.library = saved
            seen["before"] = _parsed(_results(wire.model)[-1])
            await _say(api, kernel, mine, "Try it again.", "lib-2")
            seen["after"] = _parsed(_results(wire.model)[-1])
            seen["trials"] = await _trial_runs(kernel, mine)
            async with kernel.host.engine.connect() as conn:
                seen["worlds"] = [dict(row) for row in (await conn.execute(select(
                    worlds.c.run_id, worlds.c.agent_spec_ref, worlds.c.fixture_sha256).where(
                    worlds.c.workspace_id == mine))).mappings()]
    run_async(scenario())

    assert seen["before"]["ok"] is True and seen["after"]["ok"] is True, seen
    (system_before, tail_before), (system_after, tail_after) = seen["first"]
    assert "knowledge_library" not in tail_before, "the old port gave the draft no card"
    assert '<knowledge_library documents="1">' in tail_after and 'name="menu.md"' in tail_after, tail_after[-600:]
    assert "wages" not in tail_after and "staff-notes" not in tail_after, \
        "another workspace's document and one the draft does not list never appear on the world's card"
    # the passage the draft's search got in the world carries its address, as production's does
    assert all('address=\\"menu.md\\"' in found or 'address="menu.md"' in found for found in seen["search"]), seen["search"]
    # the card is request-tail text: no binding moves (spec hash, the world's spec ref and fixture, the system prompt)
    assert "knowledge_library" not in system_after and system_before == system_after
    first, second = seen["trials"]
    assert first["spec_hash"] == second["spec_hash"], "the trial spec hash is the same with and without the card"
    by_run = {row["run_id"]: row for row in seen["worlds"]}
    assert by_run[first["run_id"]]["agent_spec_ref"] == by_run[second["run_id"]]["agent_spec_ref"]
    assert by_run[first["run_id"]]["fixture_sha256"] == by_run[second["run_id"]]["fixture_sha256"]
    assert seen["before"]["receipt"]["id"] != seen["after"]["receipt"]["id"]
