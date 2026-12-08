"""05.38 (knowledge path, T05.38a): the production host activates knowledge ingest and search.

Real kernel, real routes, real brain run loop, real pgvector store and the real governed embedding role. The model and
the embedding provider are one offline transport (a synthetic constant vector), and the page fetcher is the trusted
host's private `_knowledge_fetcher`; nothing here calls a live model, an embedding provider or the network.

- the client's tick list reaches the host route, the brain run then calls `ingest_pages` with that selection (the tick
  list is the approval), `search_knowledge` returns the ingested passage with its quality SourceRef, and
  `propose_cases` accepts that ref (04.96 + 04.84 + 04.85, wired by 05.38);
- an unticked URL, a foreign subject and a spec without the capability get nothing;
- `serve` mounts the ingest routes only for a spec that selected the knowledge capability (no unsolicited
  automatic host activation).
"""
from contextlib import asynccontextmanager
import asyncio
from datetime import date
import json
import logging
import re
from html import unescape
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_quality_kept_sources import kept_turn
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.knowledge import store as knowledge_tables
from agentogami.capabilities.knowledge.store import KnowledgeStore
from agentogami.capabilities.quality import tables as quality
from agentogami.contracts import SecretRef, TenantScope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


INDEX = 'site'
PAGE = 'https://shop.example/returns'
OTHER = 'https://shop.example/private-notes'
DIMENSIONS = 1536  # A route that declares dimension selection is asked for 1536
EMBEDDING_KEY = variable_for(SecretRef(secret='embedding/test-key'))


class Pages:
    """The trusted host's private page fetcher (an offline stand-in for the guarded web fetcher)."""
    def __init__(self):
        self.read = []

    async def fetch_raw(self, url, *, before_request=None):
        if before_request:
            before_request(url)
        self.read.append(url)
        if url.endswith('robots.txt'):
            return dict(url=url, status=200, body=b'User-agent: *\nAllow: /', content_type='text/plain')
        if url.endswith('/returns') or url.endswith('/private-notes'):
            return dict(url=url, status=200, content_type='text/html',
                        body=b'<title>Returns</title><p>You may return an unused item within 30 days for a full refund.</p>')
        return dict(url=url, status=404, body=b'', content_type='')


class Wire(httpx.AsyncBaseTransport):
    """One offline wire: embeddings answer a synthetic constant vector, everything else is the scripted model."""
    def __init__(self, model):
        self.model, self.embedded = model, []

    @property
    def requests(self):
        return self.model.requests

    async def handle_async_request(self, request):
        if not request.url.path.endswith('/embeddings'):
            return await self.model.handle_async_request(request)
        payload = json.loads(request.content)
        self.embedded.append(payload['input'])
        return httpx.Response(200, json={'object': 'list', 'model': 'embed-test', 'data': [
            {'object': 'embedding', 'index': n, 'embedding': [1.0] + [0.0] * (DIMENSIONS - 1)}
            for n in range(len(payload['input']))],
            'usage': {'prompt_tokens': 7, 'total_tokens': 7}})


def passages_of(model):
    blocks = [block for message in json.loads(model.requests[-1].body)['messages']
              for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    body = blocks[-1]['content'][0]['text']
    return [dict(re.findall(r'(\w+)="([^"]*)"', tag)) for tag in re.findall(r'<passage [^>]*>', body)]


def last_tool_text(model):
    blocks = [block for message in json.loads(model.requests[-1].body)['messages']
              for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    return blocks[-1]['content'][0]['text']


def untrusted_json(text):
    """The JSON object inside an <untrusted_tool_result> block."""
    return text[text.index('{'):text.rindex('}') + 1]


def knowledge_rig(db, tmp, *, capabilities=('knowledge', 'retrieval', 'quality'), dimensions_supported=True,
                  fetcher=None, audience='internal'):
    root = credential_root(tmp)

    def deploy(raw):
        for token in raw['identity']['tokens']:
            if token['user'] in {'u1', 'u2'}:
                token['scopes'].extend(['tools.read', 'workspace.propose'])
        raw['providers']['embedding-test'] = {'wire': 'openai', 'base_url': 'https://embedding.test/v1',
            'api_key': {'secret': 'embedding/test-key'}, 'models': {'embed-test': {
                'window': 8192, 'max_output': 1, 'embedding_dimensions_supported': dimensions_supported,
                'prices': {'currency': 'USD', 'input': 2_000_000, 'output': 0, 'cache_read': 0, 'cache_write': 0},
                'price_source': 'synthetic embedding fixture', 'price_date': date(2026, 10, 14)}}}
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    configured = {'knowledge': {}, 'retrieval': {'index': INDEX, 'floor': 0.0},
                  'quality': {'idempotency_window_s': 300.0}}

    def agent(raw):
        raw.update(profile='act', audience=audience, capabilities={key: configured[key] for key in capabilities})
        raw['models']['embedding'] = {'model': 'embedding-test:embed-test', 'max_output_tokens': 1}
        if 'quality' in capabilities:   # Every quality tool that asks has a reviewer rule (internal audience)
            raw.setdefault('policy', {}).setdefault('approvals', {}).update({name: {'reviewers': {'role': 'supervisor'}} for name in (
                'approve_quality_set', 'approve_quality_fixture', 'transition_quality_case', 'publish_quality_change', 'eval_run', 'run_agent_test')})
    edit_yaml(root / 'agent.yaml', agent)
    settings = settings_for(db, tmp, root)
    products = ProductServices(tmp / 'workspaces')
    from agentogami.contracts import Principal, PrincipalKind
    actor = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
        scopes=frozenset({'tools.read', 'workspace.propose'}))
    wid = products.create(actor)
    secrets = key_secrets(**token_values(), **{EMBEDDING_KEY: 'synthetic-embedding-key'})
    pages = Pages() if fetcher is None else fetcher

    @asynccontextmanager
    async def serve(model):
        wire = Wire(model)
        async with httpx.AsyncClient(transport=wire) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products,
                                   _knowledge_fetcher=pages) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products,
                                 knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                        base_url='http://knowledge.test') as api:
                    yield api, kernel, wire
    return root, wid, serve, pages


async def start_turn(api, wid, key, *, headers=ALICE):
    response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=headers,
        json={'input': 'Use the site', 'request_key': key, 'mode': 'work'})
    assert response.status_code == 202, response.text
    return response.json()['run_id']


async def execute(kernel):
    [lease] = await kernel.runtime._claim_for_worker('knowledge-wiring', 1)
    await kernel.runtime.execute(lease)
    return lease


async def tick(api, run_id, urls, *, headers=ALICE, index=INDEX):
    response = await api.post('/api/knowledge/selections/pages', headers=headers,
        json={'index': index, 'run_id': run_id, 'urls': urls})
    return response


def ingest_script(selected):
    return CensusTransport('anthropic', [ToolCall('ingest_pages', selected), Text('Indexed')])


@pytest.mark.postgres
def test_ticked_page_is_ingested_searched_and_proposed_through_the_production_host(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path)

    async def scenario():
        selected = {}
        ingest = ingest_script(selected)
        async with serve(ingest) as (api, kernel, wire):
            run_id = await start_turn(api, wid, 'ingest')
            ticked = await tick(api, run_id, [PAGE])  # the index is created by this first selection
            assert ticked.status_code == 200, ticked.text
            selected.update(index=INDEX, selection=ticked.json()['job_id'], urls=[PAGE])
            await execute(kernel)
            job = await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})
            assert job.json()['state'] == 'complete' and job.json()['chunks'] == 1 and job.json()['pages_read'] == 1
            assert wire.embedded and 'full refund' in wire.embedded[0][0]
            # 05.59 (b) (G8 grown): the brain is told what it read, built from the page's own text with no model call
            outline = json.loads(untrusted_json(last_tool_text(ingest)))['outline']
            assert outline['sources'] == 1 and outline['characters'] > 40 and 'not_listed' not in outline
            assert outline['lines'][0].startswith('/ top level (1 source') and 'Returns |' in outline['lines'][1]
            assert 'opens: Returns You may return' in outline['lines'][1]
            assert [url for url in pages.read if not url.endswith('robots.txt')] == [PAGE]
            row = await KnowledgeStore(kernel.host.engine).index(INDEX, scope=TenantScope(
                client_id=kernel.host.settings.client_id, tenant_id='t1'))
            assert (row['model_id'], row['dimensions']) == ('embed-test', DIMENSIONS)
        search = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': 'refund', 'top_k': 5}), Text('Found')])
        async with serve(search) as (api, kernel, wire):
            await kept_turn(api, kernel, wid, 'search')
            [passage] = passages_of(search)
            assert 'full refund' in last_tool_text(search) and 'quality_source_refused' not in passage
            ref = json.loads(unescape(passage['quality_source']))
            assert ref['kind'] == 'knowledge' and ref['source_id'].startswith(INDEX + '/')
        propose = CensusTransport('anthropic', [ToolCall('propose_cases', {
            'workspace_id': wid, 'draft_id': 'returns', 'expected_revision': None,
            'sources': [ref], 'tiles': ['returns']}), Text('Drafted')])
        async with serve(propose) as (api, kernel, wire):
            await kept_turn(api, kernel, wid, 'propose')
            async with kernel.host.engine.connect() as conn:
                [draft] = (await conn.execute(select(quality.drafts).where(
                    quality.drafts.c.workspace_id == wid))).mappings().all()
        [case] = [item for item in draft['payload']['cases'] if item['source'] == 'knowledge']
        assert draft['state'] == 'draft' and json.loads(case['provenance'])['source_sha256'] == ref['sha256']
        assert any(item.startswith('Cite this exact source: ' + PAGE) for item in case['expected']['criteria'])
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_page_longer_than_the_embedding_window_is_ingested_whole_in_several_requests_and_outlined(api_db, tmp_path):
    """05.59 (f), P64 (G6 run 1): one page of about a hundred 400-token chunks is far more than the 8,192-token window of one
    embedding request. It is ingested whole (the embedding batch is split, nothing skipped), and the brain's outline names its
    size and headings instead of the page being read to the brain."""
    from agentogami.kernel.events.estimate import estimate_tokens_rough
    from agentogami.kernel.gateway.model import FRAMING_TOKENS
    from tests.fixtures.knowledge_corpora import long_page_html
    long_url = 'https://shop.example/policy'

    class LongPages(Pages):
        async def fetch_raw(self, url, *, before_request=None):
            if url == long_url:
                if before_request:
                    before_request(url)
                self.read.append(url)
                return dict(url=url, status=200, content_type='text/html', body=long_page_html(chunks=100).encode())
            return await super().fetch_raw(url, before_request=before_request)
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, fetcher=LongPages())

    async def scenario():
        selected = {}
        ingest = ingest_script(selected)
        async with serve(ingest) as (api, kernel, wire):
            run_id = await start_turn(api, wid, 'ingest-long')
            ticked = await tick(api, run_id, [long_url])
            assert ticked.status_code == 200, ticked.text
            selected.update(index=INDEX, selection=ticked.json()['job_id'], urls=[long_url])
            await execute(kernel)
            job = (await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})).json()
            assert job['state'] == 'complete' and job['pages_read'] == 1 and not job['pages_skipped'], job
            assert job['chunks'] >= 100
            assert len(wire.embedded) > 1, 'the chunks of one page are split across several embedding requests'
            for request in wire.embedded:
                assert sum(estimate_tokens_rough(text) for text in request) + FRAMING_TOKENS <= 8192
            assert sum(len(request) for request in wire.embedded) == job['chunks']
            outline = json.loads(untrusted_json(last_tool_text(ingest)))['outline']
            assert outline['sources'] == 1 and outline['characters'] > 100 * 1500
            text = '\n'.join(outline['lines'])
            assert 'Shipping and returns policy |' in text and 'Section 1' in text and 'Detail 1' in text
            assert len(text) < 1000, 'the brain gets the shape of a 150 KB page, not the page'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_unticked_url_and_foreign_subject_ingest_nothing(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path)

    async def scenario():
        selected = {}
        ingest = ingest_script(selected)
        async with serve(ingest) as (api, kernel, wire):
            run_id = await start_turn(api, wid, 'ingest')
            assert (await tick(api, run_id, [PAGE], headers=BOB)).status_code == 404  # another subject's run
            ticked = await tick(api, run_id, [PAGE])
            assert ticked.status_code == 200, ticked.text
            # T05.38a: the brain asks for a page the client never ticked.
            selected.update(index=INDEX, selection=ticked.json()['job_id'], urls=[OTHER])
            from agentogami.contracts import GuardViolation
            with pytest.raises(GuardViolation, match='client selection'):
                await execute(kernel)
            job = await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})
            assert job.json()['state'] == 'selected' and job.json()['chunks'] == 0
            assert wire.embedded == [] and not [url for url in pages.read if 'private-notes' in url]
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(func.count()).select_from(knowledge_tables.chunk_rows).where(
                    knowledge_tables.chunk_rows.c.client_id == kernel.host.settings.client_id))).scalar_one() == 0
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_spec_without_the_capability_has_no_ingest_tools_routes_or_service(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('quality',))

    async def scenario():
        model = CensusTransport('anthropic', [Text('Hello')])
        async with serve(model) as (api, kernel, wire):
            assert kernel.knowledge is None
            run_id = await start_turn(api, wid, 'plain')
            response = await tick(api, run_id, [PAGE])
            assert response.status_code == 404
            await execute(kernel)
            names = {tool['name'] for tool in json.loads(model.requests[-1].body)['tools']}
            assert not names & {'propose_pages', 'ingest_pages', 'ingest_document', 'search_knowledge'}
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_serve_mounts_the_ingest_routes_only_for_a_knowledge_spec(api_db, tmp_path, monkeypatch):
    from agentogami.hosts import __main__ as main_module
    from agentogami.hosts.knowledge import KnowledgeIngestion
    from agentogami.hosts.wiring import kernel_factory
    seen = []
    real = main_module.create_app

    def recorded(*args, **kwargs):
        seen.append(kwargs.get('knowledge'))
        return real(*args, **kwargs)
    monkeypatch.setattr(main_module, 'create_app', recorded)
    for capabilities, expected in ((('knowledge', 'retrieval'), True), (('quality',), False)):
        where = tmp_path / ('k' if expected else 'q')
        where.mkdir()
        root, wid, serve, pages = knowledge_rig(api_db, where, capabilities=capabilities)
        settings = settings_for(api_db, where, root)
        secrets = key_secrets(**token_values(), **{EMBEDDING_KEY: 'synthetic-embedding-key'})

        async def scenario():
            async with httpx.AsyncClient(transport=Wire(CensusTransport('anthropic', []))) as http:
                stop = asyncio.Event()
                task = asyncio.get_running_loop().create_task(main_module.serve(settings, stop, secrets=secrets,
                    kernel=kernel_factory(load_client(root, 'dev'), http_client=http, _knowledge_fetcher=Pages())))
                deadline = asyncio.get_running_loop().time() + 30
                while not seen and not task.done():
                    assert asyncio.get_running_loop().time() < deadline
                    await asyncio.sleep(0.05)
                stop.set()
                await asyncio.wait_for(task, 30)
        on_the_host(root, scenario())
        assert (type(seen[-1]) is KnowledgeIngestion) is expected
        if not expected:
            assert seen[-1] is None


@pytest.mark.postgres
def test_uploaded_document_is_ingested_and_searched_through_the_production_host(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path)

    async def scenario():
        selected = {}
        ingest = CensusTransport('anthropic', [ToolCall('ingest_document', selected), Text('Indexed')])
        async with serve(ingest) as (api, kernel, wire):
            upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=ALICE, files=[(
                'files', ('shipping.md', b'# Shipping\n\nOrders ship within two business days.', 'text/markdown'))])
            assert upload.status_code == 201, upload.text
            artifact = upload.json()[0]['artifact_ref']
            run_id = await start_turn(api, wid, 'ingest-document')
            ticked = await api.post('/api/knowledge/selections/documents', headers=ALICE,
                json={'index': INDEX, 'run_id': run_id, 'artifact_id': artifact})
            assert ticked.status_code == 200, ticked.text
            selected.update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
            await execute(kernel)
            job = await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})
            assert job.json()['state'] == 'complete' and job.json()['chunks'] == 1 and not job.json()['pages_skipped']
            assert 'two business days' in wire.embedded[0][0]
            outline = json.loads(untrusted_json(last_tool_text(ingest)))['outline']
            assert outline['sources'] == 1 and outline['lines'][0].startswith('documents (1 source')
            assert 'shipping.md |' in outline['lines'][1] and '| Shipping' in outline['lines'][1], '05.59 b'
        search = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': 'shipping', 'top_k': 5}), Text('Found')])
        async with serve(search) as (api, kernel, wire):
            await kept_turn(api, kernel, wid, 'search-document')
            [passage] = passages_of(search)
            assert 'two business days' in last_tool_text(search) and passage['source'] == 'shipping.md (chunk 1 of 1)'
            assert json.loads(unescape(passage['quality_source']))['kind'] == 'knowledge'
    on_the_host(root, scenario())


def test_only_selected_capabilities_get_a_host_binding_and_a_hosted_index_stays_hosted():
    """Nothing is activated by default; a deployment-declared hosted index is not served from the local store."""
    from types import SimpleNamespace
    from agentogami.hosts.knowledge_wiring import LocalRetrieval, build_knowledge_host
    host = SimpleNamespace(engine=object())
    hosted = SimpleNamespace(capabilities={'retrieval': SimpleNamespace(indexes={'manuals': object()})})
    plain = SimpleNamespace(capabilities={})

    def built(capabilities, deploy, audience='internal'):
        return build_knowledge_host(host, SimpleNamespace(capabilities=capabilities, models={}, audience=audience),
                                    deploy, fence=None, authority=None, fetcher=None)
    assert built({}, plain) == (None, None)
    assert built({'quality': {}}, plain) == (None, None)
    assert built({'retrieval': {'index': 'manuals'}}, hosted) == (None, None)  # the HTTP binding serves it
    port, knowledge = built({'retrieval': {'index': 'site'}}, hosted)
    assert type(port) is LocalRetrieval and knowledge is None


def test_knowledge_without_its_embedding_role_is_left_to_the_descriptor_and_customer_audience_is_refused():
    """F1: no startup KeyError (the composer's typed refusal follows); the mount refuses a non-internal spec."""
    from types import SimpleNamespace
    from agentogami.contracts import SpecRejected
    from agentogami.hosts.knowledge_wiring import build_knowledge_host
    plain = SimpleNamespace(capabilities={})
    host = SimpleNamespace(engine=object())

    def built(audience):
        return build_knowledge_host(host, SimpleNamespace(capabilities={'knowledge': {}}, models={}, audience=audience),
                                    plain, fence=None, authority=None, fetcher=None)
    assert built('internal') == (None, None)
    with pytest.raises(SpecRejected, match='internal audience'):
        built('customer')


@pytest.mark.postgres
def test_route_without_dimension_selection_refuses_the_first_selection(api_db, tmp_path):
    """F2 / the index of such a route stays an operator step, so the tick list is refused and nothing is created."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, dimensions_supported=False)

    async def scenario():
        async with serve(CensusTransport('anthropic', [Text('Hello')])) as (api, kernel, wire):
            run_id = await start_turn(api, wid, 'no-index')
            assert (await tick(api, run_id, [PAGE])).status_code == 403
            from sqlalchemy.exc import NoResultFound
            with pytest.raises(NoResultFound):
                await KnowledgeStore(kernel.host.engine).index(INDEX, scope=TenantScope(
                    client_id=kernel.host.settings.client_id, tenant_id='t1'))
            assert wire.embedded == [] and pages.read == []
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_customer_audience_cannot_select_ingest_but_can_search(api_db, tmp_path):
    """Knowledge (tools and routes) needs audience internal; retrieval alone stays open to a customer agent."""
    from agentogami.contracts import SpecRejected
    (tmp_path / 'denied').mkdir()
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path / 'denied', capabilities=('knowledge', 'retrieval'),
                                            audience='customer')
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.hosts.requirements import profile_requirements
    from agentogami.kernel.compose import validate
    client = load_client(root, 'dev')
    verdict = validate(client.spec, client.deploy, catalog=CATALOG, act_requirements=profile_requirements(client.spec.profile))
    assert 'capabilities.knowledge' in {finding.where for finding in verdict.refusals}  # the validate rule itself

    async def refused():
        with pytest.raises(SpecRejected, match='knowledge ingest requires an explicitly internal audience'):
            async with serve(CensusTransport('anthropic', [Text('Hello')])):
                pass
    on_the_host(root, refused())
    (tmp_path / 'open').mkdir()
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path / 'open', capabilities=('retrieval',), audience='customer')

    async def searching():
        model = CensusTransport('anthropic', [Text('Hello')])
        async with serve(model) as (api, kernel, wire):
            assert kernel.knowledge is None
            run_id = await start_turn(api, wid, 'customer-search')
            assert (await tick(api, run_id, [PAGE])).status_code == 404  # no ingest routes
            await execute(kernel)
            names = {tool['name'] for tool in json.loads(model.requests[-1].body)['tools']}
            assert 'search_knowledge' in names and not names & {'propose_pages', 'ingest_pages', 'ingest_document'}
    on_the_host(root, searching())
