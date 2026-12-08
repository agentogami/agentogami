"""The improved pipeline is the DEFAULT for every new build and rebuild.

A scripted brain, on the packaged brain client and its own deploy file, designs a fresh agent from a document the client uploaded,
on the real host. The client ticks the document for the index Studio's knowledge card names (the designer route, as Studio does),
so nothing in the test picks the index. It must get every part of the new pipeline with no option set:

- the index is the brain's new one, `client-knowledge-m3`, created at bge-m3's fixed 1,024 dimensions, and every embedding request
  asks `baai/bge-m3` with no `dimensions`;
- the source has an anatomy and its chunks are structure chunks (each in a section, with its span);
- the draft reads that index with `tools` set by the host (R7b) and the `embedding` role of that index's model.

The same workspace also holds a document read before the switch, in `client-knowledge` (text-embedding-3-small). The brain's first
batch lists it, and that draft gets the old model's role; its second batch moves to the new document and gets bge-m3 with it.

Real kernel, routes, composer, run loop and pgvector store; the model and the embedding route are one offline transport. No live
model, no network.
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for
from sqlalchemy import select

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows, indexes, selected_source_id, sources
from agentogami.contracts import TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from brain import designer_ops as ops
from brain.kernel import BRAIN_EMBEDDING_MODEL, BRAIN_KNOWLEDGE_INDEX, LEGACY_KNOWLEDGE_INDEX
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool

pytestmark = pytest.mark.postgres
OLD_DOCUMENT = 'rules-2025.md'
SIZES = {'baai/bge-m3': 1024, 'openai/text-embedding-3-small': 1536}
DOCUMENT = ('rules.md', '# Leave rules\n\n## Annual leave\n\nStaff have 26 days of annual leave a year.\n\n'
                        '## Sick leave\n\nA sick day needs a note after three days.\n')


class Wire(httpx.AsyncBaseTransport):
    """Embeddings answer a constant vector of the asked model's own size (an unknown model fails the request); the rest is
    the scripted brain."""

    def __init__(self, model):
        self.model, self.embedded = model, []

    @property
    def requests(self):
        return self.model.requests

    async def handle_async_request(self, request):
        if not request.url.path.endswith('/embeddings'):
            return await self.model.handle_async_request(request)
        payload = json.loads(request.content)
        self.embedded.append(payload)
        size = SIZES[payload['model']]
        return httpx.Response(200, json={'object': 'list', 'model': payload['model'], 'data': [
            {'object': 'embedding', 'index': n, 'embedding': [1.0] + [0.0] * (size - 1)} for n in range(len(payload['input']))],
            'usage': {'prompt_tokens': 7, 'total_tokens': 7}})


async def seed_old_document(kernel, wid):
    """A document this workspace read before the switch: in `client-knowledge`, pinned to text-embedding-3-small at 1,536."""
    scope, store = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1'), KnowledgeStore(kernel.host.engine)
    old = 'openai/text-embedding-3-small'
    await store.create_index(LEGACY_KNOWLEDGE_INDEX, scope=scope, model_id=old, dimensions=1536)
    await store.replace_source(LEGACY_KNOWLEDGE_INDEX, selected_source_id({'kind': 'documents', 'workspace_id': wid}, OLD_DOCUMENT),
        scope=scope, kind='document', source=OLD_DOCUMENT, content_sha256='1' * 64, workspace_id=wid,
        chunks=[KnowledgeChunk('old-chunk-1', 'Staff had 24 days of leave.', EmbeddingVector(old, 1536, (1.0,) + (0.0,) * 1535))])


def test_a_fresh_design_gets_the_bge_m3_index_the_anatomy_structure_chunks_and_tools_by_default(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    assert client.spec.models['embedding'].model == BRAIN_EMBEDDING_MODEL == 'openrouter:baai/bge-m3'
    products = ProductServices(tmp_path / 'default-design-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    job, seen = {}, {}

    old_design = ToolCall('propose_agent_ops', {'ops': [
        {'op': 'set_purpose', 'text': 'Answer staff questions about the leave rules.', 'evidence': say()},
        {'op': 'add_knowledge', 'index': LEGACY_KNOWLEDGE_INDEX, 'sources': [OLD_DOCUMENT],
         'evidence': {'kind': 'page', 'text': OLD_DOCUMENT}}]})

    async def design(_):
        """The brain's second batch, after the ingest: the index the client's reading went into, and the document by name."""
        seen['old_draft'] = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH)).spec
        return ToolCall('propose_agent_ops', {'ops': [
            # Rules.md is another upload than rules-2025.md, so the old one leaves on the client's own words naming it
            {'op': 'add_knowledge', 'index': job['index'], 'sources': [DOCUMENT[0]],
             'evidence': {'kind': 'client_words', 'text': 'the new rules replace rules 2025'}}]})

    wire = Wire(CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}), ToolCall('ingest_document', job),
                                              old_design, design, Text('Drafted.')]))

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=wire) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                await seed_old_document(kernel, wid)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    card = await api.get(f'/api/workspaces/{wid}/designer/knowledge', headers=_headers())
                    assert card.status_code == 200, card.text
                    index = card.json()['index']          # what Studio ticks the upload for
                    upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=_headers(),
                                            files=[('files', (DOCUMENT[0], DOCUMENT[1].encode(), 'text/markdown'))])
                    assert upload.status_code == 201, upload.text
                    artifact = upload.json()[0]['artifact_ref']
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                             json={'input': f'{WORDS}. Please design it; the new rules replace rules 2025.',
                                                       'request_key': 'fresh-design'})
                    assert started.status_code == 202, started.text
                    ticked = await api.post('/api/knowledge/selections/documents', headers=_headers(),
                                            json={'index': index, 'run_id': started.json()['run_id'], 'artifact_id': artifact})
                    assert ticked.status_code == 200, ticked.text
                    job.update(index=index, selection=ticked.json()['job_id'], artifact_id=artifact)
                    [lease] = await kernel.runtime._claim_for_worker('fresh-design', 1)
                    await kernel.runtime.execute(lease)
                    async with kernel.host.engine.connect() as conn:
                        seen['indexes'] = {row[0]: (row[1], row[2]) for row in (await conn.execute(
                            select(indexes.c.name, indexes.c.model_id, indexes.c.dimensions))).all()}
                        seen['sources'] = (await conn.execute(select(sources.c.index_name, sources.c.source_id, sources.c.anatomy)
                            .where(sources.c.workspace_id == wid, sources.c.index_name == BRAIN_KNOWLEDGE_INDEX))).all()
                        seen['chunks'] = (await conn.execute(select(chunk_rows.c.model_id, chunk_rows.c.dimensions,
                            chunk_rows.c.section_id, chunk_rows.c.start_char, chunk_rows.c.end_char).where(
                            chunk_rows.c.index_name == BRAIN_KNOWLEDGE_INDEX))).all()
    on_the_host(brain_client, scenario())

    assert job['index'] == BRAIN_KNOWLEDGE_INDEX == 'client-knowledge-m3'
    assert seen['indexes'] == {'client-knowledge-m3': ('baai/bge-m3', 1024),
                               'client-knowledge': ('openai/text-embedding-3-small', 1536)}, 'a new index at bge-m3\'s own size'
    # The first batch, on the document read before the switch: the old index with the old model's role (R7b still sets `basic`
    # for a new design; the reading tools answer "unstructured" for a source without an anatomy).
    assert seen['old_draft']['capabilities']['retrieval']['index'] == 'client-knowledge'
    assert seen['old_draft']['models']['embedding']['model'] == 'openrouter:openai/text-embedding-3-small'
    assert wire.embedded and all(item['model'] == 'baai/bge-m3' and 'dimensions' not in item for item in wire.embedded)
    [(index, source_id, anatomy)] = seen['sources']
    assert index == 'client-knowledge-m3' and anatomy is not None and anatomy['sections'], 'the anatomy is built'
    assert seen['chunks'] and all(row[:2] == ('baai/bge-m3', 1024) for row in seen['chunks'])
    assert all(row[2] is not None and row[3] is not None and row[4] > row[3] for row in seen['chunks']), 'structure chunks'
    state = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
    retrieval = dict(state.spec['capabilities']['retrieval'])
    # The brain named no pin and the fresh document is short, so it is carried whole by default (bound to its stored hash)
    [pin] = retrieval.pop('pinned')
    assert pin['source'] == source_id and len(pin['sha256']) == 64, pin
    # Every source the agent reads is carried whole and no reason asked for search, so the draft has no search tools
    # (`search: false`, and R7b's `tools` is left out); a design that searches keeps `tools` set by the host as before
    assert retrieval == {'index': 'client-knowledge-m3', 'sources': [source_id], 'search': False}
    assert state.spec['models']['embedding']['model'] == 'openrouter:baai/bge-m3'


def test_a_re_upload_moving_a_document_from_the_old_index_is_marked_and_a_repeat_in_the_current_index_is_not(brain_api_db, brain_client, tmp_path):
    """production run_e491d96c ('s re-index): the same files in `client-knowledge`, uploaded again for the current index, were
    taken for already read and stayed `selected`. The host marks each selection whose file is only in the older index; a file already in
    the current index is a real repeat and a new file moves nothing."""
    from tests.hosts.test_brain_connection_services import on_the_host
    from tests.hosts.test_brain_intake_tools_native import results
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'move-workspaces')
    wid = products.create(_who(settings.client_id))
    seen = {}
    model = CensusTransport('anthropic', [ToolCall('get_page_selection', {}), Text('Asked.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=Wire(model)) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                await seed_old_document(kernel, wid)                # OLD_DOCUMENT is only in the old index
                scope, store = TenantScope(client_id=settings.client_id, tenant_id='t1'), KnowledgeStore(kernel.host.engine)
                current = 'baai/bge-m3'
                await store.create_index(BRAIN_KNOWLEDGE_INDEX, scope=scope, model_id=current, dimensions=1024)
                for index, model_id, size in ((LEGACY_KNOWLEDGE_INDEX, 'openai/text-embedding-3-small', 1536), (BRAIN_KNOWLEDGE_INDEX, current, 1024)):
                    await store.replace_source(index, f'both-{index}', scope=scope, kind='document', source='both.md', content_sha256='2' * 64,
                        workspace_id=wid, chunks=[KnowledgeChunk(f'both-{index}-1', 'Both.', EmbeddingVector(model_id, size, (1.0,) + (0.0,) * (size - 1)))])
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                             json={'input': 'Read them', 'request_key': 'move-1'})
                    assert started.status_code == 202, started.text
                    for name in (OLD_DOCUMENT, 'both.md', 'new.md'):
                        upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=_headers(),
                                                files=[('files', (name, b'# Rules\n\nStaff have 26 days.\n', 'text/markdown'))])
                        assert upload.status_code == 201, upload.text
                        ticked = await api.post('/api/knowledge/selections/documents', headers=_headers(), json={
                            'index': BRAIN_KNOWLEDGE_INDEX, 'run_id': started.json()['run_id'], 'artifact_id': upload.json()[0]['artifact_ref']})
                        assert ticked.status_code == 200, ticked.text
                        seen[name] = ticked.json()['job_id']
                    [lease] = await kernel.runtime._claim_for_worker('move-1', 1)
                    await kernel.runtime.execute(lease)
                    seen['texts'] = results(model)
    on_the_host(brain_client, scenario())
    first = seen['texts'][0]
    offered = {item['selection']: item for item in json.loads(first[first.index('{"selections"'):first.rindex('}') + 1])['selections']}
    assert offered[seen[OLD_DOCUMENT]]['moves_to_current_index'] is True, 'the same file, only in the older index, must be read into this one'
    assert 'moves_to_current_index' not in offered[seen['both.md']], 'already in the current index: a real repeat'
    assert 'moves_to_current_index' not in offered[seen['new.md']], 'a new file moves nothing'


def test_a_removal_of_an_old_index_source_is_seen_and_run_by_the_designer_and_the_source_is_gone(brain_api_db, brain_client, tmp_path):
    """review (finding 2): Studio now lists the legacy `client-knowledge` sources and issues a removal for one. The designer's
    `get_page_selection` read only the new index, so it never saw that removal. It reads every index the cards show, and the removal
    (the designer's own `remove_source` under that selection) deletes the source from the legacy index."""
    from tests.hosts.test_brain_connection_services import on_the_host
    from tests.hosts.test_brain_intake_tools_native import results
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'old-removal-workspaces')
    wid = products.create(_who(settings.client_id))
    old_id = selected_source_id({'kind': 'documents', 'workspace_id': wid}, OLD_DOCUMENT)
    asked, seen = {}, {}
    model = CensusTransport('anthropic', [ToolCall('get_page_selection', {}), ToolCall('remove_source', asked), Text('Removed.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=Wire(model)) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                store = KnowledgeStore(kernel.host.engine)
                await seed_old_document(kernel, wid)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    card = (await api.get(f'/api/workspaces/{wid}/designer/knowledge', headers=_headers())).json()
                    assert [(row['source'], row['index']) for row in card['sources']] == [(OLD_DOCUMENT, LEGACY_KNOWLEDGE_INDEX)]
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                             json={'input': 'Remove the old rules', 'request_key': 'old-removal'})
                    assert started.status_code == 202, started.text
                    # A replace names a source of the index the upload goes into only: an old-index name is refused (the Studio
                    # card therefore never offers it, ui/scripts/knowledge-replace.test.mjs), and nothing is selected.
                    replace = await api.post('/api/knowledge/selections/documents', headers=_headers(), json={
                        'index': BRAIN_KNOWLEDGE_INDEX, 'run_id': started.json()['run_id'], 'artifact_id': 'a' * 32,
                        'replaces': OLD_DOCUMENT})
                    seen['replace'] = (replace.status_code, replace.text)
                    removal = await api.post('/api/knowledge/selections/removals', headers=_headers(), json={
                        'index': LEGACY_KNOWLEDGE_INDEX, 'run_id': started.json()['run_id'], 'source': OLD_DOCUMENT})
                    assert removal.status_code == 200, removal.text
                    asked.update(index=LEGACY_KNOWLEDGE_INDEX, selection=removal.json()['job_id'], source_id=old_id)
                    seen['job'] = removal.json()['job_id']
                    [lease] = await kernel.runtime._claim_for_worker('old-removal', 1)
                    await kernel.runtime.execute(lease)
                    seen['texts'] = results(model)
                    scope = TenantScope(client_id=settings.client_id, tenant_id='t1')
                    seen['left'] = await store.own_sources(LEGACY_KNOWLEDGE_INDEX, scope=scope, workspace_id=wid)
    on_the_host(brain_client, scenario())
    assert seen['replace'][0] == 403 and 'unavailable' in seen['replace'][1], seen['replace']   # the host's one uniform refusal
    first = seen['texts'][0]
    offered = json.loads(first[first.index('{"selections"'):first.rindex('}') + 1])['selections']
    assert [(item['selection'], item['index'], item['kind'], item['source_id']) for item in offered] == \
        [(seen['job'], LEGACY_KNOWLEDGE_INDEX, 'remove', old_id)], 'the designer sees the removal of an old-index source'
    assert seen['left'] == [], 'and the source is gone from that index'
