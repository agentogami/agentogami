"""through the designer: the agent's source list is set by add_knowledge, shown by name on the build card,
built into the approved spec, and still the only thing the built agent reads after a restart.

The packaged brain (internal: it reads its whole workspace) ingests two documents the client uploaded, one for customers
and one staff-only; the designer lists only the customer document. The built agent is customer-facing (the default
audience). Real kernel, routes, composer, build approval and pgvector store; the model and the embedding provider are
one offline transport. No live model, no network.
"""
import json
import re

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for
from sqlalchemy import select

from agentogami.capabilities.knowledge.store import chunk_rows, sources
from brain import designer_ops as ops
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool
from brain.kernel import BRAIN_KNOWLEDGE_INDEX

pytestmark = pytest.mark.postgres
INDEX = BRAIN_KNOWLEDGE_INDEX   # The brain reads new documents into the bge-m3 index
SIZES = {'baai/bge-m3': 1024, 'openai/text-embedding-3-small': 1536}   # each model's own vector size
PURPOSE = 'You answer customer questions about the bakery menu.'
DOCUMENTS = (('menu.md', '# Menu\n\nBread costs two coins.'), ('staff-wages.md', '# Staff wages\n\nBakers earn ten coins.'))


class Wire(httpx.AsyncBaseTransport):
    """One offline wire: embeddings answer a constant vector under the model that was asked for, the rest is scripted."""
    def __init__(self, model):
        self.model = model

    @property
    def requests(self):
        return self.model.requests

    async def handle_async_request(self, request):
        if not request.url.path.endswith('/embeddings'):
            return await self.model.handle_async_request(request)
        payload = json.loads(request.content)
        return httpx.Response(200, json={'object': 'list', 'model': payload['model'], 'data': [
            {'object': 'embedding', 'index': n, 'embedding': [1.0] + [0.0] * (SIZES[payload['model']] - 1)}
            for n in range(len(payload['input']))], 'usage': {'prompt_tokens': 7, 'total_tokens': 7}})


def tool_results(model):
    return [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
            for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']


def test_the_designers_source_list_is_carded_built_and_kept_after_a_restart(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'knowledge-scope-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    jobs, seen = [{}, {}], {}

    async def build_request(_):
        draft = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
        seen['draft'] = draft
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    design = [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': say()},
              # A short document the agent carries whole leaves it no search tools; this test is about what the built
              # agent's search and fetch may read, so the designer chooses search, with its reason, as allows
              {'op': 'add_knowledge', 'index': INDEX, 'sources': ['menu.md'], 'evidence': {'kind': 'page', 'text': 'menu.md'},
               'pinned': [], 'why': 'The menu changes every week; the agent must quote the passage it finds.'}]
    designer = Wire(CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('ingest_document', jobs[0]), ToolCall('ingest_document', jobs[1]),
        ToolCall('propose_agent_ops', {'ops': design}), Text('Drafted.'), build_request, Text('Build complete')]))

    @__import__('contextlib').asynccontextmanager
    async def serve(wire):
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=wire) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    yield api, kernel

    async def run(api, kernel, path, key, text):
        started = await api.post(path, headers=_headers(), json={'input': text, 'request_key': key})
        assert started.status_code == 202, started.text
        return started.json()['run_id']

    async def execute(kernel, worker):
        [lease] = await kernel.runtime._claim_for_worker(worker, 1)
        await kernel.runtime.execute(lease)
        return lease

    async def design_and_build():
        async with serve(designer) as (api, kernel):
            artifacts = []
            for name, text in DOCUMENTS:
                upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=_headers(),
                                        files=[('files', (name, text.encode(), 'text/markdown'))])
                assert upload.status_code == 201, upload.text
                artifacts.append(upload.json()[0]['artifact_ref'])
            run_id = await run(api, kernel, f'/api/sessions/brain:{wid}/runs', 'design', f'{WORDS}. Please design it.')
            for job, artifact in zip(jobs, artifacts):
                ticked = await api.post('/api/knowledge/selections/documents', headers=_headers(),
                                        json={'index': INDEX, 'run_id': run_id, 'artifact_id': artifact})
                assert ticked.status_code == 200, ticked.text
                job.update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
            await execute(kernel, 'designer')
            seen['design_results'] = tool_results(designer)
            assert '"ok": true' in seen['design_results'][-1], seen['design_results']
            chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                   json={'profile': 'act', 'expected_revision': 0})
            assert chosen.status_code == 200, chosen.text
            await run(api, kernel, f'/api/sessions/brain:{wid}/runs', 'build', 'Build it')
            await execute(kernel, 'builder')
            [approval] = (await api.get('/api/approvals', headers=_headers())).json()
            seen['card'] = json.loads(approval['description'])
            decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                                     json={'decision': 'approve', 'revision': approval['revision']})
            assert decided.status_code == 200, decided.text
            await execute(kernel, 'builder')
            async with kernel.host.engine.connect() as conn:
                seen['sources'] = dict((await conn.execute(select(sources.c.source, sources.c.source_id).where(
                    sources.c.workspace_id == wid))).all())
                seen['chunks'] = dict((await conn.execute(select(sources.c.source, chunk_rows.c.chunk_id).join(
                    chunk_rows, (chunk_rows.c.source_id == sources.c.source_id)
                    & (chunk_rows.c.index_name == sources.c.index_name)).where(sources.c.workspace_id == wid))).all())

    on_the_host(brain_client, design_and_build())
    draft = seen['draft']
    menu, staff = seen['sources']['menu.md'], seen['sources']['staff-wages.md']
    assert json.loads(seen['design_results'][-1])['ok'] is True, seen['design_results'][-1]
    # R7b: one small document is `basic`, set by the host from its size
    retrieval = dict(draft.spec['capabilities']['retrieval'])
    # The designer chose search with its reason, so nothing is pinned and the agent keeps its search tools
    assert retrieval == {'index': INDEX, 'sources': [menu], 'tools': 'basic'}
    assert draft.knowledge_names == {menu: 'menu.md'}
    summary = seen['card']['design_summary']
    assert summary['data_sources'] == ['menu.md'] and summary['statement'] == 'Data sources: menu.md. Connections: none.'
    assert seen['card']['build_audience']['audience'] == 'customer'
    assert products.store().status(wid)['spec_ref']['version'] == draft.spec_hash

    # A new kernel on the same database: the built agent reads its own list and nothing else.
    agent = Wire(CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': 'bread coins', 'top_k': 5}),
        Text('Found'), ToolCall('fetch_passage', {'passage_id': seen['chunks']['staff-wages.md']}), Text('Read')]))

    async def after_restart():
        async with serve(agent) as (api, kernel):
            for key in ('search', 'fetch'):
                run_id = await run(api, kernel, f'/api/workspaces/{wid}/agent/runs', key, 'What does bread cost?')
                lease = await execute(kernel, 'agent')
                assert lease.run_id == run_id
                seen[key] = tool_results(agent)[-1]
    on_the_host(brain_client, after_restart())
    cited = re.findall(r'<passage [^>]*source="([^"]*)"', seen['search'])
    assert cited == ['menu.md (chunk 1 of 1)'] and 'ten coins' not in seen['search']
    assert 'Passage not found' in seen['fetch'] and 'ten coins' not in seen['fetch']
    assert staff not in json.dumps(draft.spec)
