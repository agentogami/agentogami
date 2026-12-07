"""A scripted brain pins the client's short rule document on the real host; a catalogue over the limit is refused by code.

The brain's `propose_agent_ops` runs inside a real Work run (the deployment's own composer, dispatch, the host's scoped reads of the
store). The host measures only the sources the batch pins (`knowledge_scope.pin_facts`): their content hash and the size of the block
the agent would be shown. The first batch pins the catalogue too and is refused with its stable code, and the draft is unchanged; the
second pins only the rules and lands with `retrieval.pinned` bound to the stored content hash. No live model, no network.
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.capabilities.knowledge.ingest import chunk_document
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
RULES, CATALOGUE = 'Campaign rules.md', 'Catalogue.md'
TEXTS = {RULES: 'Send between 09:00 and 17:00 on weekdays.\nNever email a lead marked unsubscribed.\nEvery email ends with the footer.',
         CATALOGUE: '\n'.join(f'Product {n}: a long description of product number {n} and its uses.' for n in range(2_000))}


def sid(wid, name):
    return selected_source_id({'kind': 'documents', 'workspace_id': wid}, name)


async def seed(kernel, wid):
    scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
    store, model = KnowledgeStore(kernel.host.engine), kernel.client.spec.models['embedding'].model.partition(':')[2]
    await store.create_index(INDEX, scope=scope, model_id=model, dimensions=1536)
    for n, (name, text) in enumerate(TEXTS.items(), 1):
        await store.replace_source(INDEX, sid(wid, name), scope=scope, kind='document', source=name, content_sha256=f'{n:064x}',
            workspace_id=wid, chunks=[KnowledgeChunk(f'{name}-{at}', body, EmbeddingVector(model, 1536, (1.0,) + (0.0,) * 1535))
                                      for at, body in enumerate(chunk_document(name, text), 1)])


def results_of(model):
    return [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
            for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']


def batch(pinned):
    return {'ops': [{'op': 'set_purpose', 'text': 'Write follow-up emails to our leads by our campaign rules.', 'evidence': say()},
                    {'op': 'add_knowledge', 'index': INDEX, 'sources': [RULES, CATALOGUE], 'pinned': pinned,
                     'evidence': {'kind': 'page', 'text': RULES}}]}


def test_a_brain_pins_its_short_rules_and_the_catalogue_over_the_limit_is_refused_by_code(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'pin-workspaces')
    wid = products.create(_who(settings.client_id))
    holder = {}

    async def second(_):
        holder['refused'] = json.loads(results_of(holder['model'])[-1])
        return ToolCall('propose_agent_ops', batch([RULES]))

    async def done(_):
        holder['landed'] = json.loads(results_of(holder['model'])[-1])
        return Text('Drafted.')

    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
                                          ToolCall('propose_agent_ops', batch([RULES, CATALOGUE])), second, done])
    holder['model'] = model

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                await seed(kernel, wid)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. Please design it.', 'request_key': 'pin-journey'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('pin-journey', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())

    refused = holder['refused']
    assert refused['ok'] is False, refused
    [finding] = refused['refusals']
    assert finding['rule'] == 'pinned-too-large' and CATALOGUE in finding['message'] and 'searchable' in finding['message']
    assert holder['landed']['ok'] is True, holder['landed']
    state = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
    retrieval = state.spec['capabilities']['retrieval']
    assert retrieval['pinned'] == [{'source': sid(wid, RULES), 'sha256': f'{1:064x}'}], retrieval
    assert sorted(retrieval['sources']) == sorted([sid(wid, RULES), sid(wid, CATALOGUE)])


def test_a_pinned_document_that_changed_refuses_the_build_until_it_is_pinned_again_and_the_card_names_it(
        brain_api_db, brain_client, tmp_path):
    """AGENTS.md invariant 3: the card binds the content it shows. The rules document changes after it was pinned: the build is
    refused by code (`pinned-document-changed`) before any card exists; the brain pins it again (the current content hash) and the
    next card names it as always in front of the agent, apart from the searched catalogue."""
    import yaml
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'pin-build-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    holder = {}

    async def build(_):
        draft = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def refused_then_pin(_):
        holder['refused'] = results_of(holder['model'])[-1]
        return ToolCall('propose_agent_ops', batch([RULES]))

    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', batch([RULES])), Text('Drafted.'),
        build, refused_then_pin, build, Text('The card is waiting.')])
    holder['model'] = model

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                await seed(kernel, wid)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    for key, words in (('design', f'{WORDS}. Please design it.'), ('build', 'Build it')):
                        if key == 'build':
                            # the client edits the rules after they were pinned: same document, new content
                            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
                            name, text = RULES, TEXTS[RULES] + '\nNo email on public holidays.'
                            model_id = kernel.client.spec.models['embedding'].model.partition(':')[2]
                            await KnowledgeStore(kernel.host.engine).replace_source(INDEX, sid(wid, name), scope=scope,
                                kind='document', source=name, content_sha256='9' * 64, workspace_id=wid,
                                chunks=[KnowledgeChunk(f'{name}-v2-{at}', body, EmbeddingVector(model_id, 1536, (1.0,) + (0.0,) * 1535))
                                        for at, body in enumerate(chunk_document(name, text), 1)])
                            chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                                   json={'profile': 'act', 'expected_revision': 0})
                            assert chosen.status_code == 200, chosen.text
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                 json={'input': words, 'request_key': key})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                    holder['approvals'] = (await api.get('/api/approvals', headers=_headers())).json()
    on_the_host(brain_client, scenario())

    assert 'pinned-document-changed' in holder['refused'] and RULES in holder['refused'], holder['refused']
    [approval] = holder['approvals']
    card = json.loads(approval['description'])['card']
    assert card['pinned_knowledge'] == [RULES] and sorted(card['knowledge_sources']) == sorted([RULES, CATALOGUE]), card
    state = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
    assert state.spec['capabilities']['retrieval']['pinned'] == [{'source': sid(wid, RULES), 'sha256': '9' * 64}]
