"""Knowledge per workspace and per agent, through the production host.

Real kernel, routes, run loop, pgvector store and governed embedding role; the model and the embedding provider are one
offline transport (test_knowledge_production_wiring's rig). Each behaviour has one plant (see the lane report).

- a search never returns another workspace's passage, and a passage id of another workspace is "not found";
- the same page ingested in two workspaces of one tenant is two sources (neither ingest takes the other's row);
- a customer-facing agent reads only the sources on its list; with no list it reads nothing; an internal agent with no
  list reads its whole workspace (the designer brain's case);
- `agent_knowledge_refs` (the lane's test-world pins) gives exactly the agent's own sources.
"""
import re

import pytest
from sqlalchemy import select

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_knowledge_production_wiring import (DIMENSIONS, INDEX, PAGE, execute, knowledge_rig, last_tool_text,
                                              start_turn, tick)

from agentogami.capabilities.knowledge.store import (UNPROVED_WORKSPACE, KnowledgeChunk, KnowledgeStore, chunk_rows,
                                                   selected_source_id, sources)
from agentogami.contracts import Principal, PrincipalKind, TenantScope
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres


def passages(model):
    return [dict(re.findall(r'(\w+)="([^"]*)"', tag)) for tag in re.findall(r'<passage [^>]*>', last_tool_text(model))]


async def upload_and_ingest(api, kernel, wid, name, text, key):
    """The client uploads one document to the workspace's Design chat and ticks it; the designer run ingests it."""
    upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=ALICE,
                            files=[('files', (name, text.encode(), 'text/markdown'))])
    assert upload.status_code == 201, upload.text
    return upload.json()[0]['artifact_ref']


def ingest_documents_script(jobs):
    """One designer run per document: ingest it, then answer."""
    replies = []
    for job in jobs:
        replies += [ToolCall('ingest_document', job), Text('Indexed')]
    return CensusTransport('anthropic', replies)


async def ingest_into(api, kernel, wid, documents, jobs, key):
    """Each (name, text) of `documents` becomes one complete ingest job of a run in workspace `wid`."""
    for number, (name, text) in enumerate(documents):
        artifact = await upload_and_ingest(api, kernel, wid, name, text, key)
        run_id = await start_turn(api, wid, f'{key}-{number}')
        ticked = await api.post('/api/knowledge/selections/documents', headers=ALICE,
                                json={'index': INDEX, 'run_id': run_id, 'artifact_id': artifact})
        assert ticked.status_code == 200, ticked.text
        jobs[len([job for job in jobs if job])].update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
        await execute(kernel)
        job = await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})
        assert job.json()['state'] == 'complete', job.text


async def owned_chunks(kernel, scope, wid):
    """{source name: [chunk ids]} of one workspace's sources, read from the store (server truth)."""
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(sources.c.source, chunk_rows.c.chunk_id).join(chunk_rows,
            (chunk_rows.c.client_id == sources.c.client_id) & (chunk_rows.c.tenant_id == sources.c.tenant_id)
            & (chunk_rows.c.index_name == sources.c.index_name) & (chunk_rows.c.source_id == sources.c.source_id)).where(
            sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id,
            sources.c.workspace_id == wid))).all()
    found = {}
    for name, chunk in rows:
        found.setdefault(name, []).append(chunk)
    return found


async def source_ids(kernel, scope, wid):
    async with kernel.host.engine.connect() as conn:
        return dict((await conn.execute(select(sources.c.source, sources.c.source_id).where(
            sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id,
            sources.c.workspace_id == wid))).all())


def second_workspace(tmp_path, settings_client_id):
    actor = Principal(client_id=settings_client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
                      scopes=frozenset({'tools.read', 'workspace.propose'}))
    return ProductServices(tmp_path / 'workspaces').create(actor)


def test_search_and_fetch_never_return_another_workspaces_passage(api_db, tmp_path):
    """d-faq evidence: a passage of another workspace's copy of bakery-faq.md came back from the shared tenant index."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        jobs = [{}, {}]
        async with serve(ingest_documents_script(jobs)) as (api, kernel, wire):
            other = second_workspace(tmp_path, kernel.host.settings.client_id)
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            await ingest_into(api, kernel, wid, [('bakery-faq.md', '# Bakery\n\nOurs opens at seven.')], jobs, 'mine')
            await ingest_into(api, kernel, other, [('bakery-faq.md', '# Bakery\n\nTheirs opens at nine.')], jobs, 'theirs')
            seen['mine'], seen['theirs'] = await owned_chunks(kernel, scope, wid), await owned_chunks(kernel, scope, other)
        [mine] = seen['mine']['bakery-faq.md']
        [theirs] = seen['theirs']['bakery-faq.md']
        search = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': 'bakery opens', 'top_k': 5}),
                                               Text('Found'), ToolCall('fetch_passage', {'passage_id': theirs}),
                                               Text('Read'), ToolCall('fetch_passage', {'passage_id': mine}), Text('Read')])
        async with serve(search) as (api, kernel, wire):
            await start_turn(api, wid, 'search')
            await execute(kernel)
            seen['search'] = passages(search)
            await start_turn(api, wid, 'fetch-theirs')
            await execute(kernel)
            seen['fetch_theirs'] = last_tool_text(search)
            await start_turn(api, wid, 'fetch-mine')
            await execute(kernel)
            seen['fetch_mine'] = last_tool_text(search)
    on_the_host(root, scenario())
    assert [item['id'] for item in seen['search']] == [seen['mine']['bakery-faq.md'][0]]
    assert 'Passage not found' in seen['fetch_theirs'] and 'nine' not in seen['fetch_theirs']
    assert 'seven' in seen['fetch_mine']


def test_the_same_page_in_two_workspaces_is_two_sources(api_db, tmp_path):
    """Before the second workspace's ingest of the same URL found the first's row 'unchanged' and owned nothing."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        first, second = {}, {}
        model = CensusTransport('anthropic', [ToolCall('ingest_pages', first), Text('Indexed'),
                                              ToolCall('ingest_pages', second), Text('Indexed')])
        async with serve(model) as (api, kernel, wire):
            other = second_workspace(tmp_path, kernel.host.settings.client_id)
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            for workspace, selected, key in ((wid, first, 'first'), (other, second, 'second')):
                run_id = await start_turn(api, workspace, key)
                ticked = await tick(api, run_id, [PAGE])
                assert ticked.status_code == 200, ticked.text
                selected.update(index=INDEX, selection=ticked.json()['job_id'], urls=[PAGE])
                await execute(kernel)
            seen['ids'] = {workspace: await source_ids(kernel, scope, workspace) for workspace in (wid, other)}
            seen['other'] = other
            # L5: a write can never move a source into another workspace (the index row lock serializes it)
            with pytest.raises(ValueError, match='belongs to another workspace'):
                await KnowledgeStore(kernel.host.engine).replace_source(INDEX, seen['ids'][wid][PAGE], scope=scope,
                    kind='page', source=PAGE, content_sha256='7' * 64, workspace_id=other, chunks=[])
    on_the_host(root, scenario())
    mine, theirs = seen['ids'][wid], seen['ids'][seen['other']]
    assert set(mine) == set(theirs) == {PAGE} and mine[PAGE] != theirs[PAGE]
    assert mine[PAGE] == selected_source_id({'kind': 'pages', 'workspace_id': wid}, PAGE)


def test_ingest_stores_the_keyword_terms_computed_off_the_loop(api_db, tmp_path, monkeypatch):
    """R1: `_publish` hands the store each chunk's lexical literal, built in its own thread step before any lock is taken;
    the stored value is the analyzer's terms with positions, so a Persian spelling with a half-space is found by its joined form."""
    import threading
    from sqlalchemy import Text, cast
    from agentogami.capabilities.knowledge import lexical
    from agentogami.hosts import knowledge as hosts_knowledge
    threads = []
    original = hosts_knowledge.lexical_literals

    def spy(texts):
        threads.append(threading.current_thread() is threading.main_thread())
        return original(texts)
    monkeypatch.setattr(hosts_knowledge, 'lexical_literals', spy)
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        jobs = [{}]
        async with serve(ingest_documents_script(jobs)) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            await ingest_into(api, kernel, wid, [('policy.md', '# Policy\n\nفناوری‌های نوین تا سال ۲۰۳۰ NSTC')], jobs, 'fa')
            async with kernel.host.engine.connect() as conn:
                seen['rows'] = (await conn.execute(select(cast(chunk_rows.c.lexical, Text)).where(
                    chunk_rows.c.client_id == scope.client_id, chunk_rows.c.tenant_id == scope.tenant_id))).scalars().all()
    on_the_host(root, scenario())
    [literal] = seen['rows']
    held = {term for term in (item.rsplit(':', 1)[0].strip("'") for item in literal.split())}
    assert {'فناوری', 'نوین', '2030', 'nstc', 'policy'} <= held, held
    assert threads and not any(threads), 'the analysis ran on the event loop thread'
    assert lexical.tokens('فناوری‌های') and 'فناوری' in held


class OfflineEmbedder:
    """The governed embedding role's offline stand-in: the rig's constant vector."""
    async def embed(self, texts):
        from agentogami.kernel.gateway.embeddings import EmbeddingVector
        return [EmbeddingVector('embed-test', DIMENSIONS, (1.0,) + (0.0,) * (DIMENSIONS - 1)) for _ in texts]


async def scoped_call(retriever, run_id, call, *args, tool='search_knowledge', **kwargs):
    """`retriever.<call>` inside one dispatched knowledge call of `run_id` (the AuthorizedAction dispatch sets)."""
    from types import SimpleNamespace
    from agentogami.kernel.dispatch.capability import _authorized
    with _authorized(SimpleNamespace(prepared=SimpleNamespace(tool=tool, call_key=(run_id, 'call-1')))):
        return await getattr(retriever, call)(*args, **kwargs)


def test_a_customer_agent_reads_only_its_listed_sources_and_nothing_without_a_list(api_db, tmp_path):
    """a-acme evidence: staff-only documents were in reach of the customer helper.

    The ingest is the production host's; the reads are the host's own retrieval port as compose binds it to an agent
    (`LocalRetrieval.for_audience`, then the descriptor's `with_sources` with the spec's list), inside a dispatched call
    of a run of that workspace. The designed-agent journey through the kernel is test_knowledge_scope_designer."""
    from agentogami.capabilities.retrieval.descriptor import _with_sources
    from agentogami.hosts.knowledge_wiring import LocalRetrieval
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        jobs = [{}, {}]
        async with serve(ingest_documents_script(jobs)) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            await ingest_into(api, kernel, wid, [('menu.md', '# Menu\n\nBread costs two coins.'),
                ('staff-wages.md', '# Staff wages\n\nBread bakers earn ten coins.')], jobs, 'docs')
            ids, chunks = await source_ids(kernel, scope, wid), await owned_chunks(kernel, scope, wid)
            async with kernel.host.engine.connect() as conn:
                [run_id] = (await conn.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.workspace_id == wid).limit(1))).scalars().all()

            def agent(audience, listed=None):
                port = LocalRetrieval(kernel.host.engine).for_audience(audience)
                return _with_sources(port.for_index(INDEX, embedder=OfflineEmbedder()), listed).with_cosine_floor(0.0)

            async def names(retriever):
                return sorted(hit.source for hit in await scoped_call(retriever, run_id, 'search', 'bread coins',
                                                                       scope=scope, top_k=5))
            customer = agent('customer', (ids['menu.md'],))
            seen['listed'] = await names(customer)
            seen['fetch_staff'] = await scoped_call(customer, run_id, 'fetch', chunks['staff-wages.md'][0],
                                                    scope=scope, tool='fetch_passage')
            seen['fetch_menu'] = await scoped_call(customer, run_id, 'fetch', chunks['menu.md'][0],
                                                   scope=scope, tool='fetch_passage')
            seen['unlisted'] = await names(agent('customer'))
            seen['empty_list'] = await names(agent('internal', ()))
            seen['internal'] = await names(agent('internal'))
            seen['outside_dispatch'] = await agent('internal').search('bread coins', scope=scope, top_k=5)
    on_the_host(root, scenario())
    assert seen['listed'] == ['menu.md (chunk 1 of 1)']
    assert seen['fetch_staff'] is None and seen['fetch_menu'].source == 'menu.md (chunk 1 of 1)'
    assert seen['unlisted'] == [], 'a customer agent with no list reads nothing (fail closed)'
    assert seen['empty_list'] == [], 'an empty list reads nothing, whoever the agent serves'
    assert seen['internal'] == ['menu.md (chunk 1 of 1)', 'staff-wages.md (chunk 1 of 1)'], 'staff side: whole workspace'
    assert seen['outside_dispatch'] == [], 'no dispatched call, no run, no workspace: nothing'


def test_agent_knowledge_refs_pin_exactly_the_agents_own_sources(api_db, tmp_path):
    """lane: the test world's knowledge_refs come from the agent's own sources, in validate_refs' shape."""
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.knowledge_scope import agent_knowledge_refs
    from agentogami.hosts.test_world_knowledge import validate_refs
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        jobs = [{}, {}, {}]
        async with serve(ingest_documents_script(jobs)) as (api, kernel, wire):
            other = second_workspace(tmp_path, kernel.host.settings.client_id)
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            await ingest_into(api, kernel, wid, [('menu.md', '# Menu\n\nBread.'), ('staff.md', '# Staff\n\nWages.')],
                              jobs, 'mine')
            await ingest_into(api, kernel, other, [('menu.md', '# Menu\n\nTheirs.')], jobs, 'theirs')
            ids, theirs = await source_ids(kernel, scope, wid), await source_ids(kernel, scope, other)

            def spec(audience, listed=None):
                config = {'index': INDEX, **({} if listed is None else {'sources': listed})}
                return AgentSpec.model_validate({'spec_version': 1, 'name': 'a', 'version': '1', 'profile': 'assist',
                    'audience': audience, 'models': {'main': {'model': 'p:m', 'max_output_tokens': 10}},
                    'instructions': 'x', 'capabilities': {'retrieval': config}})
            async with kernel.host.engine.connect() as conn:
                seen['listed'] = await agent_knowledge_refs(conn, scope=scope, workspace_id=wid,
                    spec=spec('customer', [ids['menu.md'], theirs['menu.md']]))
                seen['none'] = await agent_knowledge_refs(conn, scope=scope, workspace_id=wid, spec=spec('customer'))
                seen['internal'] = await agent_knowledge_refs(conn, scope=scope, workspace_id=wid, spec=spec('internal'))
            seen['ids'] = ids
    on_the_host(root, scenario())
    [ref] = seen['listed']
    assert ref['source_id'] == seen['ids']['menu.md'] and ref['index_name'] == INDEX and ref['chunk_count'] == 1
    assert ref['byte_count'] > 0 and validate_refs(seen['listed']) == seen['listed']
    assert seen['none'] == ()
    assert {item['source_id'] for item in seen['internal']} == set(seen['ids'].values())


def vector():
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    return EmbeddingVector('embed-test', DIMENSIONS, (1.0,) + (0.0,) * (DIMENSIONS - 1))


@pytest.mark.parametrize('audience', ['customer', 'internal'])
def test_compose_binds_each_specs_own_audience(api_db, tmp_path, audience):
    """M1 (review R4/R5): a spec with search and no list, assembled by the real composer, in its own workspace: a
    customer-facing agent reads nothing, an internal one reads that workspace. Binding every spec as internal turns the
    customer case red."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('retrieval',), audience=audience)
    seen = {}

    async def scenario():
        model = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': 'returns', 'top_k': 5}), Text('ok')])
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            store = KnowledgeStore(kernel.host.engine)
            await store.create_index(INDEX, scope=scope, model_id='embed-test', dimensions=DIMENSIONS)
            await store.replace_source(INDEX, selected_source_id({'kind': 'pages', 'workspace_id': wid}, PAGE),
                scope=scope, kind='page', source=PAGE, content_sha256='6' * 64, workspace_id=wid,
                chunks=[KnowledgeChunk('own-chunk', 'OWNWORKSPACETEXT returns.', vector())])
            await start_turn(api, wid, 'compose-search')
            await execute(kernel)
            seen['text'] = last_tool_text(model)
    on_the_host(root, scenario())
    assert ('OWNWORKSPACETEXT' in seen['text']) is (audience == 'internal'), seen['text'][-300:]


def test_a_run_outside_any_workspace_reads_only_the_unattributed_copy_of_its_listed_ids(api_db, tmp_path):
    """M3 (review R1/R2), the delivered read path: a run with no workspace (a delivered project's chat) whose agent lists
    the exported source ids reads the copy `agentogami knowledge load` stored (workspace NULL, same id), and never the
    workspace-stamped row with that same id."""
    from agentogami.capabilities.retrieval.descriptor import _with_sources
    from agentogami.hosts.knowledge_wiring import LocalRetrieval
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        selected = {}
        model = CensusTransport('anthropic', [ToolCall('ingest_pages', selected), Text('Indexed'), Text('Hello')])
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            run_id = await start_turn(api, wid, 'ingest')
            ticked = await tick(api, run_id, [PAGE])
            selected.update(index=INDEX, selection=ticked.json()['job_id'], urls=[PAGE])
            await execute(kernel)
            exported = selected_source_id({'kind': 'pages', 'workspace_id': wid}, PAGE)
            store = KnowledgeStore(kernel.host.engine)
            await store.create_index('delivered', scope=scope, model_id='embed-test', dimensions=DIMENSIONS)
            await store.replace_source('delivered', exported, scope=scope, kind='page', source=PAGE,
                content_sha256='5' * 64, chunks=[KnowledgeChunk('delivered-chunk', 'DELIVEREDTEXT returns.', vector())])
            started = await api.post('/api/sessions/plain-chat/runs', headers=BOB,
                                     json={'input': 'hello', 'request_key': 'plain-1', 'mode': 'work'})
            assert started.status_code == 202, started.text
            plain = started.json()['run_id']
            await execute(kernel)
            async with kernel.host.engine.connect() as conn:
                seen['origin'] = (await conn.execute(select(tables.runs.c.workspace_id).where(
                    tables.runs.c.run_id == plain))).scalar_one()

            def agent(index):
                port = LocalRetrieval(kernel.host.engine).for_audience('customer')
                return _with_sources(port.for_index(index, embedder=OfflineEmbedder()), (exported,)).with_cosine_floor(0)
            for index in ('delivered', INDEX):
                seen[index] = [hit.text for hit in await scoped_call(agent(index), plain, 'search', 'returns',
                                                                     scope=scope, top_k=5)]
    on_the_host(root, scenario())
    assert seen['origin'] is None
    assert len(seen['delivered']) == 1 and 'DELIVEREDTEXT' in seen['delivered'][0]
    assert seen[INDEX] == [], 'a run outside any workspace never reads a workspace-stamped source'


def test_unproved_legacy_residue_is_read_by_no_run(api_db, tmp_path):
    """H1 (review R3): a legacy source some job named but no single owner was proved for carries 0037's residue marker,
    and no run reads it: not a plain session outside any workspace (the internal default spec, whole 'workspace'), not a
    workspace run. A source no job names (a project's `knowledge load` copy) stays NULL and only the former reads it."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        replies = [ToolCall('search_knowledge', {'query': 'returns', 'top_k': 5}), Text('ok')] * 2
        model = CensusTransport('anthropic', replies)
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            store = KnowledgeStore(kernel.host.engine)
            await store.create_index(INDEX, scope=scope, model_id='embed-test', dimensions=DIMENSIONS)
            await store.replace_source(INDEX, 'legacy-shared', scope=scope, kind='page', source=PAGE,
                content_sha256='4' * 64, workspace_id=UNPROVED_WORKSPACE,
                chunks=[KnowledgeChunk('legacy-chunk', 'LEGACYSECRET returns note.', vector())])
            await store.replace_source(INDEX, 'loaded', scope=scope, kind='page', source=PAGE + '/loaded',
                content_sha256='5' * 64, chunks=[KnowledgeChunk('loaded-chunk', 'LOADEDTEXT returns.', vector())])
            started = await api.post('/api/sessions/bob-plain/runs', headers=BOB,
                                     json={'input': 'search', 'request_key': 'bob-plain-1', 'mode': 'work'})
            assert started.status_code == 202, started.text
            await execute(kernel)
            seen['plain'] = last_tool_text(model)
            await start_turn(api, wid, 'workspace-search')
            await execute(kernel)
            seen['workspace'] = last_tool_text(model)
    on_the_host(root, scenario())
    assert 'LEGACYSECRET' not in seen['plain'] and 'LOADEDTEXT' in seen['plain']
    assert 'LEGACYSECRET' not in seen['workspace'] and 'LOADEDTEXT' not in seen['workspace']


def test_a_buildspec_customer_design_with_knowledge_is_refused_at_build(api_db, tmp_path):
    """M2: a BuildSpec cannot name the sources an agent reads, so a customer agent it turns search on for is refused
    before any card, with the bare reason (no next-step text)."""
    import hashlib
    import json
    from agentogami.contracts import RunIdentity
    from brain.build import build_agent
    from brain.ext.workspace import PreparationRefused
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    from agentogami.kernel.policy import scope_of
    from test_client_export_designed_knowledge import DRAFT, rig
    root, actor, products, serve = rig(api_db, tmp_path)
    wid = products.create(actor)
    seen = {}

    async def scenario():
        async with serve(CensusTransport('anthropic', [Text('Hello')])) as (api, kernel, products_):
            run_id = await start_turn(api, wid, 'design')
            await execute(kernel)
            async with kernel.host.units(scope_of(actor)) as uow:
                run = await uow.runs.get(run_id)
            content = json.dumps(DRAFT)
            products.owned(run.principal, wid).write_file(wid, 'design/proposed-spec.json', content, authority='brain')
            destination = _KernelBuildDestination(products, kernel._spec_routes, run.principal, wid, client=kernel.client)
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                root_run_id=run.root_run_id, parent_run_id=None, segment_id='build', generation=run.generation,
                policy_revision=run.policy_revision)
            with pytest.raises(PreparationRefused) as refused:
                await prepare_write(identity, build_agent.spec, tool_call_id='build', args={'workspace_id': wid,
                    'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
                    context=ClientToolContext(destination))
            seen['reason'] = str(refused.value)
    on_the_host(root, scenario())
    assert seen['reason'].endswith("a customer agent's knowledge needs a source list"), seen['reason']
    assert 'add_knowledge' not in seen['reason'] and 'use ' not in seen['reason']


def test_the_ingest_refuses_a_run_whose_workspace_differs_from_its_selection(monkeypatch):
    """L5: `_same_workspace` fails closed when the writing run's origin is not the selection's workspace."""
    import asyncio
    from types import SimpleNamespace
    from agentogami.contracts import GuardViolation
    from agentogami.hosts import knowledge as module

    async def origin(uow, run_id):
        return SimpleNamespace(workspace_id='ws_bbbbbbbbbbbb')
    monkeypatch.setattr(module, 'read_origin', origin)
    deps = SimpleNamespace(identity=SimpleNamespace(run_id='run-1'))
    with pytest.raises(GuardViolation, match='workspace differs'):
        asyncio.run(module.KnowledgeIngestion._same_workspace(None, deps, {'workspace_id': 'ws_aaaaaaaaaaaa'}))
    with pytest.raises(GuardViolation, match='workspace differs'):
        asyncio.run(module.KnowledgeIngestion._same_workspace(None, deps, {'workspace_id': None}))
    asyncio.run(module.KnowledgeIngestion._same_workspace(None, deps, {'workspace_id': 'ws_bbbbbbbbbbbb'}))
