"""05.44 + 05.18 end to end: a designed knowledge assistant, exported through the real route.

The production host ingests a ticked page into the owner's workspace (the same path as 05.38), the designer's typed
draft (search over the local 04.84 store with the deployment's governed embedding role, listing the page it reads,
) is committed through the kernel's own build, and the owner's export carries the indexed text, the credential
REFERENCE for the embedding route and nothing else. Foreign owners, other workspaces, a source ingested by someone else
and a source the agent does not list stay out.
Offline: the embedding provider and the model are one scripted transport; no network, no live model.
"""
import hashlib
import io
import json
import zipfile
from contextlib import asynccontextmanager

import httpx
import pytest

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_knowledge_production_wiring import (DIMENSIONS, EMBEDDING_KEY, INDEX, OTHER, PAGE, Pages, Wire, execute,
                                              ingest_script, start_turn, tick)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, selected_source_id
from agentogami.contracts import AuthorizedAction, OutcomeKind, Principal, PrincipalKind, RunIdentity, TenantScope
from brain.build import build_agent
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.policy import scope_of
from datetime import date

def vector():
    return EmbeddingVector('embed-test', DIMENSIONS, (1.0,) + (0.0,) * (DIMENSIONS - 1))


SECRET_VALUE = 'synthetic-embedding-key-must-never-leave'
DRAFT = {'v': 1, 'toggles': {'rag_quality': True}, 'system_prompt': 'Answer only from the indexed returns policy.'}


def rig(db, tmp):
    root = credential_root(tmp)

    def deploy(raw):
        for token in raw['identity']['tokens']:
            if token['user'] in {'u1', 'u2'}:
                token['scopes'].extend(['tools.read', 'workspace.propose', 'workspace.build'])
        raw['providers']['embedding-test'] = {'wire': 'openai', 'base_url': 'https://embedding.test/v1',
            'api_key': {'secret': 'embedding/test-key'}, 'models': {'embed-test': {
                'window': 8192, 'max_output': 1, 'embedding_dimensions_supported': True,
                'prices': {'currency': 'USD', 'input': 2_000_000, 'output': 0, 'cache_read': 0, 'cache_write': 0},
                'price_source': 'synthetic embedding fixture', 'price_date': date(2026, 10, 14)}}}
    edit_yaml(root / 'deploy/dev.yaml', deploy)

    def agent(raw):
        raw.update(profile='act', audience='internal', capabilities={'knowledge': {},
            'retrieval': {'index': INDEX, 'floor': 0.0}})
        raw['models']['embedding'] = {'model': 'embedding-test:embed-test', 'max_output_tokens': 1}
    edit_yaml(root / 'agent.yaml', agent)
    settings = settings_for(db, tmp, root)
    products = ProductServices(tmp / 'workspaces')
    actor = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
        scopes=frozenset({'tools.read', 'workspace.propose'}))
    secrets = key_secrets(**token_values(), **{EMBEDDING_KEY: SECRET_VALUE})
    pages = Pages()

    @asynccontextmanager
    async def serve(model):
        wire = Wire(model)
        async with httpx.AsyncClient(transport=wire) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products,
                                   _knowledge_fetcher=pages) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                        base_url='http://knowledge.test') as api:
                    yield api, kernel, products
    return root, actor, products, serve


async def ingest_page(api, kernel, wid, key, urls=(PAGE,)):
    selected = {}
    run_id = await start_turn(api, wid, key)
    ticked = await tick(api, run_id, list(urls))
    assert ticked.status_code == 200, ticked.text
    selected.update(index=INDEX, selection=ticked.json()['job_id'], urls=list(urls))
    return run_id, selected


def page_id(wid, page=PAGE):
    """The store key of a page ingested in workspace `wid`."""
    return selected_source_id({'kind': 'pages', 'workspace_id': wid}, page)


async def commit_design(kernel, products, run_id, wid, listed, retrieval=None, *, key='design-build'):
    """The kernel's own approved build of the designer's typed draft, searching only `listed` (05.37 -> 05.18). `retrieval`: more of
    its retrieval config, for example the documents it carries whole. `key`: the build's own, for a second one."""
    from agentogami.contracts import AgentSpec
    from brain import designer_ops as ops
    from agentogami.hosts import brain_designer_ops as engine
    from agentogami.kernel.compose.load import spec_hash
    owner = Principal(client_id=kernel.host.settings.client_id, tenant_id='t1', subject_id='u1',
                      kind=PrincipalKind.USER, scopes=frozenset())
    async with kernel.host.units(scope_of(owner)) as uow:
        run = await uow.runs.get(run_id)
    store = products.owned(run.principal, wid)
    main = kernel.client.spec.models['main']
    draft = engine.new_draft(wid, model=main.model, max_output_tokens=main.max_output_tokens, currency='USD', per_run=1.0)
    raw = {**draft.spec, 'instructions': DRAFT['system_prompt'],
           'capabilities': {'retrieval': {'index': INDEX, 'floor': 0.0, 'sources': list(listed), **(retrieval or {})}},
           'models': {**draft.spec['models'], 'embedding': {'model': 'embedding-test:embed-test', 'max_output_tokens': 1}}}
    draft = draft.model_copy(update={'spec': raw, 'spec_hash': spec_hash(AgentSpec.model_validate(raw)),
        'purpose_at': 'sha256:' + '1' * 64, 'knowledge_names': {source_id: PAGE for source_id in listed}})
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(draft), encoding='utf-8')
    destination = _KernelBuildDestination(products, kernel._spec_routes, run.principal, wid, client=kernel.client)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
        root_run_id=run.root_run_id, parent_run_id=None, segment_id='design-build', generation=run.generation,
        policy_revision=run.policy_revision)
    prepared = await prepare_write(identity, build_agent.spec, tool_call_id=key,
        args={'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash},
        context=ClientToolContext(destination))
    outcome = await destination.execute_async(AuthorizedAction(prepared=prepared, approval_id='approved-' + key,
        reservation_id=None, generation=run.generation, idempotency_key=key))
    assert outcome.kind is OutcomeKind.SUCCESS, outcome
    return store


def members(response):
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.mark.postgres
def test_t0544_designed_knowledge_assistant_exports_the_owners_index_and_only_references(api_db, tmp_path):
    root, actor, products, serve = rig(api_db, tmp_path)
    wid, other_wid = products.create(actor), products.create(actor)

    async def scenario():
        selected = {}
        async with serve(ingest_script(selected)) as (api, kernel, products):
            # This workspace also reads a staff-only page that the delivered agent does not list.
            run_id, chosen = await ingest_page(api, kernel, wid, 'ingest', (PAGE, OTHER))
            selected.update(chosen)
            await execute(kernel)
            # A colleague of the same tenant adds a page to the SAME tenant-wide index from their own workspace.
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            colleague = 'https://shop.example/colleague-only'
            await KnowledgeStore(kernel.host.engine).replace_source(INDEX,
                hashlib.sha256(('pages:' + colleague).encode()).hexdigest(), scope=scope, kind='page',
                source=colleague, content_sha256='4' * 64,
                chunks=[KnowledgeChunk('colleague-chunk', 'Colleague-only text.', vector())])
            await commit_design(kernel, products, run_id, wid, [page_id(wid)])
            url = f'/api/workspaces/{wid}/export'
            out = members(await api.post(url, headers=ALICE, json={'client': 'returns-assistant', 'audience': 'customer'}))

            # 05.18: the designed spec is search-only retrieval over the local store, with the governed embedding role.
            spec = json.loads(out['agent.yaml'])
            assert spec['capabilities'] == {'retrieval': {'floor': 0.0, 'index': INDEX, 'sources': [page_id(wid)]}}
            assert spec['models']['embedding']['model'] == 'embedding-test:embed-test' and spec['audience'] == 'customer'
            assert 'knowledge' not in spec['capabilities'], 'a customer agent never carries the ingest capability'
            # W11a: the designed agent carries its compaction into the delivered code: the summarizer role is in
            # agent.yaml on the agent's own model, and the deploy file binds that model for both environments.
            assert spec['models']['summarizer']['model'] == spec['models']['main']['model']
            main_provider, _, main_model = spec['models']['main']['model'].partition(':')
            for env in ('dev', 'prod'):
                assert main_model in json.loads(out[f'deploy/{env}.yaml'])['providers'][main_provider]['models']
            # 05.44: the owner's indexed text and its citation label cross; the colleague's source and any vector do not.
            manifest = json.loads(out[f'knowledge/{INDEX}/manifest.json'])
            assert [source['source'] for source in manifest['sources']] == [PAGE]
            chunks = [json.loads(line) for line in out[f'knowledge/{INDEX}/chunks.jsonl'].decode().splitlines()]
            assert len(chunks) == 1 and 'full refund' in chunks[0]['text'] and set(chunks[0]) == {
                'chunk_id', 'source_id', 'position', 'total', 'text'}
            payload = b'\n'.join(out.values())
            assert b'Colleague-only' not in payload and b'colleague-only' not in payload
            assert OTHER.encode() not in payload, 'only the sources the delivered agent may read leave'
            assert SECRET_VALUE.encode() not in payload and b'"embedding": [' not in payload
            # The embedding route is a reference: its key's NAME is required, its value is nowhere.
            for env in ('dev', 'prod'):
                providers = json.loads(out[f'deploy/{env}.yaml'])['providers']
                assert providers['embedding-test']['api_key'] == {'secret': 'embedding/test-key'}
            assert b'AGENTOGAMI_SECRET_EMBEDDING_TEST_KEY=\n' in out['.env.example']
            report = json.loads(out['export-report.json'])
            assert report['inventory']['knowledge'] == [{'index': INDEX, 'sources': 1, 'chunks': 1, 'embedding_vectors': False}]
            assert 'embedding/test-key' in report['inventory']['credential_refs'] and report['audience'] == 'customer'
            assert report['structural_ok'] is True, report['check']['validation']
            assert report['ready'] is False and report['spec_ref'] == products.owned(actor, wid).status(wid)['spec_ref']
            assert not (products.owned(actor, wid)._find(wid) / '.export-staging').exists()

            # Owner check: another subject cannot even learn the workspace exists.
            assert (await api.post(url, headers=BOB, json={'client': 'x', 'audience': 'customer'})).status_code == 404

            # The same tenant-wide index, but a workspace whose runs ingested nothing: no content crosses.
            await commit_design(kernel, products, run_id, other_wid, [page_id(wid)])   # another workspace's id
            empty = members(await api.post(f'/api/workspaces/{other_wid}/export', headers=ALICE,
                json={'client': 'empty-export', 'audience': 'customer'}))
            assert json.loads(empty[f'knowledge/{INDEX}/manifest.json'])['sources'] == []
            assert empty[f'knowledge/{INDEX}/chunks.jsonl'] == b''
            assert b'full refund' not in b'\n'.join(empty.values())

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0544_knowledge_changed_during_export_refuses_the_whole_export(api_db, tmp_path, monkeypatch):
    from agentogami.hosts import client_export
    root, actor, products, serve = rig(api_db, tmp_path)
    wid = products.create(actor)

    async def scenario():
        selected = {}
        async with serve(ingest_script(selected)) as (api, kernel, products):
            run_id, chosen = await ingest_page(api, kernel, wid, 'ingest')
            selected.update(chosen)
            await execute(kernel)
            await commit_design(kernel, products, run_id, wid, [page_id(wid)])
            real, scope = client_export.render_project, TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')

            def reingest_after_render(*args, **kwargs):  # the render thread has the owned writer; the index is the tenant's
                result = real(*args, **kwargs)
                import asyncio
                asyncio.run_coroutine_threadsafe(KnowledgeStore(kernel.host.engine).replace_source(INDEX,
                    page_id(wid), scope=scope, kind='page', source=PAGE, workspace_id=wid,
                    content_sha256='9' * 64, chunks=[KnowledgeChunk('changed', 'Changed text.',
                        vector())]), loop).result(30)
                return result
            import asyncio
            loop = asyncio.get_running_loop()
            monkeypatch.setattr(client_export, 'render_project', reingest_after_render)
            refused = await api.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'changed-export', 'audience': 'customer'})
            assert refused.status_code == 409 and 'knowledge changed during export' in refused.json()['detail']
            assert refused.headers['content-type'] == 'application/json'

    on_the_host(root, scenario())
