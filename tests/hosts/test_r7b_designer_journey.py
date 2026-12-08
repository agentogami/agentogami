"""R7b (STUDY-2026-11 7.1, 7.2, 9): a scripted brain designs an agent with eight documents on the real host.

The brain's `propose_agent_ops` runs inside a real Work run with the deployment's own composer. The workspace holds eight documents
(seven with an anatomy, one written before structure reading, with none): the host reads their sizes, `add_knowledge` sets
`tools: full`, the result carries a card per document, and the brain's second batch writes a guide entry per document into the
instructions, each in its own words, with the ref the card gave it, within the study's budget (about 200 words each for 4 to 8 documents).
No live model, no network.
"""
import json
import re

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, selected_source_id
from agentogami.contracts import TenantScope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from brain import designer_ops as ops
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool

pytestmark = pytest.mark.postgres
INDEX = 'client-knowledge'
NAMES = [f'report-{n}.pdf' for n in range(1, 9)]
GUIDE_WORDS = 200


def anatomy(n):
    return {'version': 1, 'method': 'toc', 'pages': 30 + n, 'chars': 40_000 + n, 'languages': {'fa': 0.9, 'en': 0.1},
            'signals': {}, 'terms': ['tax', 'wage'], 'page_starts': [],
            'sections': [{'id': f's{n}', 'title': f'Chapter {n}', 'level': 1, 'number': str(n), 'page_from': 1, 'page_to': 3}]}


async def seed_documents(kernel, wid):
    scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
    store, model = KnowledgeStore(kernel.host.engine), kernel.client.spec.models['embedding'].model.partition(':')[2]
    await store.create_index(INDEX, scope=scope, model_id=model, dimensions=1536)
    for n, name in enumerate(NAMES, 1):
        await store.replace_source(INDEX, selected_source_id({'kind': 'documents', 'workspace_id': wid}, name), scope=scope,
            kind='document', source=name, content_sha256=f'{n:064x}', workspace_id=wid,
            anatomy=None if n == 8 else anatomy(n),         # the eighth was written before structure reading
            # A stored text as long as the anatomy says (about 40,000 characters), so the eight are measured too long to carry
            # whole and the agent reads them with tools; a few words each would be carried whole and given no reading tools
            chunks=[KnowledgeChunk(f'chunk-{n}', f'Body of {name}. ' + 'Chapter text on public finance. ' * 1_250,
                                   EmbeddingVector(model, 1536, (1.0,) + (0.0,) * 1535))])


def results_of(model):
    return [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
            for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']


def test_a_scripted_brain_designing_eight_documents_gets_full_tools_and_writes_a_guide_entry_for_each(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'r7b-workspaces')
    wid = products.create(_who(settings.client_id))
    first = {'ops': [{'op': 'set_purpose', 'text': 'Answer staff questions about our eight reports.', 'evidence': say()},
                     {'op': 'add_knowledge', 'index': INDEX, 'sources': NAMES, 'evidence': {'kind': 'page', 'text': NAMES[0]}}]}
    holder = {}

    async def write_the_guide(_):
        """The brain's second batch, from the cards the first result gave it: one entry per document, its own words, the ref."""
        answer = json.loads(results_of(holder['model'])[-1])
        holder['first'] = answer
        refs = re.findall(r'<card ref="([0-9a-f]{12})" name="([^"]+)"', answer['knowledge']['cards'])
        entries = [f'{name} ({ref}): ' + ' '.join(['a report on public finance in Persian,'] * 3) + ' use it for questions about its chapters.'
                   for ref, name in refs]
        text = 'Answer staff questions about our eight reports.\n\n## The documents\n' + '\n'.join(entries)
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': text, 'evidence': say()}]})

    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_agent_ops', first),
                                          write_the_guide, Text('Drafted.')])
    holder['model'] = model

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                await seed_documents(kernel, wid)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. Please design it.', 'request_key': 'eight-documents'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('eight-documents', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())

    answer = holder['first']
    assert answer['ok'] is True and answer['validated'] is True, answer
    reading = answer['knowledge']
    assert reading['tier'] == 'full' and reading['documents'] == 8 and reading['guide_words_each'] == GUIDE_WORDS
    assert reading['cards'].count('<card ') == 8
    assert 'Chapter 3' in reading['cards'] and 'languages="fa 90%, en 10%"' in reading['cards'], 'the cards are list_knowledge\'s own'
    assert 'untrusted' in reading['cards_note'] and 'strategy' in reading['guide_rules']

    state = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
    retrieval = state.spec['capabilities']['retrieval']
    assert retrieval['tools'] == 'full' and len(retrieval['sources']) == 8 and retrieval['index'] == INDEX
    instructions = state.spec['instructions']
    refs = [selected_source_id({'kind': 'documents', 'workspace_id': wid}, name)[:12] for name in NAMES]
    assert all(instructions.count(ref) == 1 for ref in refs), 'one guide entry per document, each with its ref'
    entries = [line for line in instructions.splitlines() if re.search(r'\([0-9a-f]{12}\)', line)]
    assert len(entries) == 8 and all(len(entry.split()) <= GUIDE_WORDS for entry in entries)
    assert sum(len(entry.split()) for entry in entries) * 3.75 <= 6_000, 'about 6,000 tokens in all'
    assert state.failed_cycles == 0
