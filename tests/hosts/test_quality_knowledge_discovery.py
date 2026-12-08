"""04.96 (96-R): through the real host, a quality-enabled spec's governed knowledge search hands the brain
an authentic knowledge SourceRef that propose_cases then resolves; other specs get none.

Real kernel, real brain run loop, real pgvector store; the model is a scripted offline transport and the
embedder is synthetic, so nothing here calls a live model or embedding provider.
"""
from contextlib import asynccontextmanager
import hashlib
import json
import re
from uuid import uuid4
from html import unescape

import httpx
import pytest
from sqlalchemy import select

from test_api import api_db, no_network, on_the_host, token_values  # noqa: F401
from test_quality_kept_sources import kept_turn
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
from agentogami.capabilities.quality import tables as quality
from agentogami.hosts import wiring
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

PAGE = 'https://shop.example/returns'
TEXT = 'Returns policy\nChunk 1 of 1\n\nYou may return an unused item within 30 days for a full refund.'
CHUNK = 'chunk-' + 'r' * 20
MODULE_SOURCE = '''
from agentogami.capabilities.knowledge.store import PgvectorRetriever
from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
from agentogami.kernel.gateway.embeddings import EmbeddingVector


class Embedder:
    async def embed(self, texts):
        return [EmbeddingVector('offline', 768, (1.,) + (0.,) * 767) for _ in texts]


class Holder:
    store = None


class Retriever:
    """The host-bound native adapter of the existing retrieval port over the local pgvector store."""
    def _native(self):
        return PgvectorRetriever(Holder.store, index=INDEX, embedder=Embedder())

    async def search(self, query, *, scope, top_k):
        return await self._native().search(query, scope=scope, top_k=top_k)

    async def fetch(self, passage_id, *, scope):
        return await self._native().fetch(passage_id, scope=scope)


INDEX = %r
descriptor = RetrievalDescriptor(retrievers={INDEX: Retriever()})
'''


def passages_of(model):
    """The <passage ...> opening tags of the last tool result the scripted model was shown."""
    blocks = [block for message in json.loads(model.requests[-1].body)['messages']
        for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    text = blocks[-1]['content'][0]['text']
    return [dict(re.findall(r'(\w+)="([^"]*)"', tag)) for tag in re.findall(r'<passage [^>]*>', text)]


def attribute(passage, name):
    return None if name not in passage else unescape(passage[name])


def knowledge_rig(db, tmp, monkeypatch, *, quality_enabled=True, index='returns-idx'):
    root = credential_root(tmp)
    module = 'knowledge_retrieval_' + uuid4().hex[:8]  # one module per rig: sys.modules outlives a test
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].extend(
        ['tools.read', 'workspace.propose']) for token in raw['identity']['tokens'] if token['user'] in {'u1', 'u2'}])
    (root / (module + '.py')).write_text(MODULE_SOURCE % index, encoding='utf-8')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(profile='act', audience='internal',
        capabilities={'retrieval': {'index': index, 'floor': 0.0},
                      **({'quality': {'idempotency_window_s': 300.0}} if quality_enabled else {})}))
    if quality_enabled:   # Every quality tool that asks has a reviewer rule (internal audience)
        edit_yaml(root / 'agent.yaml', lambda raw: raw.setdefault('policy', {}).setdefault('approvals', {}).update(
            {name: {'reviewers': {'role': 'supervisor'}} for name in (
            'approve_quality_set', 'approve_quality_fixture', 'transition_quality_case', 'publish_quality_change', 'eval_run', 'run_agent_test')}))
    monkeypatch.setattr(wiring, 'CATALOG', {**wiring.CATALOG, 'retrieval': module + ':descriptor'})
    settings = settings_for(db, tmp, root)
    products = ProductServices(tmp / 'workspaces')
    from agentogami.contracts import Principal, PrincipalKind
    actor = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
        scopes=frozenset({'tools.read', 'workspace.propose'}))
    wid = products.create(actor)
    secrets = key_secrets(**token_values())

    @asynccontextmanager
    async def serve(model):
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            import importlib
            importlib.import_module(module).Holder.store = KnowledgeStore(host.engine)
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                        base_url='http://knowledge.test') as api:
                    yield api, kernel
    return root, settings, wid, serve


async def ingest_for(kernel, lease, *, index, owner='u1', page=PAGE, chunk_id=CHUNK, text=TEXT):
    """The ingest service's own writes, owned by the run that just ran in the workspace."""
    async with kernel.host.engine.connect() as conn:
        run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == lease.run_id))).mappings().one()
    from agentogami.contracts import TenantScope
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    scope, store = TenantScope(client_id=run['client_id'], tenant_id=run['tenant_id']), KnowledgeStore(kernel.host.engine)
    await store.create_index(index, scope=scope, model_id='offline', dimensions=768)
    await store.replace_source(index, hashlib.sha256(('pages:' + page).encode()).hexdigest(), scope=scope,
        kind='page', source=page, content_sha256='1' * 64,
        chunks=[KnowledgeChunk(chunk_id, text, EmbeddingVector('offline', 768, (1.,) + (0.,) * 767))])
    job = 'job-' + chunk_id[-8:]
    await store.start_job(index, job, scope=scope, cost={'amount': None, 'usage_complete': False},
        owner_subject_id=owner, run_id=lease.run_id, selection={'kind': 'pages', 'sources': [page]})
    await store.claim_job(job, scope=scope, owner_subject_id=owner, run_id=lease.run_id)
    await store.finish_job(job, scope=scope, owner_subject_id=owner, run_id=lease.run_id, pages_read=1,
        pages_skipped=[], chunks=1, tokens=10, cost={'amount': None, 'usage_complete': True},
        state='complete', attempt_ids=[])


def search_script(query='refund'):
    return CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': query, 'top_k': 5}), Text('Found')])


@pytest.mark.postgres
def test_quality_spec_search_hands_the_brain_a_ref_that_propose_cases_resolves(api_db, tmp_path, monkeypatch):
    root, settings, wid, serve = knowledge_rig(api_db, tmp_path, monkeypatch)
    async def scenario():
        async with serve(CensusTransport('anthropic', [Text('Hello')])) as (api, kernel):
            lease = await kept_turn(api, kernel, wid, 'seed')  # a real admitted run of this workspace
            await ingest_for(kernel, lease, index='returns-idx')
        search = search_script()
        async with serve(search) as (api, kernel):
            await kept_turn(api, kernel, wid, 'search')
            [passage] = passages_of(search)
            assert passage['id'] == CHUNK and 'quality_source_refused' not in passage
            ref = json.loads(attribute(passage, 'quality_source'))
            assert set(ref) == {'kind', 'source_id', 'sha256'} and ref['kind'] == 'knowledge'
            assert ref['source_id'] == 'returns-idx/' + CHUNK
        propose = CensusTransport('anthropic', [ToolCall('propose_cases', {
            'workspace_id': wid, 'draft_id': 'returns', 'expected_revision': None,
            'sources': [ref], 'tiles': ['returns']}), Text('Drafted')])
        async with serve(propose) as (api, kernel):
            await kept_turn(api, kernel, wid, 'propose')
            async with kernel.host.engine.connect() as conn:
                [draft] = (await conn.execute(select(quality.drafts).where(
                    quality.drafts.c.workspace_id == wid))).mappings().all()
        [case] = [item for item in draft['payload']['cases'] if item['source'] == 'knowledge']
        assert draft['state'] == 'draft' and case['lifecycle'] == 'draft'
        assert json.loads(case['provenance'])['source_sha256'] == ref['sha256']
        assert 'Cite this exact source: ' + PAGE + ' (chunk 1 of 1)' in case['expected']['criteria']
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_spec_without_quality_gets_no_ref_for_the_same_passage(api_db, tmp_path, monkeypatch):
    root, settings, wid, serve = knowledge_rig(api_db, tmp_path, monkeypatch, quality_enabled=False)
    async def scenario():
        async with serve(CensusTransport('anthropic', [Text('Hello')])) as (api, kernel):
            lease = await kept_turn(api, kernel, wid, 'seed')
            await ingest_for(kernel, lease, index='returns-idx')
        search = search_script()
        async with serve(search) as (api, kernel):
            await kept_turn(api, kernel, wid, 'search')
            [passage] = passages_of(search)
            assert passage['id'] == CHUNK  # the search itself works exactly as before
            assert not [name for name in passage if name.startswith('quality')]
            body = json.dumps(json.loads(search.requests[-1].body))
            assert 'quality_source' not in body
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_quality_search_returns_a_foreign_subjects_passage_without_any_ref(api_db, tmp_path, monkeypatch):
    """No ref for a passage this workspace did not ingest; P4 (live d-faq 20261018T000147Z): it says so, in one bare
    reason, so the designer does not read a same-text copy from the shared index as a withheld pin."""
    from agentogami.hosts.quality_knowledge_sources import NOT_OWNED
    root, settings, wid, serve = knowledge_rig(api_db, tmp_path, monkeypatch)
    async def scenario():
        async with serve(CensusTransport('anthropic', [Text('Hello')])) as (api, kernel):
            lease = await kept_turn(api, kernel, wid, 'seed')
            await ingest_for(kernel, lease, index='returns-idx', owner='intruder')
        search = search_script()
        async with serve(search) as (api, kernel):
            await kept_turn(api, kernel, wid, 'search')
            [passage] = passages_of(search)
            assert passage['id'] == CHUNK and 'quality_source' not in passage
            assert attribute(passage, 'quality_source_refused') == NOT_OWNED
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_quality_search_names_the_limit_when_the_index_name_is_too_long(api_db, tmp_path, monkeypatch):
    index = 'long-index-' + 'x' * 60  # 71 characters: index + '/' + chunk id would pass 128
    root, settings, wid, serve = knowledge_rig(api_db, tmp_path, monkeypatch, index=index)
    async def scenario():
        async with serve(CensusTransport('anthropic', [Text('Hello')])) as (api, kernel):
            lease = await kept_turn(api, kernel, wid, 'seed')
            await ingest_for(kernel, lease, index=index, chunk_id='c' * 64)
        search = search_script()
        async with serve(search) as (api, kernel):
            await kept_turn(api, kernel, wid, 'search')
            [passage] = passages_of(search)
            assert 'quality_source' not in passage
            assert 'too long' in attribute(passage, 'quality_source_refused')
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_fetch_passage_by_id_carries_the_same_ref(api_db, tmp_path, monkeypatch):
    root, settings, wid, serve = knowledge_rig(api_db, tmp_path, monkeypatch)
    async def scenario():
        async with serve(CensusTransport('anthropic', [Text('Hello')])) as (api, kernel):
            lease = await kept_turn(api, kernel, wid, 'seed')
            await ingest_for(kernel, lease, index='returns-idx')
        model = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': 'refund', 'top_k': 5}),
            ToolCall('fetch_passage', {'passage_id': CHUNK}), Text('Found')])
        async with serve(model) as (api, kernel):
            await kept_turn(api, kernel, wid, 'fetch')
            [fetched] = passages_of(model)
            ref = json.loads(attribute(fetched, 'quality_source'))
            assert ref['source_id'] == 'returns-idx/' + CHUNK and ref['kind'] == 'knowledge'
    on_the_host(root, scenario())
