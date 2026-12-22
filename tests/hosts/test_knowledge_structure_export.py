"""R4 (STUDY-2026-11 4.4, 9, 11) in a client export and `agentogami knowledge load`: structured chunks carry their section, span and
pages, and the source carries its anatomy; the export `FORMAT` is unchanged and every new field optional, so an old export loads and a
new one round-trips. The anatomy holds document text (titles, terms, removed lines), so it is scanned like the chunk text and counted
into the export's byte ceiling.
"""
import json

import httpx
import pytest
from sqlalchemy import select

from test_client_export_knowledge import host_of
from test_knowledge_load import Route, environment, exported, project
from test_api import api_db, no_network, on_the_host  # noqa: F401 (fixtures)
from test_quality_knowledge_sources import PAGE, SID, TEXT, attributed_run, db, fresh_index, ingest, vector  # noqa: F401

from agentogami.capabilities.knowledge.anatomy import MAX_ANATOMY_BYTES
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows, sources
from agentogami.contracts import TenantScope
from agentogami.hosts import client_export_knowledge as export_module
from agentogami.hosts.client_export_knowledge import FORMAT, KnowledgeExport, KnowledgeExportRefused, read_owned_index, render_index
from agentogami.hosts.knowledge_load import KnowledgeLoadError, load_knowledge, read_export

OWN = TenantScope(client_id='c1', tenant_id='t1')
ANATOMY = {'version': 1, 'method': 'toc', 'pages': 2, 'page_starts': [0, 30],
           'sections': [{'id': 's1', 'title': 'Returns', 'path': 'Returns', 'start': 0, 'end': 60, 'page_from': 1, 'page_to': 2}],
           'terms': ['refund'], 'removed_lines': ['Acme Corp report'], 'opening': 'You may return an unused item.'}


def structured_chunks(text=TEXT):
    return [KnowledgeChunk('chunk-returns', f'doc.pdf › Returns · p. 1–2\n\n{text}', vector(1., 0., 0.), None, 's1', 0, len(text), 1, 2)]


async def write_structured(store, index, anatomy=ANATOMY, chunks=None):
    await store.replace_source(index, SID, scope=OWN, kind='page', source=PAGE, content_sha256='1' * 64,
                               chunks=chunks or structured_chunks(), anatomy=anatomy)


# ---- export ------------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_a_structured_source_exports_its_spans_pages_and_anatomy_and_a_plain_one_exports_exactly_what_it_did(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        before = render_index(await read_owned_index(host_of(engine), run.principal, wid, index))
        line = json.loads(before[f'knowledge/{index}/chunks.jsonl'])
        assert set(line) == {'chunk_id', 'source_id', 'position', 'total', 'text'}, 'old shape: no new key for a plain chunk'
        assert 'anatomy' not in json.loads(before[f'knowledge/{index}/manifest.json'])['sources'][0]
        await write_structured(store, index)
        files = render_index(await read_owned_index(host_of(engine), run.principal, wid, index))
        manifest = json.loads(files[f'knowledge/{index}/manifest.json'])
        assert manifest['format'] == FORMAT == 'agentogami.knowledge-export/1', 'the format string is unchanged'
        assert manifest['sources'][0]['anatomy'] == ANATOMY
        line = json.loads(files[f'knowledge/{index}/chunks.jsonl'])
        assert (line['section_id'], line['start_char'], line['end_char'], line['page_from'], line['page_to']) == ('s1', 0, len(TEXT), 1, 2)
    db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('where', ['section title', 'path', 'terms', 'removed line', 'opening', 'unplaced contents entry'])
def test_a_secret_shaped_string_in_the_anatomy_is_hidden_and_everything_else_of_it_exports(db, where):
    """It used to refuse the export; a key-shaped literal in document text is now hidden in place (test_knowledge_export_hides_keys.py),
    so the anatomy exports with the same shape and offsets and without the value."""
    secret = 'sk-' + 'a1B2c3D4' * 4
    poisoned = json.loads(json.dumps(ANATOMY))
    if where == 'section title':
        poisoned['sections'][0]['title'] = f'Returns {secret}'
    elif where == 'path':
        poisoned['sections'][0]['path'] = f'Returns › {secret}'
    elif where == 'terms':
        poisoned['terms'] = [secret]
    elif where == 'removed line':
        poisoned['removed_lines'] = [f'Header {secret}']
    elif where == 'opening':
        poisoned['opening'] = f'password: {secret}'
    else:
        poisoned['toc_unplaced'] = [secret]

    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        await write_structured(store, index, poisoned)
        export = await read_owned_index(host_of(engine), run.principal, wid, index)
        files = render_index(export)
        assert all(secret not in text for text in files.values())
        exported = json.loads(files[f'knowledge/{index}/manifest.json'])['sources'][0]
        assert exported['hidden_spans'] == 1
        for key, value in ANATOMY.items():
            if poisoned[key] == value:
                assert exported['anatomy'][key] == value, f'{key} held no secret and is unchanged'
        assert '«redacted»' in json.dumps(exported['anatomy'], ensure_ascii=False)
        assert exported['anatomy']['sections'][0]['start'] == 0 and exported['anatomy']['sections'][0]['end'] == 60
    db.run(scenario)


@pytest.mark.postgres
def test_the_anatomy_bytes_are_in_the_manifest_the_ceiling_counts_and_an_oversized_total_is_refused(db, monkeypatch):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        big = {**ANATOMY, 'opening': 'x' * 3000}
        await write_structured(store, index, big)
        files = render_index(await read_owned_index(host_of(engine), run.principal, wid, index))
        manifest_bytes = len(files[f'knowledge/{index}/manifest.json'].encode())
        assert manifest_bytes > len(json.dumps(big, ensure_ascii=False).encode()), 'client_export sums every file, so these bytes count'
        monkeypatch.setattr(export_module, 'MAX_ANATOMY_EXPORT_BYTES', 2000)
        with pytest.raises(KnowledgeExportRefused, match='too large'):
            await read_owned_index(host_of(engine), run.principal, wid, index)
        # what the digest check at the end of an export reads never loads an anatomy
        assert (await export_module.current_digest(host_of(engine), run.principal, wid, index))
    db.run(scenario)


@pytest.mark.postgres
def test_a_rechunk_that_commits_between_the_anatomy_read_and_the_chunk_read_is_not_seen(db, monkeypatch):
    """R4 review (ratchet): the sources (with anatomy) and the chunks are one snapshot. A re-chunk that commits between the two reads
    must not ship the NEW chunks with the OLD anatomy: the export still holds the whole old pair (and the digest check then refuses)."""
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        await write_structured(store, index)
        real = export_module._owned_source_rows

        async def reading_then_rechunked(*args, **kwargs):
            found = await real(*args, **kwargs)
            # another transaction commits a plain (form-1 style) re-chunk of the same source right now
            await store.replace_source(index, SID, scope=OWN, kind='page', source=PAGE, content_sha256='9' * 64,
                chunks=[KnowledgeChunk('chunk-plain-a', 'Changed.', vector(1., 0., 0.)), KnowledgeChunk('chunk-plain-b', 'Twice.', vector(0., 1., 0.))])
            return found
        monkeypatch.setattr(export_module, '_owned_source_rows', reading_then_rechunked)
        taken = await read_owned_index(host_of(engine), run.principal, wid, index)
        assert [c['chunk_id'] for c in taken.chunks] == ['chunk-returns'] and taken.sources[0]['content_sha256'] == '1' * 64
        assert taken.sources[0]['anatomy'] == ANATOMY and taken.chunks[0]['section_id'] == 's1'
        monkeypatch.setattr(export_module, '_owned_source_rows', real)
        assert await export_module.current_digest(host_of(engine), run.principal, wid, index) != taken.digest, 'the export is refused after it'
    db.run(scenario)


# ---- load --------------------------------------------------------------------------------------------------------------

def structured_export(extra_chunk=None, anatomy=ANATOMY):
    files = exported()
    manifest = json.loads(files['knowledge/site/manifest.json'])
    lines = [json.loads(line) for line in files['knowledge/site/chunks.jsonl'].splitlines()]
    manifest['sources'][1]['anatomy'] = anatomy
    for line in lines:
        if line['source_id'] == 'src2':
            text = line['text']
            line.update(text=f'allergens.md › Allergens\n\n{text}', section_id='s1', start_char=0, end_char=len(text), page_from=1, page_to=1)
            if extra_chunk:
                line.update(extra_chunk)
    return {**files, 'knowledge/site/manifest.json': json.dumps(manifest), 'knowledge/site/chunks.jsonl': ''.join(json.dumps(line) + '\n' for line in lines)}


@pytest.mark.postgres
def test_an_old_shape_export_loads_and_a_new_one_round_trips_its_spans_and_anatomy(api_db, tmp_path):
    from agentogami.testing.db import run_async
    old = project(tmp_path / 'old')
    settings, environ = environment(api_db, tmp_path, old)
    assert load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Route()))[0]['embedded'] == 3

    async def rows():
        from agentogami.hosts.bootstrap import bootstrap
        from agentogami.adapters.secrets import EnvSecretResolver
        async with bootstrap(settings, secrets=EnvSecretResolver({})) as host:
            async with host.engine.connect() as connection:
                chunks = (await connection.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.section_id, chunk_rows.c.start_char,
                    chunk_rows.c.end_char, chunk_rows.c.page_from, chunk_rows.c.page_to).where(
                    chunk_rows.c.client_id == settings.client_id, chunk_rows.c.tenant_id == settings.client_id)
                    .order_by(chunk_rows.c.chunk_id))).all()
                anatomy = (await connection.execute(select(sources.c.source_id, sources.c.anatomy).where(
                    sources.c.client_id == settings.client_id, sources.c.tenant_id == settings.client_id)
                    .order_by(sources.c.source_id))).all()
        return [tuple(r) for r in chunks], [tuple(r) for r in anatomy]
    chunks, anatomy = run_async(rows())
    assert all(row[1:] == (None,) * 5 for row in chunks) and [a for _, a in anatomy] == [None, None]
    # the new export over the same project: a refresh that now carries the spans and the anatomy
    for relative, text in structured_export().items():
        (old / relative).write_text(text, encoding='utf-8')
    assert load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Route()))[0]['embedded'] == 3
    chunks, anatomy = run_async(rows())
    assert chunks[2] == ('src2-1', 's1', 0, len('Our brownies contain nuts.'), 1, 1) and chunks[0][1:] == (None,) * 5
    assert anatomy == [('src1', None), ('src2', ANATOMY)]
    # and an export that no longer has them clears them again
    for relative, text in exported().items():
        (old / relative).write_text(text, encoding='utf-8')
    load_knowledge(env='dev', environ=environ, http_client=httpx.AsyncClient(transport=Route()))
    chunks, anatomy = run_async(rows())
    assert all(row[1:] == (None,) * 5 for row in chunks) and [a for _, a in anatomy] == [None, None]


@pytest.mark.parametrize('bad', [{'start_char': 5, 'end_char': 5}, {'start_char': -1}, {'end_char': 'x'}, {'page_from': 0},
                                 {'page_from': 3, 'page_to': 2}, {'section_id': ''}, {'section_id': 7}, {'start_char': True},
                                 {'page_to': None, 'page_from': 1},
                                 # R4 review: a span that cannot be a body (hand-edited): longer than the chunk's text, or all blank
                                 {'end_char': 10**6}, {'start_char': 0, 'end_char': 4, 'text': 'allergens.md › Allergens\n\n    '},
                                 {'start_char': 2, 'end_char': 2 + len('allergens.md › Allergens\n\n') + 400}])   # (this last one is longer than the whole text; the
# spans that reach into the header are test_a_span_longer_than_the_body_but_shorter_than_the_whole_text_is_refused)
def test_a_malformed_span_page_or_section_is_refused_before_anything_is_sent(tmp_path, bad):
    with pytest.raises(KnowledgeLoadError, match='malformed'):
        read_export(project(tmp_path, files=structured_export(extra_chunk=bad)))


@pytest.mark.parametrize('over', [1, 2, 5, 25])
def test_a_span_longer_than_the_body_but_shorter_than_the_whole_text_is_refused(tmp_path, over):
    """R6 review: `_place_ok` took any span up to the whole text, so one that reaches into the header (here `over` characters past the
    body, the header is 25 characters with its blank line) was loaded and `chunk_body` would have read header text as the body. The
    character before a body is the header's line break; the exact span still loads."""
    exact = structured_export()
    [line] = [json.loads(each) for each in exact['knowledge/site/chunks.jsonl'].splitlines() if json.loads(each)['source_id'] == 'src2']
    body = len(line['text']) - len('allergens.md › Allergens\n\n')
    assert line['end_char'] == body and line['start_char'] == 0
    [index] = read_export(project(tmp_path / 'ok', files=exact))
    assert index['sources'][1]['pieces'][0]['end_char'] == body
    with pytest.raises(KnowledgeLoadError, match='malformed'):
        read_export(project(tmp_path / 'bad', files=structured_export(extra_chunk={'start_char': 0, 'end_char': body + over})))


@pytest.mark.parametrize('bad', [[1, 2], 'x', 7, {'pad': 'x' * (MAX_ANATOMY_BYTES + 10)}])
def test_a_malformed_or_oversized_anatomy_is_refused_before_anything_is_sent(tmp_path, bad):
    with pytest.raises(KnowledgeLoadError, match='anatomy'):
        read_export(project(tmp_path, files=structured_export(anatomy=bad)))


def test_the_new_fields_pass_through_read_export(tmp_path):
    [index] = read_export(project(tmp_path, files=structured_export()))
    [src1, src2] = index['sources']
    assert src2['anatomy'] == ANATOMY and 'anatomy' not in src1
    assert src2['pieces'][0]['section_id'] == 's1' and 'section_id' not in src1['pieces'][0]
