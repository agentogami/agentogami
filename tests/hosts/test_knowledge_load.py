"""/ 05.52: `agentogami knowledge load` embeds the knowledge a client export carried, through the project's own route.

Real Postgres and the real pgvector store. Only the embedding provider's wire is a stand-in (one offline transport)."""
import json
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Text, cast, select
from test_api import api_db, no_network, on_the_host  # noqa: F401 (fixtures)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, settings_for

from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.knowledge.store import chunk_rows, indexes, sources
from agentogami.contracts import SecretRef
from agentogami.hosts.cli import main
from agentogami.hosts.client_export_knowledge import KnowledgeExport, render_index
from agentogami.hosts.knowledge_load import KnowledgeLoadError, load_knowledge, read_export, render_load
from agentogami.hosts.settings import ENV_VAR

KEY = variable_for(SecretRef(secret='embedding/test-key'))


def exported(index='site', model='embed-test', dimensions=1536):
    """The export's own renderer, so the loader reads exactly what 05.44 writes."""
    chunks = []
    snapshot_sources = []
    for number, (kind, source, texts) in enumerate((
            ('page', 'https://shop.example/returns', ['You may return an unused item within 30 days.', 'Refunds take 5 days.']),
            ('document', 'allergens.md', ['Our brownies contain nuts.'])), 1):
        source_id = f'src{number}'
        snapshot_sources.append({'source_id': source_id, 'kind': kind, 'source': source, 'content_sha256': 'a' * 63 + str(number)})
        chunks.extend({'chunk_id': f'{source_id}-{position}', 'source_id': source_id, 'position': position, 'total': len(texts), 'text': text}
                      for position, text in enumerate(texts, 1))
    return render_index(KnowledgeExport(index, model, dimensions, tuple(snapshot_sources), tuple(chunks)))


def project(tmp_path, *, files=None, dimensions_supported=True):
    root = credential_root(tmp_path)

    def deploy(raw):
        raw['providers']['embedding-test'] = {'wire': 'openai', 'base_url': 'https://embedding.test/v1',
            'api_key': {'secret': 'embedding/test-key'}, 'models': {'embed-test': {
                'window': 8192, 'max_output': 1, 'embedding_dimensions_supported': dimensions_supported,
                'prices': {'currency': 'USD', 'input': 2_000_000, 'output': 0, 'cache_read': 0, 'cache_write': 0},
                'price_source': 'synthetic embedding fixture', 'price_date': date(2026, 10, 14)}}}
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    edit_yaml(root / 'agent.yaml', lambda raw: raw['models'].update(embedding={'model': 'embedding-test:embed-test', 'max_output_tokens': 1}))
    for relative, text in (exported() if files is None else files).items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    return root


def environment(api_db, tmp_path, root):
    settings = settings_for(api_db, tmp_path, root)
    return settings, {'AGENTOGAMI_DATABASE_URL': settings.database_url, 'AGENTOGAMI_CLIENT_ID': settings.client_id,
                      'AGENTOGAMI_CLIENT_ROOT': str(root), 'AGENTOGAMI_ARTIFACTS_DIR': str(tmp_path / 'blobs'), KEY: 'synthetic-embedding-key'}


class Route(httpx.AsyncBaseTransport):
    """The embedding provider: answers a constant vector per input; remembers what it was asked (never a key in a body)."""
    def __init__(self, dimensions=1536):
        self.asked, self.headers, self.attempts, self.dimensions = [], [], [], dimensions

    async def handle_async_request(self, request):
        payload = json.loads(request.content)
        self.asked.append(payload)
        self.headers.append(request.headers['authorization'])
        self.attempts.append(request.headers.get('x-agentogami-attempt-id'))
        return httpx.Response(200, json={'object': 'list', 'model': payload['model'], 'data': [
            {'object': 'embedding', 'index': n, 'embedding': [1.0] + [0.0] * (self.dimensions - 1)} for n in range(len(payload['input']))],
            'usage': {'prompt_tokens': 3, 'total_tokens': 3}})


async def stored(settings, tenant):
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.adapters.secrets import EnvSecretResolver
    async with bootstrap(settings, secrets=EnvSecretResolver({})) as host:
        async with host.engine.connect() as connection:
            index = (await connection.execute(select(indexes).where(indexes.c.client_id == settings.client_id,
                indexes.c.tenant_id == tenant))).mappings().all()
            source_rows = (await connection.execute(select(sources.c.source_id, sources.c.kind, sources.c.source).where(
                sources.c.client_id == settings.client_id, sources.c.tenant_id == tenant).order_by(sources.c.source_id))).mappings().all()
            chunks = (await connection.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.text,
                    cast(chunk_rows.c.lexical, Text).label('lexical')).where(
                chunk_rows.c.client_id == settings.client_id, chunk_rows.c.tenant_id == tenant).order_by(chunk_rows.c.chunk_id))).mappings().all()
    return [dict(r) for r in index], [dict(r) for r in source_rows], [dict(r) for r in chunks]


@pytest.mark.postgres
def test_the_exported_texts_are_embedded_through_the_projects_route_and_stored(api_db, tmp_path):
    from agentogami.testing.db import run_async
    root = project(tmp_path)
    settings, environ = environment(api_db, tmp_path, root)
    route = Route()

    results = load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))
    assert results == [{'index': 'site', 'sources': 2, 'chunks': 3, 'embedded': 3}]
    assert [len(item['input']) for item in route.asked] == [2, 1], 'one request per source, texts in order'
    assert all(item['model'] == 'embed-test' and item['dimensions'] == 1536 and item['encoding_format'] == 'float' for item in route.asked), ''
    assert set(route.headers) == {'Bearer synthetic-embedding-key'}, "the deploy file's own key reference"
    index, source_rows, chunks = run_async(stored(settings, settings.client_id))
    assert [(row['name'], row['model_id'], row['dimensions']) for row in index] == [('site', 'embed-test', 1536)]
    assert [(row['source_id'], row['kind']) for row in source_rows] == [('src1', 'page'), ('src2', 'document')]
    assert [row['chunk_id'] for row in chunks] == ['src1-1', 'src1-2', 'src2-1']
    # R1: the loader goes through replace_source, so its chunks hold the keyword terms too (and BM25 can find them).
    assert all(row['lexical'] for row in chunks) and "'brownies':2" in chunks[2]['lexical'] and "'30':8" in chunks[0]['lexical']
    # A second load is a refresh, not a copy.
    assert load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Route()))[0]['embedded'] == 3
    assert len(run_async(stored(settings, settings.client_id))[2]) == 3
    # The account that will search it is named, and only that account holds it.
    load_knowledge(env='dev', tenant='t1', environ=environ, http_client=httpx.AsyncClient(transport=Route()))
    assert len(run_async(stored(settings, 't1'))[2]) == 3 and len(run_async(stored(settings, settings.client_id))[2]) == 3
    assert [item['index'] for item in load_knowledge(env='dev', index='site', environ=environ, dry_run=True)] == ['site']


def long_export(chunks=30, chars=2400):
    """One document whose chunks together pass an 8192-token window many times over, as the 615 report or Paper_39 do."""
    texts = [f'Section {n}. ' + ('innovation policy and startup ecosystems ' * (chars // 42)) for n in range(1, chunks + 1)]
    source = {'source_id': 'src1', 'kind': 'document', 'source': 'long-report.pdf', 'content_sha256': 'b' * 64}
    rows = [{'chunk_id': f'src1-{n}', 'source_id': 'src1', 'position': n, 'total': len(texts), 'text': text}
            for n, text in enumerate(texts, 1)]
    return render_index(KnowledgeExport('site', 'embed-test', 1536, (source,), tuple(rows))), texts


@pytest.mark.postgres
def test_a_long_document_is_sent_in_requests_that_fit_the_models_window(api_db, tmp_path):
    """ratchet: production 2026-11-08, Go live of an 8-document agent on baai/bge-m3 (window 8194) failed three times on
    HTTP 429 while the load sent 100 chunks per request. The load now splits like an ingest (P64): each request's estimate fits
    the deploy file's window, the texts stay in order, and every chunk is stored."""
    from agentogami.kernel.events.estimate import estimate_tokens_rough
    from agentogami.kernel.gateway.model import FRAMING_TOKENS
    from agentogami.testing.db import run_async
    files, texts = long_export()
    root = project(tmp_path, files=files)
    settings, environ = environment(api_db, tmp_path, root)
    route = TextRoute()
    results = load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))
    assert results == [{'index': 'site', 'sources': 1, 'chunks': 30, 'embedded': 30}]
    assert len(route.asked) > 1, 'one request of 30 long chunks would pass the window'
    for item in route.asked:
        assert sum(estimate_tokens_rough(text) for text in item['input']) + FRAMING_TOKENS <= 8192
        assert len(item['input']) <= 100
    assert [text for item in route.asked for text in item['input']] == texts, 'in order, each once'
    assert len(set(route.attempts)) == len(route.asked), 'each request its own admitted attempt'
    stored_vectors = run_async(embeddings_of(settings, settings.client_id))
    assert len(stored_vectors) == 30
    assert all(stored_vectors[f'src1-{n}'] == pytest.approx(TextRoute.vector_of(text)) for n, text in enumerate(texts, 1)), \
        "each chunk holds its own text's vector, across the request boundaries"


class TextRoute(Route):
    """The provider, answering a vector derived from each text: a chunk stored with another text's vector shows."""
    @staticmethod
    def vector_of(text, dimensions=1536):
        return [1.0, (sum(map(ord, text)) % 997) / 997.0, (len(text) % 89) / 89.0] + [0.0] * (dimensions - 3)

    async def handle_async_request(self, request):
        payload = json.loads(request.content)
        self.asked.append(payload)
        self.headers.append(request.headers['authorization'])
        self.attempts.append(request.headers.get('x-agentogami-attempt-id'))
        return httpx.Response(200, json={'object': 'list', 'model': payload['model'], 'data': [
            {'object': 'embedding', 'index': n, 'embedding': self.vector_of(text, self.dimensions)}
            for n, text in enumerate(payload['input'])], 'usage': {'prompt_tokens': 3, 'total_tokens': 3}})


async def embeddings_of(settings, tenant):
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.hosts.bootstrap import bootstrap
    async with bootstrap(settings, secrets=EnvSecretResolver({})) as host:
        async with host.engine.connect() as connection:
            rows = (await connection.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.embedding).where(
                chunk_rows.c.client_id == settings.client_id, chunk_rows.c.tenant_id == tenant))).all()
    return {chunk_id: [float(value) for value in (json.loads(vector) if isinstance(vector, str) else vector)] for chunk_id, vector in rows}


@pytest.mark.postgres
def test_a_route_without_dimension_selection_keeps_its_own_size_and_the_store_must_know_it(api_db, tmp_path):
    root = project(tmp_path, dimensions_supported=False)
    settings, environ = environment(api_db, tmp_path, root)
    route = Route(dimensions=768)
    load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))
    assert all('dimensions' not in item for item in route.asked), 'a route that does not select a size is not asked for one'
    from agentogami.testing.db import run_async
    assert run_async(stored(settings, settings.client_id))[0][0]['dimensions'] == 768
    other = project(tmp_path / 'other', dimensions_supported=False)
    _, other_env = environment(api_db, tmp_path / 'other', other)
    with pytest.raises(KnowledgeLoadError, match='size the store was not migrated for'):
        load_knowledge(env='dev', environ=other_env, http_client=httpx.AsyncClient(transport=Route(dimensions=100)))


@pytest.mark.postgres
def test_an_index_that_already_holds_another_model_refuses_and_changes_nothing(api_db, tmp_path):
    root = project(tmp_path)
    settings, environ = environment(api_db, tmp_path, root)
    load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Route()))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: raw['providers']['embedding-test'].update(
        models={'embed-other': {**raw['providers']['embedding-test']['models']['embed-test']}}))
    edit_yaml(root / 'agent.yaml', lambda raw: raw['models'].update(embedding={'model': 'embedding-test:embed-other', 'max_output_tokens': 1}))
    with pytest.raises(KnowledgeLoadError, match='another embedding model'):
        load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Route()))
    from agentogami.testing.db import run_async
    assert [row['model_id'] for row in run_async(stored(settings, settings.client_id))[0]] == ['embed-test']


# ---- the export is checked against itself before a request is sent ----------------------------------------------------------


def test_a_torn_or_foreign_export_is_refused_before_anything_is_sent(tmp_path):
    base = exported()
    manifest = json.loads(base['knowledge/site/manifest.json'])
    lines = base['knowledge/site/chunks.jsonl'].splitlines()

    def refused(files, match, name):
        root = project(tmp_path / name, files=files)
        with pytest.raises(KnowledgeLoadError, match=match):
            read_export(root)
    refused({**base, 'knowledge/site/chunks.jsonl': '\n'.join(lines[:-1]) + '\n'}, 'does not match its chunks', 'missing')
    refused({**base, 'knowledge/site/chunks.jsonl': '\n'.join([*lines, json.dumps({**json.loads(lines[0]), 'source_id': 'stranger', 'chunk_id': 'x'})]) + '\n'},
            'does not list', 'stranger')
    inflated = {**manifest, 'sources': [{**manifest['sources'][0], 'chunks': 9}, *manifest['sources'][1:]]}
    refused({**base, 'knowledge/site/manifest.json': json.dumps(inflated)}, 'does not match its chunks', 'count')
    refused({**base, 'knowledge/site/manifest.json': json.dumps({**manifest, 'format': 'something/9'})}, 'not a knowledge export', 'format')
    refused({**base, 'knowledge/site/manifest.json': json.dumps({**manifest, 'index': 'other'})}, 'not a knowledge export', 'index')
    refused({**base, 'knowledge/site/chunks.jsonl': 'not json\n'}, 'not readable', 'garbage')
    refused({**base, 'knowledge/site/chunks.jsonl': '\n'.join(lines).replace('"position": 1', '"position": 7', 1) + '\n'}, 'does not match', 'order')
    with pytest.raises(KnowledgeLoadError, match='no knowledge folder'):
        read_export(project(tmp_path / 'none', files={}))
    with pytest.raises(KnowledgeLoadError, match='not in this project'):
        read_export(project(tmp_path / 'idx'), 'missing')
    with pytest.raises(KnowledgeLoadError, match='not an index name'):
        read_export(project(tmp_path / 'idx2'), '../etc')


def test_the_loader_needs_the_projects_own_embedding_role(api_db, tmp_path):
    root = project(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw['models'].pop('embedding'))
    _, environ = environment(api_db, tmp_path, root)
    with pytest.raises(KnowledgeLoadError, match='no `embedding` model role'):
        load_knowledge(env='dev', environ=environ, dry_run=True)


# ---- the command ----------------------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_the_cli_runs_it_prints_counts_only_and_says_what_is_wrong_in_one_line(api_db, tmp_path, monkeypatch, capsys):
    root = project(tmp_path)
    _, environ = environment(api_db, tmp_path, root)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    assert main(['knowledge', 'load', '--dry-run']) == 0
    assert capsys.readouterr().out.strip() == 'site: would embed 3 chunk(s) of 2 source(s)'
    assert main(['knowledge', 'load', '--dry-run', '--json']) == 0
    assert json.loads(capsys.readouterr().out) == {'dry_run': True, 'indexes': [{'index': 'site', 'sources': 2, 'chunks': 3, 'embedded': 0}]}
    assert main(['knowledge', 'load', '--index', 'nope', '--dry-run']) == 2
    err = capsys.readouterr().err
    assert err.strip() == 'agentogami knowledge load: knowledge/nope is not in this project'
    assert 'embedding' not in err and 'synthetic-embedding-key' not in err
    assert main(['knowledge', 'load', '--tenant', ' ']) == 2
    assert main(['knowledge']) == 2
    assert render_load([{'index': 'a', 'sources': 1, 'chunks': 2, 'embedded': 2}], as_json=False) == 'a: embedded 2 chunk(s) of 1 source(s)'


# ---- review nits: nothing is paid for before the index is checked, and a provider's refusal prints a status only -----------------


class Refusing(httpx.AsyncBaseTransport):
    def __init__(self, status=None):
        self.status, self.asked = status, 0

    async def handle_async_request(self, request):
        self.asked += 1
        if self.status is None:
            raise httpx.ConnectError('the route is down', request=request)
        return httpx.Response(self.status, json={'error': {'message': 'Incorrect API key provided: sk-proj-****masked1234.'}})


@pytest.mark.postgres
def test_an_index_holding_another_model_refuses_before_a_single_text_is_embedded(api_db, tmp_path):
    root = project(tmp_path)
    settings, environ = environment(api_db, tmp_path, root)
    load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Route()))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: raw['providers']['embedding-test'].update(
        models={'embed-other': {**raw['providers']['embedding-test']['models']['embed-test']}}))
    edit_yaml(root / 'agent.yaml', lambda raw: raw['models'].update(embedding={'model': 'embedding-test:embed-other', 'max_output_tokens': 1}))
    route = Route()
    with pytest.raises(KnowledgeLoadError, match='another embedding model'):
        load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))
    assert route.asked == [], 'the first source was not embedded (and paid for) before the mismatch was found'


@pytest.mark.postgres
@pytest.mark.parametrize('status', [401, 429, 500])
def test_a_provider_refusal_prints_its_status_and_never_its_body(api_db, tmp_path, status, monkeypatch, capsys):
    monkeypatch.setattr('agentogami.kernel.gateway.embeddings._sleep', _no_wait)   # A 429 or a 500 is retried first
    root = project(tmp_path)
    _, environ = environment(api_db, tmp_path, root)
    route = Refusing(status)
    with pytest.raises(KnowledgeLoadError) as refused:
        load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))
    assert str(refused.value) == f'the embedding route refused the request (HTTP {status})'
    assert 'sk-proj' not in str(refused.value) and 'masked' not in str(refused.value)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr('agentogami.hosts.knowledge_load._openai_embed', lambda *a, **k: _failing(status))
    assert main(['knowledge', 'load']) == 2
    out = capsys.readouterr()
    assert out.err.strip() == f'agentogami knowledge load: the embedding route refused the request (HTTP {status})' and 'sk-proj' not in out.err + out.out


async def _no_wait(_seconds):
    return None


async def _failing(status):
    async def embed(texts, dimensions):
        raise KnowledgeLoadError(f'the embedding route refused the request (HTTP {status})')
    return embed


@pytest.mark.postgres
def test_an_unreachable_route_is_one_plain_line(api_db, tmp_path, monkeypatch):
    monkeypatch.setattr('agentogami.kernel.gateway.embeddings._sleep', _no_wait)   # Retried first
    root = project(tmp_path)
    _, environ = environment(api_db, tmp_path, root)
    with pytest.raises(KnowledgeLoadError, match='^the embedding route could not be reached$'):
        load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Refusing()))


async def recorded_attempts(settings):
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.kernel.state import tables
    async with bootstrap(settings, secrets=EnvSecretResolver({})) as host:
        async with host.engine.connect() as connection:
            rows = (await connection.execute(select(tables.reservations).where(
                tables.reservations.c.client_id == settings.client_id).order_by(tables.reservations.c.created_at))).mappings().all()
    return [dict(row) for row in rows]


@pytest.mark.postgres
def test_the_re_embedding_is_an_admitted_recorded_attempt_under_the_operators_budget(api_db, tmp_path):
    """A2-07, each request of a load is a reservation made before it is sent (its id rides on the request) and
    settled with the usage the route reported (3 tokens at USD 2 a million = 6 micro-units), under the operator's day rows."""
    from agentogami.testing.db import run_async
    root = project(tmp_path)
    settings, environ = environment(api_db, tmp_path, root)
    route = Route()
    load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))
    attempts = run_async(recorded_attempts(settings))
    assert [(row['role'], row['model'], row['status'], row['actual'], row['held']) for row in attempts] == [
        ('embedding', 'embed-test', 'settled', 6, 0)] * 2, 'one recorded attempt for each request of the load'
    assert [row['attempt_id'] for row in attempts] == route.attempts, 'the attempt that was recorded is the one that was sent'
    assert {row['tenant_id'] for row in attempts} == {settings.client_id}
    assert all(row['run_id'].startswith('operator:knowledge-load:') and row['bound'] > 6 for row in attempts)
    assert 'root_run' in {key['kind'] for key in attempts[0]['scopes']}, "the step has a root-run row of its own, with the agent's per-run cap"


@pytest.mark.postgres
def test_a_load_the_budget_refuses_sends_nothing(api_db, tmp_path):
    from agentogami.testing.db import run_async
    root = project(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw['budget'].update(per_deployment_day=0))
    settings, environ = environment(api_db, tmp_path, root)
    route = Route()
    with pytest.raises(KnowledgeLoadError, match='budget'):
        load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))
    assert route.asked == [], 'the embedding route was never asked'
    assert run_async(stored(settings, settings.client_id))[0] == [], 'nothing was stored'
    assert run_async(recorded_attempts(settings)) == []


@pytest.mark.postgres
@pytest.mark.parametrize('answered,written', [(0, 0), (1, 1)], ids=['refused at the first request', 'refused after one source'])
def test_a_failed_load_says_whose_refusal_it_was_and_whether_it_wrote_anything(api_db, tmp_path, monkeypatch, capsys, answered, written):
    """The deployer loads the version that answers again only when the failed load may have changed its knowledge, so the load says so
    itself: `written` counts a source before the store is asked to replace it."""
    from agentogami.testing.db import run_async
    root = project(tmp_path)
    settings, environ = environment(api_db, tmp_path, root)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    asked = []

    async def route(*_args, **_kwargs):
        async def embed(texts, dimensions):
            asked.append(len(texts))
            if len(asked) > answered:
                raise KnowledgeLoadError('the embedding route refused the request (HTTP 402)', code='route')
            return [[1.0] + [0.0] * 1535 for _ in texts]
        return embed
    monkeypatch.setattr('agentogami.hosts.knowledge_load._openai_embed', route)
    assert main(['knowledge', 'load', '--json']) == 2
    out = capsys.readouterr()
    assert json.loads(out.out) == {'error': 'the embedding route refused the request (HTTP 402)', 'code': 'route', 'written': written}
    assert out.err.strip() == 'agentogami knowledge load: the embedding route refused the request (HTTP 402)'
    assert len(run_async(stored(settings, settings.client_id))[1]) == written
