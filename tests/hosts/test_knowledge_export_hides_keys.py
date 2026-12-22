"""A key-shaped literal in knowledge text is hidden in the export, never a reason to refuse Go live.

An agent built over developer documentation could not go live: the docs' example setting lines (`OPENROUTER_API_KEY=sk-or-v1-...`,
`-e POSTGRES_PASSWORD=...`) tripped the credential check, and the export refused with "remove it and ingest again", which the owner
cannot do for a public page. Now every span the check objects to is replaced, character for character, by `«redacted»` and
padding, in each chunk text, summary and anatomy string; the manifest counts the hidden spans per source (never the value); a
text that still trips after hiding refuses as before (fail closed), and so does a page address with credentials.

The guard is tested by its attack: each credential shape the check knows, in each place, is absent from every exported file.
Values are built at runtime, so this file holds no literal key.
"""
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from test_api import api_db, no_network, on_the_host  # noqa: F401 (fixtures)
from test_client_export_guards import export_inputs  # noqa: F401 (fixture)
from test_golive import owned  # noqa: F401 (fixture)

from agentogami.capabilities.knowledge.ingest import chunk_body
from agentogami.hosts import client_export_knowledge as export_module
from agentogami.hosts.client_export_knowledge import (KnowledgeExport, KnowledgeExportRefused, hide_secret_literals,
                                                      holds_secret_literal, render_index)
from agentogami.hosts.knowledge_load import _place_ok, read_export

ROOT = Path(__file__).resolve().parents[2]
BEFORE, AFTER = 'Ordinary words before.', 'Ordinary words after.'

# (name, the text that carries it, the values that must never leave)
_TOKEN = 'Q7xK2mN9pL4vR8tY3wZ6aB1cD5eF0gH'
_PEM_BODY = ('MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun',
             'VTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u+qKhbwKfBstIs+bMY2Zkp18gnTxK')
SHAPES = [
    ('openai project key', 'Use sk-' + 'proj-' + _TOKEN + ' here.', ['proj-' + _TOKEN]),
    ('stripe live key', 'Stripe: sk_' + 'live_' + _TOKEN, ['live_' + _TOKEN]),
    ('github fine-grained token', 'token github_' + 'pat_' + _TOKEN + '_11AB', ['pat_' + _TOKEN]),
    ('gitlab token', 'glpat' + '-' + _TOKEN[:20] + ' for CI', [_TOKEN[:20]]),
    ('jwt', 'Bearer-less eyJ' + 'hbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U',
     ['hbGciOiJIUzI1NiJ9', 'dozjgNryP4J3jVmNHl0w5N']),
    ('private key block', '-----BEGIN RSA ' + 'PRIVATE KEY-----\n' + '\n'.join(_PEM_BODY) + '\n-----END RSA ' + 'PRIVATE KEY-----',
     ['BEGIN RSA', *_PEM_BODY]),
    ('url with user and password', 'Clone https://deploy:' + 'Hunter2Secret99' + '@git.example.com/repo.git now', ['Hunter2Secret99']),
    ('database url', 'DSN postgres://app:' + 'S3cretPassw0rd' + '@db.example:5432/app', ['S3cretPassw0rd']),
    ('bare token url', 'Fetch https://' + _TOKEN[:16] + '@github.com/org/repo', [_TOKEN[:16]]),
    ('authorization header', 'Authorization: Bearer ' + 'Zm9vYmFyYmF6' + 'cXV4MTIzNDU2Nzg5MA', ['Zm9vYmFyYmF6cXV4']),
    ('api key header', 'x-api-key: ' + 'a8f3' + 'K29dLm7Qw2Xz', ['a8f3K29dLm7Qw2Xz']),
    ('credential assignment', 'OPENROUTER_API_KEY=' + 'or-v1-' + 'c0ffee' * 6, ['c0ffee' * 6]),
    ('short password assignment', 'run -e DB_PASSWORD=' + 'pw' + '42 now', ['pw42']),
    ('lowercase assignment', 'set client_secret = ' + 'Xy7' + 'Qw9Er3Ty5Ui1' + ' in the file', ['Xy7Qw9Er3Ty5Ui1']),
    ('telegram bot token', 'bot' + '123456789:' + 'AAH' + _TOKEN, ['AAH' + _TOKEN]),
]


def _source(n=1, **extra):
    return {'source_id': f'src{n}', 'kind': 'page', 'source': f'https://docs.example/p{n}', 'content_sha256': f'{n}' * 64, **extra}


def _export(texts, **extra):
    chunks = tuple({'chunk_id': f'src1-{n}', 'source_id': 'src1', 'position': n, 'total': len(texts), 'text': text}
                   for n, text in enumerate(texts, 1))
    return KnowledgeExport('docs', 'embed-test', 1536, (_source(**extra),), chunks)


def _every_string(files):
    return [text for text in files.values()] + [line['text'] for line in map(json.loads, files['knowledge/docs/chunks.jsonl'].splitlines())]


def test_developer_docs_example_setting_lines_export_with_the_values_hidden():
    """The regression: the old code refused this index ("hold a secret-shaped literal; remove it and ingest again")."""
    quickstart = ('## Quickstart\n\nPut your key in `.env`:\n\n'
                  'OPENROUTER_API_KEY=sk-or-v1-...\nANTHROPIC_API_KEY=sk-ant-...\n\n'
                  'Start the database: docker run -e POSTGRES_PASSWORD=agentogami -p 5432:5432 pgvector/pgvector\n'
                  'export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=<your key>\n')
    files = render_index(_export([quickstart]))
    text = json.loads(files['knowledge/docs/chunks.jsonl'])['text']
    for name in ('OPENROUTER_API_KEY=', 'ANTHROPIC_API_KEY=', 'POSTGRES_PASSWORD=', 'export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY',
                 '## Quickstart', 'docker run', '-p 5432:5432'):
        assert name in text, name
    assert 'sk-or-v1-...' not in text and 'sk-ant-...' not in text and 'POSTGRES_PASSWORD=agentogami' not in text
    assert '«redacted»' in text and not holds_secret_literal(text)
    assert len(text) == len(quickstart), 'hidden in place, character for character'
    assert json.loads(files['knowledge/docs/manifest.json'])['sources'][0]['hidden_spans'] >= 3


@pytest.mark.parametrize('place', ['chunk', 'summary', 'anatomy'])
@pytest.mark.parametrize('name,shape,values', SHAPES, ids=[shape[0] for shape in SHAPES])
def test_every_credential_shape_is_absent_from_every_exported_file_and_the_words_around_it_stay(name, shape, values, place):
    assert holds_secret_literal(shape), f'{name}: the check must object to the attack text itself'
    planted = f'{BEFORE} {shape} {AFTER}'
    extra = {}
    texts = [planted if place == 'chunk' else 'A plain chunk.']
    if place == 'summary':
        extra['summary'] = planted
    elif place == 'anatomy':
        extra['anatomy'] = {'version': 1, 'sections': [{'id': 's1', 'title': planted, 'start': 0, 'end': 10}], 'terms': [planted],
                            'opening': planted}
    files = render_index(_export(texts, **extra))
    for value in values:
        for content in files.values():
            assert value.encode() not in content.encode(), f'{name} in {place}: {value[:6]}… crossed the export'
            assert value.encode() not in json.dumps(content).encode()
    for string in _every_string(files):
        assert not holds_secret_literal(string)
    decoded = json.dumps([json.loads(line) for line in files['knowledge/docs/chunks.jsonl'].splitlines()]
                         + [json.loads(files['knowledge/docs/manifest.json'])], ensure_ascii=False)
    assert BEFORE in decoded and AFTER in decoded
    assert '«redacted»' in decoded or '****' in decoded, 'a value too short for the marker is padded'


def test_a_private_key_split_over_two_chunks_is_hidden_in_both():
    first = 'Setup notes.\n-----BEGIN OPENSSH ' + 'PRIVATE KEY-----\n' + _PEM_BODY[0]
    second = _PEM_BODY[1] + '\n-----END OPENSSH ' + 'PRIVATE KEY-----\nThat is all.'
    files = render_index(_export([first, second]))
    lines = [json.loads(line)['text'] for line in files['knowledge/docs/chunks.jsonl'].splitlines()]
    assert lines[0].startswith('Setup notes.\n') and lines[1].endswith('\nThat is all.')
    for body in _PEM_BODY:
        assert all(body not in text for text in files.values())
    assert [len(text) for text in lines] == [len(first), len(second)]


def test_the_manifest_counts_hidden_spans_per_source_and_holds_no_value():
    value = 'c0ffee' * 6
    sources = (_source(1), _source(2))
    chunks = ({'chunk_id': 'a', 'source_id': 'src1', 'position': 1, 'total': 1, 'text': f'API_TOKEN={value}\nSECRET_KEY={value}'},
              {'chunk_id': 'b', 'source_id': 'src2', 'position': 1, 'total': 1, 'text': 'Nothing to hide.'})
    manifest = json.loads(render_index(KnowledgeExport('docs', 'm', 1536, sources, chunks))['knowledge/docs/manifest.json'])
    first, second = manifest['sources']
    assert first['hidden_spans'] == 2 and type(first['hidden_spans']) is int
    assert 'hidden_spans' not in second, 'a source with nothing hidden exports exactly what it always did'
    assert value not in json.dumps(manifest)


def test_a_text_that_still_trips_after_hiding_refuses_the_export(monkeypatch):
    """Fail closed: when hiding cannot clear a text, the export refuses as it always did, by position only."""
    monkeypatch.setattr(export_module, 'hide_secret_literals',
                        lambda text, *, inside_key=False: export_module.Hidden(text, 0, False))
    value = 'c0ffee' * 6
    with pytest.raises(KnowledgeExportRefused, match=r"^knowledge: source 1 of index 'docs' holds a secret-shaped literal") as refused:
        render_index(_export([f'API_TOKEN={value}']))
    assert value not in str(refused.value)


@pytest.mark.parametrize('page', ['https://user:hunter2pw@docs.example/help', 'https://docs.example/help?token=' + 'abc123def456' * 2])
def test_a_page_address_with_credentials_still_refuses(page):
    """The address is the source's label and part of the export digest: it is never rewritten, so it refuses as before."""
    export = KnowledgeExport('docs', 'm', 1536, ({**_source(), 'source': page},),
                             ({'chunk_id': 'a', 'source_id': 'src1', 'position': 1, 'total': 1, 'text': 'Fine.'},))
    with pytest.raises(KnowledgeExportRefused, match='source 1 .* holds a secret-shaped literal') as refused:
        render_index(export)
    assert 'hunter2' not in str(refused.value) and 'abc123' not in str(refused.value)


def test_a_structured_chunk_keeps_its_span_and_loads_on_the_served_side(tmp_path):
    """A body is `text[-(end_char - start_char):]` (`ingest.chunk_body`) and anatomy offsets index the cleaned text, so hiding keeps
    every length: the exported place still slices exactly the (hidden) body and `agentogami knowledge load` accepts the export."""
    body = 'Configure the client.\nAPI_TOKEN=' + 'c0ffee' * 6 + '\nThen restart.'
    header = 'guide.pdf › Setup · p. 2\n\n'
    chunk = {'chunk_id': 'a', 'source_id': 'src1', 'position': 1, 'total': 1, 'text': header + body,
             'section_id': 's1', 'start_char': 120, 'end_char': 120 + len(body), 'page_from': 2, 'page_to': 2}
    anatomy = {'version': 1, 'chars': 400, 'sections': [{'id': 's1', 'title': 'Setup', 'start': 120, 'end': 120 + len(body)}]}
    files = render_index(KnowledgeExport('docs', 'm', 1536, (_source(kind='document', anatomy=anatomy),), (chunk,)))
    line = json.loads(files['knowledge/docs/chunks.jsonl'])
    assert (line['start_char'], line['end_char'], line['section_id']) == (120, 120 + len(body), 's1')
    hidden = chunk_body(line['text'], line['start_char'], line['end_char'])
    assert hidden.startswith('Configure the client.\nAPI_TOKEN=«redacted»') and hidden.endswith('\nThen restart.')
    assert _place_ok(line) and line['text'].startswith(header)
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding='utf-8')
    loaded = read_export(tmp_path)
    assert loaded[0]['sources'][0]['pieces'][0]['text'] == line['text']
    assert loaded[0]['sources'][0]['content_sha256'] == '1' * 64, 'the digest of what was ingested is unchanged'


def test_hiding_every_markdown_file_of_this_repository_leaves_nothing_the_check_objects_to():
    """Developer documentation is the case that failed: every Markdown file here, hidden whole, passes the check afterwards."""
    names = subprocess.run(['git', 'ls-files', '*.md'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    tripped = 0
    for name in names:
        text = (ROOT / name).read_text(encoding='utf-8', errors='replace')
        if holds_secret_literal(text):
            tripped += 1
        hidden = hide_secret_literals(text)
        assert not holds_secret_literal(hidden.text), name
        assert len(hidden.text) == len(text), name
    assert tripped, 'some documentation here holds example keys; the test would prove nothing otherwise'


def test_go_live_with_key_shaped_knowledge_writes_its_serve_request_and_ships_no_value(tmp_path, owned, export_inputs):
    """The go-live path of the defect: the export of an agent whose knowledge holds example keys was refused with
    `refusal_cause='knowledge'` ("its knowledge could not be packaged"); now the real export packages it and Go live writes its request."""
    from test_client_export_sources import build, knowledge_spec, members, redeploy, respec, snapshot
    from test_golive import Exporter, click, golive_of, request_id_for, requests_of, run

    products, store, wid, alice = owned
    spec, deploy = export_inputs
    deploy = redeploy(deploy, providers={**deploy.model_dump(mode='json')['providers'], 'embedding-test': {
        'wire': 'openai', 'base_url': 'https://embedding.test/v1', 'api_key': {'secret': 'embedding/test-key'}, 'models': {'embed-test': {
            'window': 8192, 'max_output': 1, 'prices': {'currency': 'USD', 'input': 2_000_000, 'output': 0, 'cache_read': 0, 'cache_write': 0},
            'price_source': 'synthetic embedding fixture', 'price_date': '2026-10-14'}}}})
    spec = knowledge_spec(spec)
    spec = respec(spec, models={**spec.model_dump(mode='json')['models'],
                                'embedding': {'model': 'embedding-test:embed-test', 'max_output_tokens': 1}})
    value = 'c0ffee' * 6
    data = build((spec, deploy), tmp_path,
                 knowledge={'manuals': snapshot(texts=(f'Set OPENROUTER_API_KEY={value} in .env.', '-e POSTGRES_PASSWORD=agentogami'))})
    golive = golive_of(tmp_path, products, alice, exporter=Exporter(data))
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    view = run(golive.view(alice, wid))
    assert view.status != 'failed' and view.refusal_cause is None, view.reason
    rid = request_id_for(wid, event)
    assert requests_of(tmp_path) == [f'{rid}.json']
    shipped = members((tmp_path / 'spool' / 'requests' / f'{rid}.zip').read_bytes())
    assert all(value.encode() not in data and b'POSTGRES_PASSWORD=agentogami' not in data for data in shipped.values())
    assert b'OPENROUTER_API_KEY=\xc2\xabredacted\xc2\xbb' in shipped['knowledge/manuals/chunks.jsonl']


@pytest.mark.postgres
def test_agentogami_knowledge_load_stores_the_hidden_export_and_the_body_read_back_is_the_hidden_one(api_db, tmp_path):
    """The served side: the loader's checks and the store's CHECK constraints take the hidden structured chunk as it is, and the
    reading tools' `chunk_body` of the stored row is the hidden body (no value, same span)."""
    from test_knowledge_load import Route, environment, project, stored
    from agentogami.hosts.knowledge_load import load_knowledge
    from agentogami.testing.db import run_async

    value = 'c0ffee' * 6
    body = f'Configure the client.\nAPI_TOKEN={value}\nThen restart.'
    chunk = {'chunk_id': 'src1-1', 'source_id': 'src1', 'position': 1, 'total': 1, 'text': 'guide.pdf › Setup · p. 2\n\n' + body,
             'section_id': 's1', 'start_char': 120, 'end_char': 120 + len(body), 'page_from': 2, 'page_to': 2}
    files = render_index(KnowledgeExport('site', 'embed-test', 1536, (_source(kind='document', source='guide.pdf'),), (chunk,)))
    root = project(tmp_path, files=files)
    settings, environ = environment(api_db, tmp_path, root)
    route = Route()
    assert load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=route))[0]['embedded'] == 1
    assert value not in json.dumps(route.asked), 'the embedding route is never sent the value'
    (text,) = [row['text'] for row in run_async(stored(settings, settings.client_id))[2]]
    assert value not in text and chunk_body(text, 120, 120 + len(body)).startswith('Configure the client.\nAPI_TOKEN=«redacted»')
