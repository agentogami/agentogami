"""Knowledge per workspace and per agent (amends 's "tenant's shared index").

Each knowledge source belongs to the workspace it was ingested in (`cap_knowledge.sources.workspace_id`, migration
0037, stamped by `hosts/knowledge.py` from the ingesting run's immutable origin). Each agent has its own list of
the sources it may search: the source ids in its spec's `retrieval.sources` (set by the designer's `add_knowledge`).

The rule, in one place (`agent_source_ids`):

| the agent                         | reads                                                        |
|-----------------------------------|--------------------------------------------------------------|
| lists sources                     | exactly those, and only those of the calling run's workspace |
| no list, audience `internal`      | its whole workspace (staff side: the designer brain)  |
| no list, audience `customer`      | nothing (fail closed)                                        |

The workspace is the calling run's own origin (`runs.workspace_id`, set at admission from verified attribution),
never a model argument or a session spelling. A run without an origin (a delivered project's chat) reads only
sources ingested outside any workspace (a project's `agentogami knowledge load`). A call outside dispatch, or one whose run
cannot be read, reads nothing.

"""
from __future__ import annotations

import math

from sqlalchemy import func, select

from agentogami.capabilities.knowledge.store import (KEYWORD_LEGACY, KnowledgeStore, PgvectorRetriever, Readable, check_keyword, indexes,
                                                   chunk_rows, sources)
from agentogami.capabilities.retrieval.structure import (
    KNOWLEDGE_TOOL_NAMES, AroundRead, Catalog, Mentions, Outline, PagesRead, SearchIn, SectionRead, Unreadable)
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.contracts import TenantScope
from agentogami.kernel.state import tables
from agentogami.hosts.place_names import BUTTONS, place

# R5: every tool the retrieval capability can offer (retrieval/structure.py): the one list the scope guard, the test world's access check
# and the quality judge share. `_bound` gives nothing to any other tool, so a tool added here without a reason reads nothing (fail closed).
_KNOWLEDGE_TOOLS = KNOWLEDGE_TOOL_NAMES
MAX_WORKSPACE_SOURCES = 1000   # the export's per-index source bound (client_export_knowledge.MAX_SOURCES)


def agent_source_ids(audience, listed):
    """None means the agent's whole workspace; a tuple means exactly these source ids (empty: nothing)."""
    if listed is not None:
        return tuple(listed)
    return None if audience == 'internal' else ()


def spec_source_ids(spec):
    """`agent_source_ids` for one AgentSpec's local retrieval, or () when it has no retrieval capability."""
    config = spec.capabilities.get('retrieval')
    if config is None:
        return ()
    return agent_source_ids(spec.audience, config.get('sources'))


async def run_workspace(connection, scope, run_id):
    """(found, workspace id) of one run's immutable origin; (True, None) is a run outside any workspace."""
    runs = tables.runs
    row = (await connection.execute(select(runs.c.workspace_id, runs.c.workspace_owner_subject_id).where(
        runs.c.client_id == scope.client_id, runs.c.tenant_id == scope.tenant_id, runs.c.run_id == run_id))).first()
    if row is None:
        return False, None
    if (row[0] is None) != (row[1] is None):
        return False, None   # an incomplete origin proves nothing (workspace_publication.origin_from_row)
    return True, row[0]


class WorkspaceRetriever:
    """The production host's Retriever (`LocalRetrieval.for_index`): the 04.84 store, read inside the calling run's
    workspace and the agent's own list. `with_sources` is the retrieval descriptor's hook for the spec's list.

    R1: `keyword` ('legacy' by default, or 'bm25') picks the keyword channel of the store search; every rebuild below and
    `_bound` pass it on, or a spec that asked for BM25 would silently get the old channel."""

    def __init__(self, engine, *, index, embedder, audience='customer', listed=None, floor=.1, keyword=KEYWORD_LEGACY):
        if audience not in ('customer', 'internal'):
            raise ValueError('knowledge audience must be customer or internal')
        if type(floor) not in (int, float) or not math.isfinite(floor) or not 0 <= floor <= 1:
            raise ValueError('cosine floor must be between zero and one')   # PgvectorRetriever's own check
        self._engine, self.index, self.embedder = engine, index, embedder
        self._audience, self._listed, self.floor = audience, None if listed is None else tuple(listed), floor
        self.keyword = check_keyword(keyword)

    def with_cosine_floor(self, floor):
        return type(self)(self._engine, index=self.index, embedder=self.embedder, audience=self._audience,
                          listed=self._listed, floor=floor, keyword=self.keyword)

    def with_sources(self, listed):
        return type(self)(self._engine, index=self.index, embedder=self.embedder, audience=self._audience,
                          listed=listed, floor=self.floor, keyword=self.keyword)

    def with_keyword(self, keyword):
        """R6: the descriptor binds 'bm25' here for a spec that sets `retrieval.tools` (`descriptor._with_keyword`)."""
        return type(self)(self._engine, index=self.index, embedder=self.embedder, audience=self._audience,
                          listed=self._listed, floor=self.floor, keyword=keyword)

    async def search(self, query, *, scope, top_k):
        retriever = await self._bound(scope)
        return [] if retriever is None else await retriever.search(query, scope=scope, top_k=top_k)

    async def fetch(self, passage_id, *, scope):
        retriever = await self._bound(scope)
        return None if retriever is None else await retriever.fetch(passage_id, scope=scope)

    # R5: the optional structure methods (retrieval/structure.py). Outside dispatch, or for a run that cannot be read, `_bound` is None and
    # every one of them reads nothing: an empty answer, or "unknown" for each source the agent named (the same words a foreign source gets).

    async def search_in(self, query, *, scope, top_k, sources):
        retriever = await self._bound(scope)
        if retriever is None:
            return SearchIn(refusal=None if not sources else Unreadable(unknown=tuple(sources)))
        return await retriever.search_in(query, scope=scope, top_k=top_k, sources=sources)

    async def catalog(self, *, scope, offset):
        retriever = await self._bound(scope)
        return Catalog(offset=offset) if retriever is None else await retriever.catalog(scope=scope, offset=offset)

    async def outline(self, source, *, scope, kind, depth, offset):
        retriever = await self._bound(scope)
        if retriever is None:
            return Outline(refusal=Unreadable(unknown=(source,)))
        return await retriever.outline(source, scope=scope, kind=kind, depth=depth, offset=offset)

    async def mentions(self, phrase, *, scope, sources, offset, limit):
        retriever = await self._bound(scope)
        if retriever is None:
            return Mentions(offset=offset, refusal=None if not sources else Unreadable(unknown=tuple(sources)))
        return await retriever.mentions(phrase, scope=scope, sources=sources, offset=offset, limit=limit)

    # R6: the reading methods, bound the same way: outside dispatch, or when the run cannot be read, nothing is read.

    async def read_section(self, source, section, *, scope):
        retriever = await self._bound(scope)
        if retriever is None:
            return SectionRead(refusal=Unreadable(unknown=(source,)))
        return await retriever.read_section(source, section, scope=scope)

    async def read_pages(self, source, first, last, *, scope):
        retriever = await self._bound(scope)
        if retriever is None:
            return PagesRead(refusal=Unreadable(unknown=(source,)))
        return await retriever.read_pages(source, first, last, scope=scope)

    async def read_around(self, passage_id, *, scope, before, after):
        retriever = await self._bound(scope)
        return AroundRead() if retriever is None else await retriever.read_around(passage_id, scope=scope, before=before, after=after)

    async def library_catalog(self, identity):
        """The first page of this agent's catalog for the library card, read for the run `identity` names: the request tail's
        own identity (runtime's, never a model argument), not a dispatched call, since the card is sent before any tool runs. The same
        scope as every tool: the run's tenant, its immutable workspace origin and the agent's own list; a customer agent without a
        list, an empty list or a run that cannot be read give an empty catalog (no card)."""
        ids = agent_source_ids(self._audience, self._listed)
        principal = identity.principal
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        if ids == ():
            return Catalog()
        async with self._engine.connect() as connection:
            found, workspace = await run_workspace(connection, scope, identity.run_id)
        if not found:
            return Catalog()
        return await PgvectorRetriever(KnowledgeStore(self._engine), index=self.index, embedder=self.embedder, floor=self.floor,
                                       readable=Readable(workspace, ids), keyword=self.keyword).catalog(scope=scope, offset=0)

    async def pinned_documents(self, identity, pins, package=None, approved=None):
        """The pinned sources of `pins` this agent may read for the run `identity` names (the request tail's own identity, never
        a model argument), read as `library_catalog` reads: the run's tenant, its immutable workspace origin and the agent's own list;
        each only while its stored content is the pinned one. () for a run that cannot be read, a customer agent without a list or no
        pins, so another workspace's document is never read, whatever the spec names. `package`: where a delivered agent finds the
        pinned text while its store holds another (`structured_read.pinned_documents`). `approved(principal, workspace, pins)`: the platform's own answer to which
        contents of them the owner approved (`golive_documents.approved_pins`)."""
        ids = agent_source_ids(self._audience, self._listed)
        if ids == () or not pins:
            return ()
        principal = identity.principal
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        async with self._engine.connect() as connection:
            found, workspace = await run_workspace(connection, scope, identity.run_id)
        if not found:
            return ()
        if approved is not None:
            pins = await approved(principal, workspace, pins)
        return await PgvectorRetriever(KnowledgeStore(self._engine), index=self.index, embedder=self.embedder, floor=self.floor,
                                       readable=Readable(workspace, ids), keyword=self.keyword).pinned_documents(
                                           scope=scope, pins=pins, package=package)

    async def _bound(self, scope):
        ids = agent_source_ids(self._audience, self._listed)
        if ids == ():
            return None
        action = authorized_action()
        if action is None or action.prepared.tool not in _KNOWLEDGE_TOOLS:
            return None
        async with self._engine.connect() as connection:
            found, workspace = await run_workspace(connection, scope, action.prepared.call_key[0])
        if not found:
            return None
        return PgvectorRetriever(KnowledgeStore(self._engine), index=self.index, embedder=self.embedder,
                                 floor=self.floor, readable=Readable(workspace, ids), keyword=self.keyword)


async def workspace_sources(connection, scope, workspace_id):
    """((index, source id, name), ...) of one workspace's ready sources: what the designer may list."""
    rows = (await connection.execute(select(sources.c.index_name, sources.c.source_id, sources.c.source).where(
        sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id,
        sources.c.workspace_id == workspace_id, sources.c.status == 'ready').order_by(
        sources.c.index_name, sources.c.source, sources.c.source_id).limit(MAX_WORKSPACE_SOURCES))).all()
    return tuple((index, source_id, name) for index, source_id, name in rows)


async def workspace_source_facts(connection, scope, workspace_id):
    """R7b (STUDY-2026-11 7.1): `workspace_sources` with the size of each source, for the designer: ((index, source id, name, facts), ...)
    where `facts` is {'kind', 'chars' (the anatomy's, None without one), 'chunks', 'card' (the list_knowledge card's bounded fields,
    None without an anatomy), 'model' (the embedding model the source's index is pinned to)}. The same scoped read, in the same
    order and bound; the anatomy never crosses whole (`card_fields`)."""
    from agentogami.capabilities.knowledge.structured_read import card_anatomy, card_fields
    rows = (await connection.execute(select(sources.c.index_name, sources.c.source_id, sources.c.source, sources.c.kind,
        card_fields()).where(sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id,
        sources.c.workspace_id == workspace_id, sources.c.status == 'ready').order_by(
        sources.c.index_name, sources.c.source, sources.c.source_id).limit(MAX_WORKSPACE_SOURCES))).all()
    chunks, models = {}, {}
    if rows:
        # The embedding model each index is pinned to, so add_knowledge gives the agent that model's role
        models = dict((await connection.execute(select(indexes.c.name, indexes.c.model_id).where(
            indexes.c.client_id == scope.client_id, indexes.c.tenant_id == scope.tenant_id,
            indexes.c.name.in_(sorted({row[0] for row in rows}))))).all())
        chunks = {(index, source_id): count for index, source_id, count in (await connection.execute(select(
            chunk_rows.c.index_name, chunk_rows.c.source_id, func.count()).where(
            chunk_rows.c.client_id == scope.client_id, chunk_rows.c.tenant_id == scope.tenant_id,
            chunk_rows.c.source_id.in_([row[1] for row in rows])).group_by(
            chunk_rows.c.index_name, chunk_rows.c.source_id))).all()}
    found = []
    for index, source_id, name, kind, raw in rows:
        card = card_anatomy(raw)
        found.append((index, source_id, name, {'kind': kind, 'chars': None if card is None else card['chars'],
                                                'chunks': int(chunks.get((index, source_id), 0)), 'card': card,
                                                'model': models.get(index)}))
    return tuple(found)


async def pin_facts(connection, scope, workspace_id, wanted):
    """{source id: {'sha256', 'pin_tokens'}} for the ready sources of `workspace_id` whose id or exact name is in `wanted` (the
    names a designer batch pins): the stored content hash, and the estimated tokens of the block the agent would be shown
    (`retrieval.pinned.document_tokens`), None when the source is too long to read whole. A source of another workspace is never
    read here, so the designer refuses it as not its own (`brain_designer_ops.pinned_sources`)."""
    from agentogami.capabilities.knowledge import structured_read
    from agentogami.capabilities.retrieval.pinned import document_tokens
    wanted = sorted({str(item) for item in wanted if isinstance(item, str) and item})
    if not wanted:
        return {}
    rows = (await connection.execute(select(sources.c.index_name, sources.c.source_id, sources.c.content_sha256).where(
        sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id,
        sources.c.workspace_id.is_not_distinct_from(workspace_id), sources.c.status == 'ready',
        sources.c.source_id.in_(wanted) | sources.c.source.in_(wanted)).order_by(sources.c.source_id)
        .limit(MAX_WORKSPACE_SOURCES))).all()
    found = {}
    for index, source_id, sha in rows:
        documents = await structured_read.pinned_documents(connection, scope, index, Readable(workspace_id, (source_id,)),
                                                           ((source_id, sha),))
        for document in documents:
            found[source_id] = {'sha256': sha, 'pin_tokens': document_tokens(document) if document.complete else None}
    return found


async def agent_knowledge_refs(connection, *, scope, workspace_id, spec):
    """The 04.97 test-world `knowledge_refs` of exactly the sources `spec` may read in `workspace_id`.

    One ref per readable ready source of the spec's local retrieval index, in the shape and order
    `hosts/test_world_knowledge.validate_refs` checks (index_name, source_id, content_sha256, chunk_count, byte_count),
    measured with the same `knowledge_bytes_expression` the world copy compares. A customer agent without a list, a spec
    without retrieval and a source of another workspace give nothing. `validate_refs` refuses more than its bounds.

    `workspace_id` must be the verified workspace of the run the pins are for (its origin, `read_origin` /
    `verified_workspace`, or the host-bound workspace of the quality request), never a model argument or a session
    spelling; None is a run outside any workspace. The residue marker '' is refused."""
    from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression, validate_refs
    if workspace_id is not None and (type(workspace_id) is not str or not workspace_id):
        raise ValueError('knowledge refs name a verified workspace or none')
    config = spec.capabilities.get('retrieval')
    ids = spec_source_ids(spec)
    if config is None or ids == ():
        return ()
    index = config['index']
    found = select(sources.c.source_id, sources.c.content_sha256).where(
        sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id, sources.c.index_name == index,
        sources.c.workspace_id.is_not_distinct_from(workspace_id), sources.c.status == 'ready')
    if ids is not None:
        found = found.where(sources.c.source_id.in_(ids))
    refs = []
    for source_id, content_sha256 in (await connection.execute(found.order_by(sources.c.source_id))).all():
        count, size = (await connection.execute(select(func.count(), knowledge_bytes_expression()).select_from(
            chunk_rows).where(chunk_rows.c.client_id == scope.client_id, chunk_rows.c.tenant_id == scope.tenant_id,
            chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id))).one()
        refs.append({'index_name': index, 'source_id': source_id, 'content_sha256': content_sha256,
                     'chunk_count': int(count), 'byte_count': int(size)})
    return validate_refs(refs)


# Live round 3 (2026-11-18, uc06 on Haiku 5.5): a test world that pins none of the documents a built agent reads can never give a
# result for a case that needs one: the world's retriever refuses an index it does not hold (`WorldKnowledgeNotPinned`), the case's
# run fails, and 197 runs were spent before anyone read why. The platform refuses such a world where it is first knowable (the stage
# of a fixture once a build is committed, the approval, the self-test's own admission) with this text.
WORLD_PINS_LISTED_MAX = 12   # NET-NEW: refs a refusal prints (about 200 bytes each); more are named by count and get_sample_world


async def required_world_refs(connection, principal, workspace_id, manifest):
    """The `knowledge_refs` a test world must pin for the committed build `manifest` (`committed_build_keys`' manifest): exactly the
    sources the built agent may read in `workspace_id` (`agent_knowledge_refs`); () when it reads none (no retrieval capability, a
    customer agent with no list, no ready source, or more than `validate_refs` allows, which no world can pin: no claim then)."""
    from agentogami.contracts import AgentSpec, TenantScope
    try:
        return await agent_knowledge_refs(connection, scope=TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id),
                                          workspace_id=workspace_id, spec=AgentSpec.model_validate(manifest['spec']))
    except ValueError:
        return ()


def unpinned_world_text(refs, *, head, then):
    """The named refusal of a test world that pins no document though the built agent reads `refs`: which argument is empty, what the
    cases would end in, the way to fix it (the refs it can copy, or get_sample_world, which carries them once the build exists) and
    `then` (what to do afterwards). `head` opens the sentence ('quality fixture', 'evaluation: the test world')."""
    import json
    count = len(refs)
    shown = (f', or copy exactly these knowledge_refs: {json.dumps([dict(ref) for ref in refs], separators=(",", ":"), sort_keys=True)}'
             if count <= WORLD_PINS_LISTED_MAX else f' (the {count} documents are too many to list here; get_sample_world returns all of them)')
    return (f"{head} pins no documents (knowledge_refs is empty), but the built agent reads {count} document{'s' if count != 1 else ''} "
            "and its self-test searches them in this test world: every case that needs a document would end without a result, "
            "which is a fault of the test world, not of the agent. Put the built agent's documents in knowledge_refs: call "
            "get_sample_world (the build exists now, so its made-up world already carries them) and stage_quality_fixture that "
            f"fixture as it is{shown}. {then}")


# Review of 03cd893f (Critical 1): a self-test runs only on a world published under the current build approval, and that approval
# publishes the FIRST fixture version of a build only (QualityService.publish: "already published under this build approval"). A
# corrected world after the first is published with publish_quality_change (kind fixture), on the client's own card.
WORLD_RECOVERY = ('Then publish it with publish_quality_change (kind fixture): a later test world of a build is published on the '
                  "client's own card, so tell the client in one sentence why the card is coming. After the client approves it, call "
                  f'eval_run again, or the client presses "{BUTTONS["rerun"].words}" on {place("test_report")}.')


async def world_pin_facts(kernel, products, principal, workspace_id, *, fixture_pin=None):
    """(pins, reads) for the committed build of `workspace_id`: how many knowledge refs its test world pins (`fixture_pin` =
    (version_id, sha256) of the world a report ran on; None: the workspace's CURRENT test world) and the refs the build reads
    (`required_world_refs`); None when either cannot be read (no build, no world, an unreadable record): never a guess. A projection
    for the status line and `read_agent_quality`; the admission decides on its own reads."""
    import asyncio
    import logging
    try:
        from agentogami.capabilities.quality.models import QualityScope
        from agentogami.capabilities.quality.store import read_approved_fixture
        from agentogami.hosts.build_approval import committed_build_keys, returned_builds
        from agentogami.hosts.build_task import current_fixture_pin
        found = await asyncio.to_thread(committed_build_keys, products, principal, workspace_id, client_root=kernel.client.root)
        if found is None:
            return None
        scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=workspace_id,
                             subject_id=principal.subject_id)
        async with kernel.host.engine.connect() as conn:
            if fixture_pin is None:
                pin = await current_fixture_pin(conn, scope, await asyncio.to_thread(returned_builds, products, principal, workspace_id))
                if pin is None:
                    return None
                fixture_pin = (pin.version_id, pin.sha256)
            world = await read_approved_fixture(conn, scope, *fixture_pin)
            reads = await required_world_refs(conn, principal, workspace_id, found[1])
        return len(world.payload.knowledge_refs), tuple(reads)
    except Exception:   # noqa: BLE001 - a projection: said as unread, never the reason a status line is missing
        logging.getLogger(__name__).warning("test world pin facts unavailable", exc_info=True)
        return None
