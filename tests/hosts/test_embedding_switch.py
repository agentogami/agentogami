"""New knowledge goes to `baai/bge-m3` in a new index; every existing index keeps its own model (owner card
al-embedding-openrouter, 2026-11-08: "measure, then switch to the winner").

Real kernel, real routes, real run loop, real pgvector store and the real governed embedding role, with ONE deployment that serves
both models under one OpenAI-compatible provider, as clients/brain/deploy/*.yaml does. An agent's queries are embedded with its own
`embedding` role, and that role is the model its index is pinned to (`cap_knowledge.indexes`), so:

- an agent built before the switch (`text-embedding-3-small`, index `client-knowledge`) still searches, and still ingests into its
  index, with the old model, after the brain moved to bge-m3;
- a first ingest with bge-m3 creates its index at bge-m3's fixed 1,024 dimensions and asks for no `dimensions`;
- a query against one index never uses the other model's vectors, and an ingest with the other model writes nothing (the attack);
- every embedding request of both models is admitted, recorded and settled at its own price.

The model and both embedding routes are one offline transport; nothing here calls a live model or the network.
"""
from contextlib import asynccontextmanager
from datetime import date
import json

import httpx
import pytest
from sqlalchemy import select

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_quality_kept_sources import kept_turn
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.knowledge import store as knowledge_tables
from agentogami.capabilities.knowledge.store import KnowledgeStore
from agentogami.contracts import Principal, PrincipalKind, Scope, SecretRef, TenantScope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

OLD_INDEX, NEW_INDEX = 'client-knowledge', 'client-knowledge-m3'
OLD_MODEL, NEW_MODEL = 'openai/text-embedding-3-small', 'baai/bge-m3'
SIZES = {OLD_MODEL: 1536, NEW_MODEL: 1024}
# What the route answers in `model`: OpenRouter answered the old model without its vendor (P2); for bge-m3 the host's own
# Hugging Face spelling, the least like the configured slug that is still the same model (gateway/embeddings.answered_model_matches).
ANSWERED = {OLD_MODEL: 'text-embedding-3-small', NEW_MODEL: 'BAAI/bge-m3'}
PRICES = {OLD_MODEL: 20_000, NEW_MODEL: 10_000}   # micro-units of USD per 1M input tokens, the deploy files' rows
TOKENS = 1_000                                    # per request, so each request settles at a whole number of micro-units
KEY = variable_for(SecretRef(secret='router/test-key'))


class Wire(httpx.AsyncBaseTransport):
    """Embeddings answer a constant vector of the asked model's own size; everything else is the scripted model."""

    def __init__(self, model):
        self.model, self.embedded = model, []

    async def handle_async_request(self, request):
        if not request.url.path.endswith('/embeddings'):
            return await self.model.handle_async_request(request)
        payload = json.loads(request.content)
        self.embedded.append(payload)
        size = SIZES[payload['model']]
        return httpx.Response(200, json={'object': 'list', 'model': ANSWERED[payload['model']], 'data': [
            {'object': 'embedding', 'index': n, 'embedding': [1.0] + [0.0] * (size - 1)} for n in range(len(payload['input']))],
            'usage': {'prompt_tokens': TOKENS, 'total_tokens': TOKENS}})


def rig(db, tmp):
    root = credential_root(tmp)

    def deploy(raw):
        for token in raw['identity']['tokens']:
            if token['user'] in {'u1', 'u2'}:
                token['scopes'].extend(['tools.read', 'workspace.propose'])
        models = {model: {'window': 8191 if model == OLD_MODEL else 8194, 'max_output': 1,
                          'prices': {'currency': 'USD', 'input': PRICES[model], 'output': 0, 'cache_read': 0, 'cache_write': 0},
                          'price_source': 'synthetic fixture of the deploy files\' rows', 'price_date': date(2026, 11, 8)}
                  for model in (OLD_MODEL, NEW_MODEL)}
        models[OLD_MODEL]['embedding_dimensions_supported'] = True
        raw['providers']['router'] = {'wire': 'openai', 'base_url': 'https://router.test/api/v1',
                                      'api_key': {'secret': 'router/test-key'}, 'models': models}
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    settings = settings_for(db, tmp, root)
    products = ProductServices(tmp / 'workspaces')
    actor = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
                      scopes=frozenset({'tools.read', 'workspace.propose'}))
    wid = products.create(actor)
    secrets = key_secrets(**token_values(), **{KEY: 'synthetic-router-key'})

    def agent(model, index):
        """The one agent.yaml of this root, as an agent built with `model` over `index` (both before and after the switch)."""
        def edit(raw):
            raw.update(profile='act', audience='internal',
                       capabilities={'knowledge': {}, 'retrieval': {'index': index, 'floor': 0.0}})
            raw['models']['embedding'] = {'model': 'router:' + model, 'max_output_tokens': 1}
        edit_yaml(root / 'agent.yaml', edit)

    @asynccontextmanager
    async def serve(model):
        wire = Wire(model)
        async with httpx.AsyncClient(transport=wire) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://switch.test') as api:
                    yield api, kernel, wire
    return root, wid, agent, serve


async def upload_and_ingest(serve, wid, key, index, name, text, *, refused=False):
    """The client uploads one document and ticks it for `index`; the run reads it in. Returns (job, wire); with `refused`, the
    selection itself must be refused, and returns (None, wire)."""
    selected = {}
    ingest = CensusTransport('anthropic', [ToolCall('ingest_document', selected), Text('Indexed')])
    async with serve(ingest) as (api, kernel, wire):
        upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=ALICE,
                                files=[('files', (name, text.encode(), 'text/markdown'))])
        assert upload.status_code == 201, upload.text
        artifact = upload.json()[0]['artifact_ref']
        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=ALICE,
                                 json={'input': 'Read it', 'request_key': key, 'mode': 'work'})
        assert started.status_code == 202, started.text
        run_id = started.json()['run_id']
        ticked = await api.post('/api/knowledge/selections/documents', headers=ALICE,
                                json={'index': index, 'run_id': run_id, 'artifact_id': artifact})
        if refused:
            assert ticked.status_code == 403, ticked.text
            return None, wire
        assert ticked.status_code == 200, ticked.text
        selected.update(index=index, selection=ticked.json()['job_id'], artifact_id=artifact)
        [lease] = await kernel.runtime._claim_for_worker('switch', 1)
        await kernel.runtime.execute(lease)
        job = await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})
        return job.json(), wire


async def search(serve, wid, key, query):
    """One search turn; returns (the text of the search's own tool result, '' when the turn sent none back, wire). The session's
    earlier turns are in the history, so only the last request's last tool result is this search's."""
    model = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': query, 'top_k': 5}), Text('Found')])
    async with serve(model) as (api, kernel, wire):
        await kept_turn(api, kernel, wid, key)
    if len(model.requests) < 2:
        return '', wire
    blocks = [block for message in json.loads(model.requests[-1].body)['messages']
              for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    return json.dumps(blocks[-1]['content']), wire


async def index_rows(serve):
    async with serve(CensusTransport('anthropic', [])) as (api, kernel, wire):
        async with kernel.host.engine.connect() as conn:
            found = {row['name']: (row['model_id'], row['dimensions']) for row in (await conn.execute(
                select(knowledge_tables.indexes))).mappings()}
            chunks = {}
            for row in (await conn.execute(select(knowledge_tables.chunk_rows.c.index_name, knowledge_tables.chunk_rows.c.model_id,
                                                  knowledge_tables.chunk_rows.c.dimensions, knowledge_tables.chunk_rows.c.text))).all():
                chunks.setdefault(row[0], []).append((row[1], row[2], row[3]))
            spent = (await conn.execute(select(tables.reservations.c.model, tables.reservations.c.status,
                                               tables.reservations.c.actual).where(tables.reservations.c.role == 'embedding'))).all()
    return found, chunks, spent


def test_old_agents_keep_their_model_new_ingest_gets_bge_m3_and_neither_reads_the_others_vectors(api_db, tmp_path):
    root, wid, agent, serve = rig(api_db, tmp_path)

    async def scenario():
        # Before the switch: an agent on text-embedding-3-small reads a document into the index every agent names today.
        agent(OLD_MODEL, OLD_INDEX)
        job, wire = await upload_and_ingest(serve, wid, 'old-ingest', OLD_INDEX, 'returns.md',
                                            '# Returns\n\nUnused items may be returned within 30 days.')
        assert job['state'] == 'complete' and job['chunks'] == 1, job
        assert [(item['model'], item.get('dimensions')) for item in wire.embedded] == [(OLD_MODEL, 1536)]

        # After it: the brain reads new documents with bge-m3 into the new index, created at bge-m3's own fixed size.
        agent(NEW_MODEL, NEW_INDEX)
        job, wire = await upload_and_ingest(serve, wid, 'new-ingest', NEW_INDEX, 'shipping.md',
                                            '# Shipping\n\nOrders ship within two business days.')
        assert job['state'] == 'complete' and job['chunks'] == 1, job
        [request] = wire.embedded
        assert request['model'] == NEW_MODEL and 'dimensions' not in request, 'a fixed-size model is never asked for a size'

        # The agent built before the switch is unchanged: it searches its own index with its own model...
        agent(OLD_MODEL, OLD_INDEX)
        sent, wire = await search(serve, wid, 'old-search', 'returns')
        assert 'within 30 days' in sent and 'two business days' not in sent
        assert [item['model'] for item in wire.embedded] == [OLD_MODEL]
        # ...and still reads a new upload into it with the old model.
        job, wire = await upload_and_ingest(serve, wid, 'old-again', OLD_INDEX, 'warranty.md',
                                            '# Warranty\n\nEvery item has a two-year warranty.')
        assert job['state'] == 'complete' and [item['model'] for item in wire.embedded] == [OLD_MODEL], job

        # A new agent searches the new index with bge-m3.
        agent(NEW_MODEL, NEW_INDEX)
        sent, wire = await search(serve, wid, 'new-search', 'shipping')
        assert 'two business days' in sent and 'within 30 days' not in sent
        assert [item['model'] for item in wire.embedded] == [NEW_MODEL]

        # The attack: a spec whose role is not its index's model. Its query vector is refused before any distance is computed,
        # both ways round, and no passage of the other index reaches the model.
        for model, index, foreign, key in ((NEW_MODEL, OLD_INDEX, 'within 30 days', 'mixed-1'),
                                           (OLD_MODEL, NEW_INDEX, 'two business days', 'mixed-2')):
            agent(model, index)
            sent, wire = await search(serve, wid, key, 'anything')
            assert foreign not in sent and "index embedding model or dimensions differ" in sent, (model, index, sent)
            assert [item['model'] for item in wire.embedded] == [model]
        # A reading into an index pinned to another model than the reader's is refused at the client's selection, before any paid
        # embedding (a Studio page held across the deploy still offers its upload for the old index); the store would refuse the
        # vectors anyway. Removing an old source stays possible (`select_removal` embeds nothing).
        agent(NEW_MODEL, OLD_INDEX)
        job, wire = await upload_and_ingest(serve, wid, 'mixed-ingest', OLD_INDEX, 'stray.md', '# Stray\n\nThis must not land.',
                                            refused=True)
        assert wire.embedded == [], 'nothing was embedded (or paid) for a refused selection'

        found, chunks, spent = await index_rows(serve)
        assert found == {OLD_INDEX: (OLD_MODEL, 1536), NEW_INDEX: (NEW_MODEL, 1024)}
        assert {(model, size) for model, size, _ in chunks[OLD_INDEX]} == {(OLD_MODEL, 1536)}
        assert {(model, size) for model, size, _ in chunks[NEW_INDEX]} == {(NEW_MODEL, 1024)}
        assert not any('must not land' in text for rows in chunks.values() for _, _, text in rows)
        # Metering: every embedding request of both models was admitted, recorded and settled at its own price row.
        assert {model for model, _, _ in spent} == {OLD_MODEL, NEW_MODEL}
        assert all(status == 'settled' for _, status, _ in spent), spent
        for model in (OLD_MODEL, NEW_MODEL):
            amounts = {actual for name, _, actual in spent if name == model}
            assert amounts == {TOKENS * PRICES[model] // 1_000_000}, (model, amounts)
    on_the_host(root, scenario())



def test_a_workspace_read_before_the_switch_still_shows_its_documents_labelled_and_the_learn_phase_counts_them(api_db, tmp_path):
    """review (finding 2): the cards and the designer facts read only `client-knowledge-m3`, so a workspace that read its documents
    before the switch looked empty: Studio's knowledge tab showed none (and the client could not remove them), and the Learn phase
    dropped 'Website and documents'. Both indexes are read now; each source and reading says which index it is in, and a source of
    the old index is removed in that index."""
    from agentogami.hosts.brain_designer_facts import KernelLearnFacts
    root, wid, agent, serve = rig(api_db, tmp_path)
    seen = {}

    async def scenario():
        agent(OLD_MODEL, OLD_INDEX)
        job, _ = await upload_and_ingest(serve, wid, 'old-doc', OLD_INDEX, 'returns.md', '# Returns\n\nUnused items may be returned within 30 days.')
        assert job['state'] == 'complete', job
        agent(NEW_MODEL, NEW_INDEX)          # after the deploy: the brain reads into the new index
        async with serve(CensusTransport('anthropic', [])) as (api, kernel, wire):
            owner = Principal(client_id=kernel.host.settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
                              scopes=frozenset({'tools.read', 'workspace.propose'}))
            facts = KernelLearnFacts(kernel, None, None)
            seen['only_old'] = (await api.get(f'/api/workspaces/{wid}/designer/knowledge', headers=ALICE)).json()
            seen['learn_old'] = await facts._ingested(owner, wid)
            facts._connections = lambda actor, workspace: _none()
            seen['named_old'] = await facts._named(owner, wid)
        job, _ = await upload_and_ingest(serve, wid, 'new-doc', NEW_INDEX, 'shipping.md', '# Shipping\n\nOrders ship within two business days.')
        assert job['state'] == 'complete', job
        async with serve(CensusTransport('anthropic', [])) as (api, kernel, wire):
            seen['both'] = (await api.get(f'/api/workspaces/{wid}/designer/knowledge', headers=ALICE)).json()
            seen['learn_both'] = await KernelLearnFacts(kernel, None, None)._ingested(owner, wid)

    async def _none():
        return []
    on_the_host(root, scenario())
    old = seen['only_old']
    assert old['index'] == NEW_INDEX, 'new documents still go to the new index'
    assert [(row['source'], row['index']) for row in old['sources']] == [('returns.md', OLD_INDEX)], old['sources']
    assert [row['index_name'] for row in old['jobs']] == [OLD_INDEX]
    pages, sources = seen['learn_old']
    assert pages == 1 and len(sources) == 1 and sources[0].startswith(OLD_INDEX + ': '), seen['learn_old']
    assert [(fact.key, fact.state) for fact in seen['named_old']] == [('Website and documents', 'resolved')]
    both = seen['both']
    assert sorted((row['source'], row['index']) for row in both['sources']) == [('returns.md', OLD_INDEX), ('shipping.md', NEW_INDEX)]
    assert {row['index_name'] for row in both['jobs']} == {OLD_INDEX, NEW_INDEX}
    assert seen['learn_both'][0] == 1 and not seen['learn_both'][1][0].startswith(OLD_INDEX), 'the current index comes first, unlabelled'


async def save_defaults(serve, tenant, **fields):
    """The tenant's saved Models & Providers defaults (the settings route's own store call), with the agent's main model as the
    brain default so only the embedding default changes anything here."""
    import yaml
    from agentogami.hosts.tenant_providers import TenantProviderStore, WorkspaceModelDefaults
    async with serve(CensusTransport('anthropic', [])) as (api, kernel, wire):
        main = yaml.safe_load((kernel.client.root / 'agent.yaml').read_text())['models']['main']['model']
        async with kernel.host.units(Scope.system(kernel.host.settings.client_id)) as uow:
            await TenantProviderStore(kek=b'k' * 32).set_defaults(uow.session, client_id=kernel.host.settings.client_id,
                tenant_id=tenant, updated_by='u1', defaults=WorkspaceModelDefaults(
                    default_brain_model=main, default_llm=main, **fields))


def test_the_embedding_default_makes_new_indexes_only_and_an_existing_index_keeps_its_model(api_db, tmp_path):
    """Models & Providers: the tenant's saved embedding default is what a NEW index is made with, and the run embeds with it; an
    index that already exists stays bound to its model (changing it is a re-index), so the run embeds with the index's model
    whatever the default or the spec says, and nothing is refused or re-embedded."""
    root, wid, agent, serve = rig(api_db, tmp_path)

    async def scenario():
        # Before any default: an index on the old model, as every agent has today.
        agent(OLD_MODEL, OLD_INDEX)
        job, wire = await upload_and_ingest(serve, wid, 'before', OLD_INDEX, 'returns.md',
                                            '# Returns\n\nUnused items may be returned within 30 days.')
        assert job['state'] == 'complete' and [item['model'] for item in wire.embedded] == [OLD_MODEL], job

        await save_defaults(serve, 't1', default_embedding='router:' + NEW_MODEL)

        # A NEW index, from a spec still on the old model: made with the tenant's default at its own size, embedded with it.
        agent(OLD_MODEL, NEW_INDEX)
        job, wire = await upload_and_ingest(serve, wid, 'new', NEW_INDEX, 'shipping.md',
                                            '# Shipping\n\nOrders ship within two business days.')
        assert job['state'] == 'complete' and job['chunks'] == 1, job
        assert [(item['model'], item.get('dimensions')) for item in wire.embedded] == [(NEW_MODEL, None)]
        # ...and searched with it, though the spec names the old model.
        sent, wire = await search(serve, wid, 'new-search', 'shipping')
        assert 'two business days' in sent and [item['model'] for item in wire.embedded] == [NEW_MODEL]

        # The EXISTING index keeps its model, even for a spec that names the default's model: no refusal, no mixed vectors.
        agent(NEW_MODEL, OLD_INDEX)
        job, wire = await upload_and_ingest(serve, wid, 'existing', OLD_INDEX, 'warranty.md',
                                            '# Warranty\n\nEvery item has a two-year warranty.')
        assert job['state'] == 'complete' and [item['model'] for item in wire.embedded] == [OLD_MODEL], job
        sent, wire = await search(serve, wid, 'old-search', 'returns')
        assert 'within 30 days' in sent and [item['model'] for item in wire.embedded] == [OLD_MODEL]

        found, chunks, _ = await index_rows(serve)
        assert found == {OLD_INDEX: (OLD_MODEL, 1536), NEW_INDEX: (NEW_MODEL, 1024)}
        assert {(model, size) for model, size, _ in chunks[OLD_INDEX]} == {(OLD_MODEL, 1536)}
    on_the_host(root, scenario())
