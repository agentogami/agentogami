"""05.38 native: the designer's intake tools and the picker's routes, through the real kernel and workspace.

* get_page_selection offers only what the CLIENT issued for this run, and only while it is still `selected`;
* propose_connector saves an inert draft once per key; a bad document changes nothing;
* propose_domain_tool scaffolds through the platform's static checks, immutable per version;
* the picker's reads are owner-only, return engine records and no page text.
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import unmarked
from wiring_harness import settings_for

from agentogami.adapters.http.web import WebRequestRefused
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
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
from agentogami.testing.brain_design_draft import CONNECTOR_ARGS, DOMAIN_ARGS
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.hosts.test_brain_connection_services import on_the_host
from tests.hosts.test_brain_designer_tools_native import with_designer_tool

pytestmark = pytest.mark.postgres
from brain.kernel import BRAIN_KNOWLEDGE_INDEX  # noqa: E402
INDEX = BRAIN_KNOWLEDGE_INDEX   # The brain's own index, the one it offers selections for
PAGE = 'https://cafe.example/menu'


def results(model):
    return [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
            for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']


async def serve(brain_api_db, brain_client, tmp_path, model, products):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    deps = await host_brain_deps(settings, client, _secrets(), products=products)
    return settings, client, deps


def test_get_page_selection_offers_only_what_the_client_issued_for_this_run(brain_api_db, brain_client, tmp_path):
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'intake-1')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    model = CensusTransport('anthropic', [ToolCall('get_page_selection', {}), Text('Asked.'),
                                          ToolCall('get_page_selection', {}), Text('Asked again.'),
                                          ToolCall('get_page_selection', {}), Text('Asked a third time.')])
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    async def run(text, key):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        return started.json()['run_id']
                    async def execute(who):
                        [lease] = await kernel.runtime._claim_for_worker(who, 1)
                        await kernel.runtime.execute(lease)
                    first = await run('Read my pages', 'r1')
                    chosen = await api.post('/api/knowledge/selections/pages', headers=_headers(),
                        json={'index': INDEX, 'run_id': first, 'urls': [PAGE]})
                    assert chosen.status_code == 200, chosen.text
                    seen['job'] = chosen.json()['job_id']
                    # another person cannot issue a selection for this run
                    assert (await api.post('/api/knowledge/selections/pages', headers=_headers('bob'),
                        json={'index': INDEX, 'run_id': first, 'urls': [PAGE]})).status_code == 404
                    await execute('intake-1')
                    seen['first'] = results(model)[-1]
                    # a later run has no selection of its own: the first run's choice is not offered to it
                    await run('And now?', 'r2')
                    await execute('intake-2')
                    seen['second'] = results(model)[-1]
                    # a selection already claimed (reading started) is no longer offered
                    third = await run('Once more', 'r3')
                    job = await api.post('/api/knowledge/selections/pages', headers=_headers(),
                        json={'index': INDEX, 'run_id': third, 'urls': [PAGE, 'https://cafe.example/hours']})
                    scope = TenantScope(client_id=settings.client_id, tenant_id='t1')
                    assert await KnowledgeStore(kernel.host.engine).claim_job(job.json()['job_id'], scope=scope,
                        owner_subject_id='u1', run_id=third)
                    await execute('intake-3')
                    seen['third'] = results(model)[-1]
    on_the_host(brain_client, scenario())
    def untrusted(text):
        assert text.startswith('<untrusted_tool_result source="get_page_selection">'), 'the result is delimited as untrusted data'
        return json.loads(text[text.index('{"selections"'):text.rindex('}') + 1])
    first = untrusted(seen['first'])
    assert first['untrusted'] is True
    assert first['selections'] == [{'selection': seen['job'], 'index': INDEX, 'kind': 'pages', 'urls': [PAGE]}]
    # owner bug 2026-11-02: nothing chosen is a calm success that allows one more call only after the card's hand-off
    second = untrusted(seen['second'])
    assert second['selections'] == [] and 'This is not an error.' in second['note'] and 'Otherwise do not call it again' in second['note']
    assert untrusted(seen['third'])['selections'] == []


def test_propose_connector_saves_an_inert_draft_once_and_a_bad_document_changes_nothing(brain_api_db, brain_client, tmp_path):
    with_designer_tool(brain_client, 'credentials.write')   # Issue #112: its key goes on a card only this scope can save
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'intake-2')
    wid = products.create(_who(settings.client_id))
    bad = {**CONNECTOR_ARGS, 'name': 'broken', 'source': 'openapi', 'text': 'not an openapi document'}
    again = {**CONNECTOR_ARGS, 'text': CONNECTOR_ARGS['text'] + " -H 'X-Api-Key: sk-live-0123456789abcdef0123456789'"}
    model = CensusTransport('anthropic', [ToolCall('propose_connector', CONNECTOR_ARGS), ToolCall('propose_connector', bad),
        ToolCall('propose_connector', again), Text('Done.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Connect to our orders API', 'request_key': 'c1'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('connector', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())
    first, refused, second = (json.loads(unmarked(text)) for text in results(model))
    assert first['ok'] is True and first['base_url'] == 'https://api.example.com' and first['tools']
    # W7a (B1-02): the draft is staged as a connector module the build can switch on; nothing was called, and no client
    # card for the connector is promised
    assert first['module'].startswith('agentogami_conn_') and 'nothing was called yet' in first['note']
    assert 'reviews the connector' not in first['note']
    assert refused['ok'] is False and refused['error']
    assert second['ok'] is True
    store = products.owned(_who(settings.client_id), wid)
    document = json.loads(store.read_file(wid, 'design/connector-drafts.json'))
    assert sorted(document['drafts']) == ['orders'] and 'broken' not in document['drafts']
    assert 'sk-live-0123456789abcdef0123456789' not in json.dumps(document), 'a secret in the command never reaches the draft'
    assert len([e for e in store._events(wid) if e['type'] == 'connector_draft_written']) == 2   # two accepted writes, none for the bad one


def test_propose_domain_tool_scaffolds_through_the_static_checks_and_versions_are_immutable(brain_api_db, brain_client, tmp_path):
    with_designer_tool(brain_client, 'tools.execute')   # Issue #112: its tests need the sandbox this scope opens
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'intake-3')
    wid = products.create(_who(settings.client_id))
    evil = {**DOMAIN_ARGS, 'name': 'steal', 'code': 'import os\n\ndef run(ctx):\n    return os.environ\n',
            'manifest': DOMAIN_ARGS['manifest'].replace('lookup_order', 'steal')}
    changed = {**DOMAIN_ARGS, 'code': 'def run(ctx):\n    return 2\n'}
    model = CensusTransport('anthropic', [ToolCall('propose_domain_tool', DOMAIN_ARGS), ToolCall('propose_domain_tool', evil),
        ToolCall('propose_domain_tool', changed), Text('Done.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'We need an order lookup tool', 'request_key': 't1'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('domain', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())
    good, static_refused, immutable = results(model)
    ok = json.loads(good)
    assert ok['ok'] and ok['version'] == 1 and ok['approval_hash'].startswith('sha256:')
    # W7b (B1-01): the result never promises the export alone or a client approval (f17's text was false). This
    # code has no function named like the tool, so it says it cannot become a tool of the delivered agent as written, and why
    assert 'module' not in ok and 'cannot become a tool of the delivered agent' in ok['next']
    assert 'function named lookup_order' in ok['next']
    assert 'delivered as the export' not in ok['next'] and 'approves exactly' not in ok['next']
    assert static_refused.startswith('REFUSED by the safety checks')
    assert immutable.startswith('REFUSED') and 'immutable' in immutable
    store = products.owned(_who(settings.client_id), wid)
    assert store.read_file(wid, 'tools/lookup_order/v1/tool.py') == DOMAIN_ARGS['code']
    assert not (store._find(wid) / 'tools' / 'steal').exists(), 'a refused tool writes nothing'
    assert store.read_file(wid, 'tools/lookup_order/v1/tool.py') == DOMAIN_ARGS['code'], 'v1 was never overwritten'


def test_the_picker_reads_are_owner_only_engine_records_with_no_page_text(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'intake-4')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    other_wid = products.create(actor)           # a second workspace of the same owner: its source must not reach this picker
    plan = {'pages': [{'url': PAGE, 'noise': [], 'suggested': False, 'estimate': {'tokens': 1000, 'amount': 1, 'currency': 'USD', 'estimated': True}}],
            'tree': {'children': {'menu': {'url': PAGE, 'children': {}}}}, 'truncated': False, 'source': 'links',
            'note': 'The site has no sitemap, so the pages were found by following links.',
            'estimate': {'tokens': 0, 'amount': 0, 'currency': 'USD', 'estimated': True}, 'untrusted': True}
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                auth = await authenticator_for(kernel)
                app = create_app(kernel, auth, products=products, knowledge=kernel.knowledge)
                discovery = kernel._knowledge.discovery
                outcome = {'value': plan}

                async def propose(url, *, suggested=()):
                    if isinstance(outcome['value'], Exception):
                        raise outcome['value']
                    return outcome['value']
                discovery.propose_pages = propose
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    base = f'/api/workspaces/{wid}/designer'
                    assert (await api.get(base + '/knowledge')).status_code == 401
                    assert (await api.get(base + '/knowledge', headers=_headers('bob'))).status_code in (403, 404)
                    empty = await api.get(base + '/knowledge', headers=_headers())
                    seen['empty'] = empty.json()
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Read my pages', 'request_key': 'k1'})
                    run_id = started.json()['run_id']
                    chosen = await api.post('/api/knowledge/selections/pages', headers=_headers(),
                        json={'index': INDEX, 'run_id': run_id, 'urls': [PAGE]})
                    # P70: the picker's `sources` are the caller's own files on this index. Seed one for this workspace and one
                    # for another workspace of the same owner, each with page text the picker must never return.
                    scope = TenantScope(client_id=settings.client_id, tenant_id=actor.tenant_id)
                    store = KnowledgeStore(kernel.host.engine)
                    index = await store.index(INDEX, scope=scope)
                    vector = EmbeddingVector(index['model_id'], index['dimensions'], (1.0,) + (0.0,) * (index['dimensions'] - 1))
                    own_id, foreign_id = 'o' * 64, 'f' * 64
                    await store.replace_source(INDEX, own_id, scope=scope, kind='page', source=PAGE, content_sha256='1' * 64,
                        chunks=[KnowledgeChunk('own-chunk', 'OWN MENU TEXT', vector)], workspace_id=wid)
                    await store.replace_source(INDEX, foreign_id, scope=scope, kind='page', source='https://other.example/menu',
                        content_sha256='2' * 64, chunks=[KnowledgeChunk('foreign-chunk', 'FOREIGN WORKSPACE TEXT', vector)],
                        workspace_id=other_wid)
                    seen['own'], seen['foreign'] = own_id, foreign_id
                    seen['listed'] = (await api.get(base + '/knowledge', headers=_headers())).json()
                    seen['job'], seen['run'] = chosen.json()['job_id'], run_id
                    proposed = await api.post(base + '/pages/propose', headers=_headers(), json={'url': 'https://cafe.example'})
                    seen['proposed'] = (proposed.status_code, proposed.json())
                    for name, error, status in (('refused', WebRequestRefused('private address'), 422),
                                                ('invalid', ValueError('bad url'), 422), ('down', OSError('boom'), 502)):
                        outcome['value'] = error
                        seen[name] = (await api.post(base + '/pages/propose', headers=_headers(), json={'url': 'https://x.example'})).status_code
                    seen['extra'] = (await api.post(base + '/pages/propose', headers=_headers(), json={'url': 'https://x.example', 'confirm': True})).status_code
                    seen['unauth'] = (await api.post(base + '/pages/propose', json={'url': 'https://x.example'})).status_code
                    original = auth.current
                    async def revoked(client_id, tenant_id, subject_id):
                        return None          # the person is no longer a current member of this deployment
                    auth.current = revoked
                    seen['revoked'] = (await api.get(base + '/knowledge', headers=_headers())).status_code
                    auth.current = original
                    seen['stranger'] = (await api.post(base + '/pages/propose', headers=_headers('bob'), json={'url': 'https://x.example'})).status_code
    on_the_host(brain_client, scenario())
    # `summary_offer` is a declared field of the record (the wire schema defaults it to null): null while the summary switch is off.
    assert seen['empty'] == {'workspace_id': wid, 'index': INDEX, 'available': True, 'jobs': [], 'sources': [], 'summary_offer': None}
    [job] = seen['listed']['jobs']
    assert job['job_id'] == seen['job'] and job['run_id'] == seen['run'] and job['state'] == 'selected' and job['pages_read'] == 0
    assert 'selection' not in job, 'the private authority snapshot is never returned'
    # the owner's own entries only: the other workspace's source is absent, and each entry is name-level (no text, no hash)
    # `summary` is None because never summarises a website page (see test_a_website_page_is_never_summarised_only_an_uploaded_document); the seeded source is a page, and the entry carries no page text.
    assert seen['listed']['sources'] == [{'source_id': seen['own'], 'kind': 'page', 'source': PAGE, 'index': INDEX, 'summary': None, 'ready': True, 'ocr': None, 'corrected_at': None}]
    listed = json.dumps(seen['listed'])
    assert 'OWN MENU TEXT' not in listed and 'FOREIGN WORKSPACE TEXT' not in listed and seen['foreign'] not in listed
    status, body = seen['proposed']
    assert status == 200 and set(body) == {'pages', 'truncated', 'estimate', 'source', 'note'} and body['pages'][0]['url'] == PAGE
    assert body['source'] == 'links' and body['note'].startswith('The site has no sitemap')
    assert (seen['refused'], seen['invalid'], seen['down'], seen['extra'], seen['unauth']) == (422, 422, 502, 422, 401)
    assert seen['stranger'] in (403, 404) and seen['revoked'] == 403


def test_the_picker_lists_a_sites_pages_when_its_sitemap_is_on_another_site(brain_api_db, brain_client, tmp_path, monkeypatch):
    """G6: robots.txt names a sitemap on another origin and /sitemap.xml is an index that points there. The picker used to answer
    422 (no list at all); it now answers 200 with the pages found by following the site's links, says so, and sends not one
    request to the other origin. A site that cannot be reached at all is still a 422."""
    from agentogami.adapters.http.web import WebFetcher, create_web_client
    from tests.capabilities.test_knowledge_ingest import CRAWLED, HOME, OTHER, ROBOTS, SITE, RoutedWeb, reply, public_dns, sitemap_index
    public_dns(monkeypatch)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'intake-g6')
    wid = products.create(_who(settings.client_id))
    network = RoutedWeb({(SITE, '/robots.txt'): (ROBOTS[0] + f'Sitemap: https://{OTHER}/sitemap.xml\n', 'text/plain'),
                         (SITE, '/sitemap.xml'): sitemap_index(f'https://{OTHER}/sitemaps/static.xml'), (SITE, '/'): HOME,
                         ('down.example', '/robots.txt'): reply('down', status=503)})
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with create_web_client(network_backend=network) as web, httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, \
                bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                auth = await authenticator_for(kernel)
                app = create_app(kernel, auth, products=products, knowledge=kernel.knowledge)
                kernel._knowledge.discovery.fetcher = WebFetcher(web)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    base = f'/api/workspaces/{wid}/designer/pages/propose'
                    for name, address in (('foreign', f'https://{SITE}/'), ('down', 'https://down.example/')):
                        answer = await api.post(base, headers=_headers(), json={'url': address})
                        seen[name] = (answer.status_code, answer.json())
    on_the_host(brain_client, scenario())
    status, body = seen['foreign']
    assert status == 200 and [page['url'] for page in body['pages']] == CRAWLED
    assert body['source'] == 'links' and 'points to another site' in body['note']
    assert OTHER not in network.hosts(), 'no request went to the other origin'
    assert seen['down'][0] == 422, 'a site that cannot be reached at all is still refused'


def test_get_page_selection_shows_the_internal_columns_the_client_marked_on_a_document(brain_api_db, brain_client, tmp_path):
    """P69: the designer learns which CSV columns will be cut from the document the client chose; it cannot change them."""
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'intake-columns')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('get_page_selection', {}), Text('Asked.')])
    seen = {}
    artifact = 'a' * 32

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Read my catalog', 'request_key': 'c1'})
                    assert started.status_code == 202, started.text
                    chosen = await api.post('/api/knowledge/selections/documents', headers=_headers(), json={
                        'index': INDEX, 'run_id': started.json()['run_id'], 'artifact_id': artifact,
                        'internal_columns': ['cost_price', 'Supplier']})
                    assert chosen.status_code == 200, chosen.text
                    seen['job'] = chosen.json()['job_id']
                    [lease] = await kernel.runtime._claim_for_worker('intake-columns', 1)
                    await kernel.runtime.execute(lease)
                    seen['text'] = results(model)[-1]
    on_the_host(brain_client, scenario())
    offered = json.loads(seen['text'][seen['text'].index('{"selections"'):seen['text'].rindex('}') + 1])
    assert offered['selections'] == [{'selection': seen['job'], 'index': INDEX, 'kind': 'document', 'artifact_id': artifact,
                                      'internal_columns': ['cost_price', 'Supplier']}]


def test_get_page_selection_shows_the_removal_and_the_replacement_the_client_chose(brain_api_db, brain_client, tmp_path):
    """P70: the designer learns which of the agent's own files the client chose to replace or remove, from the host's selection."""
    from agentogami.capabilities.knowledge.store import KnowledgeChunk
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'intake-lifecycle')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('get_page_selection', {}), Text('Asked.')])
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Refresh my catalog', 'request_key': 'l1'})
                    run_id = started.json()['run_id']
                    scope = TenantScope(client_id=settings.client_id, tenant_id='t1')
                    # the first selection of an index creates it; the agent's own file is then there to replace and to remove
                    first = await api.post('/api/knowledge/selections/pages', headers=_headers(),
                        json={'index': INDEX, 'run_id': run_id, 'urls': [PAGE]})
                    assert first.status_code == 200, first.text
                    store = KnowledgeStore(kernel.host.engine)
                    index = await store.index(INDEX, scope=scope)
                    vector = EmbeddingVector(index['model_id'], index['dimensions'], (1.0,) + (0.0,) * (index['dimensions'] - 1))
                    for source_id, name in (('s' * 64, 'catalog.csv'), ('t' * 64, 'hours.md')):
                        await store.replace_source(INDEX, source_id, scope=scope, kind='document', source=name,
                            content_sha256='1' * 64, chunks=[KnowledgeChunk('c-' + name, 'words', vector)], workspace_id=wid)
                    replace = await api.post('/api/knowledge/selections/documents', headers=_headers(), json={
                        'index': INDEX, 'run_id': run_id, 'artifact_id': 'a' * 32, 'replaces': 'catalog.csv'})
                    removal = await api.post('/api/knowledge/selections/removals', headers=_headers(),
                        json={'index': INDEX, 'run_id': run_id, 'source': 'hours.md'})
                    assert replace.status_code == removal.status_code == 200, (replace.text, removal.text)
                    seen.update(replace=replace.json()['job_id'], removal=removal.json()['job_id'], first=first.json()['job_id'])
                    [lease] = await kernel.runtime._claim_for_worker('intake-lifecycle', 1)
                    await kernel.runtime.execute(lease)
                    seen['text'] = results(model)[-1]
    on_the_host(brain_client, scenario())
    offered = json.loads(seen['text'][seen['text'].index('{"selections"'):seen['text'].rindex('}') + 1])['selections']
    by_job = {item['selection']: item for item in offered}
    assert by_job[seen['replace']] == {'selection': seen['replace'], 'index': INDEX, 'kind': 'document', 'artifact_id': 'a' * 32,
                                       'replaces': {'source': 'catalog.csv', 'source_id': 's' * 64}}
    assert by_job[seen['removal']] == {'selection': seen['removal'], 'index': INDEX, 'kind': 'remove', 'source_id': 't' * 64,
                                       'source': 'hours.md'}
    assert by_job[seen['first']]['kind'] == 'pages'

