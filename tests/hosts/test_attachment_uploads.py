"""05.36: the authenticated upload route uses dispatch's durable attachments."""
import asyncio
import io
import json
from pathlib import Path
from typing import get_args

import httpx
import jsonschema
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select, func

from fastapi.routing import iter_route_contexts
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport

from test_api import ALICE, BOB, api_client, api_db, on_the_host, serving
from wiring_harness import settings_for


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.postgres
def test_t0512_attachment_route_model_binds_generated_schema_to_real_201(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            route = next(route for route in iter_route_contexts(api.client._transport.app.routes)
                         if getattr(route, 'path', None) == '/api/sessions/{session_id}/attachments')
            assert route.response_model is not None, 'upload must declare its actual response model'
            [model] = get_args(route.response_model)
            assert model.__name__ == 'AttachmentCatalog'
            schema = json.loads((Path(__file__).resolve().parents[1] /
                                 'contracts/golden/wire/schema.json').read_text(encoding='utf-8'))
            assert schema['models']['AttachmentCatalog'] == {'$ref': '#/$defs/AttachmentCatalog'}
            assert schema['$defs']['AttachmentCatalog'] == model.model_json_schema(mode='serialization')
            response = await api.client.post('/api/sessions/wire-upload/attachments', headers=ALICE,
                files=[('files', ('notes.txt', b'Wire attachment text.', 'text/plain'))])
            assert response.status_code == 201, response.text
            [catalog] = response.json()
            assert set(catalog) == {'artifact_ref', 'name', 'tokens'}
            assert catalog['name'] == 'notes.txt'
            jsonschema.Draft202012Validator({**schema, **schema['models']['AttachmentCatalog']}).validate(catalog)
            assert model.model_validate(catalog).model_dump(mode='json') == catalog

    on_the_host(root, scenario())


def pdf_bytes(text='Bounded PDF report text.'):
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    if text:
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
                                 NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
        stream = DecodedStreamObject(); stream.set_data(f'BT /F1 12 Tf 20 100 Td ({text}) Tj ET'.encode())
        page[NameObject('/Contents')] = writer._add_object(stream)
    body = io.BytesIO(); writer.write(body); return body.getvalue()


@pytest.mark.postgres
def test_upload_limits_four_files_of_25_mb(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving(settings, root) as api:
            url = '/api/sessions/upload-limits/attachments'
            raw = pdf_bytes()
            # A valid PDF comment before EOF makes each actual uploaded file
            # exactly 25 MiB without creating a huge converted-text fixture.
            head, tail = raw.rsplit(b'\nstartxref\n', 1)
            raw = head + b'\n%' + b'x' * (25 * 1024 * 1024 - len(raw) - 3) + b'\n\nstartxref\n' + tail
            assert len(raw) == 25 * 1024 * 1024
            files = [('files', (f'notes-{i}.pdf', raw, 'application/pdf')) for i in range(4)]
            accepted = await api.client.post(url, files=files, headers=ALICE)
            assert accepted.status_code == 201, accepted.text
            assert len(accepted.json()) == 4
            assert all(set(item) == {'artifact_ref', 'name', 'tokens'} for item in accepted.json())
            replay = await api.client.post(url, files=files, headers=ALICE)
            assert replay.json() == accepted.json(), 'committed retries must reuse the original conversions'
            for rejected in [files + [files[0]], [('files', ('image.png', b'not an image', 'image/png'))],
                             [('files', ('large.txt', b'x' * (26 * 1024 * 1024), 'text/plain'))]]:
                response = await api.client.post(url, files=rejected, headers=ALICE)
                assert response.status_code in (413, 422), response.text
            foreign = await api.client.post(url, files=files[:1], headers=BOB)
            assert foreign.status_code == 404, foreign.text
            assert not (await api.client.get('/api/runs/not-a-run', headers=ALICE)).is_success

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0536_upload_checks_current_auth_and_workspace_before_read_and_ref_authority(api_db, tmp_path):
    root = api_client(tmp_path)
    async def unread():
        raise AssertionError('an unauthorized upload body was read')
        yield b''
    async def scenario():
        model = CensusTransport('anthropic', [])
        async with serving(settings_for(api_db, tmp_path, root), root, model=model) as api:
            workspace = (await api.client.post('/api/workspaces', json={}, headers=ALICE)).json()['workspace_id']
            url = f'/api/sessions/brain:{workspace}/attachments'
            for headers, expected in [({}, 401), (BOB, 404)]:
                denied = await api.client.post(url, content=unread(), headers={**headers, 'content-type': 'multipart/form-data; boundary=x'})
                assert denied.status_code == expected
            accepted = await api.client.post(url, headers=ALICE,
                files=[('files', ('../<script>alert(1)</script>.txt', b'Actual file text.', 'text/plain'))])
            assert accepted.status_code == 201, accepted.text
            [catalog] = accepted.json()
            assert catalog['name'] == 'script>.txt'
            assert model.requests == [], 'an upload may never run the model'
            async with api.host.engine.connect() as connection:
                assert (await connection.execute(select(func.count()).select_from(tables.runs).where(
                    tables.runs.c.session_id == f'brain:{workspace}'))).scalar_one() == 0
            for session, headers, ref, expected in [
                (f'brain:{workspace}', BOB, catalog['artifact_ref'], 404),
                ('different-session', ALICE, catalog['artifact_ref'], 404),
                (f'brain:{workspace}', ALICE, 'f' * 32, 404),
                (f'brain:{workspace}', ALICE, 'corrupt', 422),
            ]:
                refused = await api.client.post(f'/api/sessions/{session}/runs', headers=headers,
                    json={'input': 'Read this file.', 'request_key': f'{session}-{ref}', 'attachment_refs': [ref]})
                assert refused.status_code == expected, refused.text
            corrupt = await api.client.post(url, headers=ALICE, files=[('files', ('bad.pdf', b'not a PDF', 'application/pdf'))])
            assert corrupt.status_code == 422 and 'corrupt or invalid' in corrupt.text
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('ending', ['truncated', 'cancelled', 'fifth'])
def test_t0536_streamed_upload_closes_every_spool_and_publishes_no_incomplete_batch(api_db, tmp_path, monkeypatch, ending):
    import starlette.formparsers as parser
    opened = []
    original = parser.SpooledTemporaryFile
    def tracked(*args, **kwargs):
        file = original(*args, **kwargs); opened.append(file); return file
    monkeypatch.setattr(parser, 'SpooledTemporaryFile', tracked)
    root = api_client(tmp_path)
    async def body():
        for _ in range(5 if ending == 'fifth' else 1):
            yield b'--BOUND\r\nContent-Disposition: form-data; name="files"; filename="text.txt"\r\n\r\n'
            yield b'Document text.\r\n'
        if ending == 'cancelled': raise asyncio.CancelledError()
        if ending == 'fifth': yield b'--BOUND--\r\n'
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            call = api.client.post(f'/api/sessions/stream-{ending}/attachments', content=body(),
                headers={**ALICE, 'content-type': 'multipart/form-data; boundary=BOUND'})
            if ending == 'cancelled':
                with pytest.raises(asyncio.CancelledError): await call
            else:
                response = await call
                assert response.status_code == 422, response.text
            assert opened and all(file.closed for file in opened)
            async with api.host.engine.connect() as connection:
                assert not (await connection.execute(select(tables.attachment_sources).where(
                    tables.attachment_sources.c.session_id == f'stream-{ending}'))).first()
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0536_upload_refuses_scanned_pdf_with_existing_d164_explanation(api_db, tmp_path):
    root = api_client(tmp_path)
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            response = await api.client.post('/api/sessions/scanned-upload/attachments', headers=ALICE,
                files=[('files', ('scan.pdf', pdf_bytes(''), 'application/pdf'))])
            assert response.status_code == 422
            assert "probably scanned. This version can't read it." in response.text
            async with api.host.engine.connect() as connection:
                assert not (await connection.execute(select(tables.attachment_sources).where(
                    tables.attachment_sources.c.session_id == 'scanned-upload'))).first()
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0536_chunked_upload_body_is_capped_before_materializing_and_closes_spools(api_db, tmp_path, monkeypatch):
    import starlette.formparsers as parser
    from agentogami.hosts.attachments import upload_body_cap
    opened = []
    original = parser.SpooledTemporaryFile
    def tracked(*args, **kwargs):
        file = original(*args, **kwargs); opened.append(file); return file
    monkeypatch.setattr(parser, 'SpooledTemporaryFile', tracked)
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    limit = upload_body_cap(settings.max_body_bytes)
    yielded = 0
    async def body():
        nonlocal yielded
        # Multipart framing can contain a long ignored preamble. The host
        # counts receive bytes before handing any chunk to that parser.
        block = b'\r\n' * (1024 * 512)
        while yielded <= limit + len(block) * 2:
            yielded += len(block)
            yield block
        raise AssertionError('the host read past its streaming request bound')
    async def scenario():
        async with serving(settings, root) as api:
            refused = await api.client.post('/api/sessions/stream-cap/attachments', content=body(),
                headers={**ALICE, 'content-type': 'multipart/form-data; boundary=BOUND'})
            assert refused.status_code == 413, refused.text
            assert yielded <= limit + 1024 * 1024
            assert all(file.closed for file in opened)
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0536_file_stream_cap_stops_before_the_remainder_and_closes_spools(api_db, tmp_path, monkeypatch):
    import starlette.formparsers as parser
    opened = []
    original = parser.SpooledTemporaryFile
    def tracked(*args, **kwargs):
        file = original(*args, **kwargs); opened.append(file); return file
    monkeypatch.setattr(parser, 'SpooledTemporaryFile', tracked)
    root = api_client(tmp_path)
    yielded = 0
    async def body():
        nonlocal yielded
        yield b'--BOUND\r\nContent-Disposition: form-data; name="files"; filename="large.txt"\r\n\r\n'
        block = b'x' * (128 * 1024)
        while yielded < 26 * 1024 * 1024:
            yielded += len(block); yield block
        raise AssertionError('the per-file streaming cap read the remainder')
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            response = await api.client.post('/api/sessions/file-stream-cap/attachments', content=body(),
                headers={**ALICE, 'content-type': 'multipart/form-data; boundary=BOUND'})
            assert response.status_code == 413, response.text
            assert yielded == 25 * 1024 * 1024 + 128 * 1024
            assert opened and all(file.closed for file in opened)
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0536_later_conversion_failure_returns_no_partial_success_and_retry_reuses_commits(api_db, tmp_path):
    root = api_client(tmp_path)
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            url = '/api/sessions/batch-retry/attachments'
            first = ('files', ('first.txt', b'First complete document.', 'text/plain'))
            failed = await api.client.post(url, headers=ALICE, files=[first, ('files', ('second.pdf', b'invalid PDF', 'application/pdf'))])
            assert failed.status_code == 422 and isinstance(failed.json(), dict), failed.text
            async with api.host.engine.connect() as connection:
                committed = (await connection.execute(select(tables.attachment_sources.c.artifact_id).where(
                    tables.attachment_sources.c.session_id == 'batch-retry'))).scalars().all()
            assert len(committed) == 1, 'existing single-file service commits remain safely deduplicated'
            retry = await api.client.post(url, headers=ALICE, files=[first, ('files', ('second.pdf', pdf_bytes(), 'application/pdf'))])
            assert retry.status_code == 201 and len(retry.json()) == 2, retry.text
            assert retry.json()[0]['artifact_ref'] == committed[0]
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_d272_s4a_workspace_upload_writes_three_owned_intents_before_the_bytes(api_db, tmp_path):
    """The route derives the origin from the session's verified owner and hands dispatch the owned write port."""
    from sqlalchemy import text
    from agentogami.kernel.state.session_digest import session_digest
    root = api_client(tmp_path)
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            workspace = (await api.client.post('/api/workspaces', json={}, headers=ALICE)).json()['workspace_id']
            session = f'brain:{workspace}'
            accepted = await api.client.post(f'/api/sessions/{session}/attachments', headers=ALICE,
                files=[('files', ('notes.txt', b'Owned attachment text.', 'text/plain'))])
            assert accepted.status_code == 201, accepted.text
            async with api.host.engine.connect() as connection:
                rows = (await connection.execute(text(
                    'SELECT * FROM artifact_write_intents WHERE workspace_id=:w ORDER BY intent_id'),
                    {'w': workspace})).mappings().all()
                tenant = (await connection.execute(select(tables.attachment_sources.c.tenant_id).where(
                    tables.attachment_sources.c.session_id == session))).scalar_one()
            assert len(rows) == 3 and {r['state'] for r in rows} == {'published'}
            assert {(r['workspace_id'], r['workspace_owner_subject_id'], r['run_id']) for r in rows} == {
                (workspace, rows[0]['owner_subject_id'], None)}
            from agentogami.contracts import Scope
            scope = Scope(client_id=rows[0]['client_id'], tenant_id=tenant)
            assert {r['session_digest'] for r in rows} == {session_digest(scope, session)}
            names = {r['blob_name'] for r in rows}
            assert names <= {p.name for p in Path(api.host.artifacts.root).iterdir()}
            # an unbound conversation id uses the same port with an unproved origin
            plain = await api.client.post('/api/sessions/plain-d272/attachments', headers=ALICE,
                files=[('files', ('plain.txt', b'Unbound attachment text.', 'text/plain'))])
            assert plain.status_code == 201, plain.text
            async with api.host.engine.connect() as connection:
                unbound = (await connection.execute(text(
                    'SELECT workspace_id, state FROM artifact_write_intents WHERE session_digest=:d'),
                    {'d': session_digest(scope, 'plain-d272')})).all()
            assert len(unbound) == 3 and {(r.workspace_id, r.state) for r in unbound} == {(None, 'published')}
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_d272_s4a_upload_to_a_retiring_workspace_is_refused_before_any_byte(api_db, tmp_path):
    from sqlalchemy import text
    root = api_client(tmp_path)
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            workspace = (await api.client.post('/api/workspaces', json={}, headers=ALICE)).json()['workspace_id']
            async with api.host.engine.begin() as connection:
                await connection.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                                         {'w': workspace})
            refused = await api.client.post(f'/api/sessions/brain:{workspace}/attachments', headers=ALICE,
                files=[('files', ('notes.txt', b'Refused attachment text.', 'text/plain'))])
            assert refused.status_code == 403, refused.text
            async with api.host.engine.connect() as connection:
                assert (await connection.execute(text('SELECT count(*) FROM artifact_write_intents WHERE workspace_id=:w'),
                                                 {'w': workspace})).scalar_one() == 0
                assert (await connection.execute(select(func.count()).select_from(tables.attachment_sources).where(
                    tables.attachment_sources.c.session_id == f'brain:{workspace}'))).scalar_one() == 0
    on_the_host(root, scenario())
