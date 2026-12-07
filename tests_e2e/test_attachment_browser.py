"""T05.36: real upload/conversion, Postgres, host/Worker and provider input.

The offline model derives the answer from the actual rendered PDF text. It
cannot answer from an independent fixed script when an attachment is missing.
"""
import asyncio
import io
import json
import os
import shutil
from pathlib import Path
import re
import socket
import subprocess
import sys
import uuid

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import httpx
import pytest
import uvicorn
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _secrets, _who, TOKENS
from test_api import no_network
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.worker import Worker
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0536_native_paste_and_pdf_answer_uses_rendered_attachment_text(brain_api_db, brain_client, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('attachments')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(_who(settings.client_id))
    code = 'PDF-' + uuid.uuid4().hex
    pdf = tmp_path / 'reference.pdf'
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
                             NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(f'BT /F1 12 Tf 20 100 Td (Document verification code: {code}) Tj ET'.encode())
    page[NameObject('/Contents')] = writer._add_object(stream)
    raw = io.BytesIO(); writer.write(raw); pdf.write_bytes(raw.getvalue())

    async def scenario():
        async def answer_from_rendered_pdf(request):
            body = json.loads(request.body)
            user = '\n'.join(part['text'] for message in body['messages'] if message['role'] == 'user'
                             for part in message['content'] if part['type'] == 'text')
            assert 'Pasted document context.' in user
            assert 'Attachment: reference.pdf' in user
            assert '<untrusted' in user or 'untrusted' in user.lower()
            found = re.search(r'Document verification code: (PDF-[a-f0-9]{32})', user)
            assert found, 'the model must see actual converted PDF text in its user input'
            return Text('The PDF verification code is ' + found.group(1) + '.')

        model = CensusTransport('anthropic', [answer_from_rendered_pdf])
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                worker = Worker(kernel.runtime, worker_id='attachments-browser', claim_limit=1); worker.start()
                listener = socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communicate = None
                try:
                    for _ in range(500):
                        if server.started: break
                        if server_task.done(): await server_task
                        await asyncio.sleep(0.01)
                    assert server.started
                    env = {**os.environ, 'ATTACHMENTS_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                           'ATTACHMENTS_NATIVE_WORKSPACE': wid, 'ATTACHMENTS_NATIVE_TOKEN': TOKENS['alice'],
                           'ATTACHMENTS_NATIVE_PDF': str(pdf), 'ATTACHMENTS_NATIVE_EXPECTED': f'The PDF verification code is {code}.'}
                    print('Actual API origin:', env['ATTACHMENTS_NATIVE_BASE'], 'UI origin: http://127.0.0.1:5193')
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                        'test', '--config', 'attachments-native.playwright.config.ts'], cwd=LANE / 'ui', env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate), timeout=120)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0
                    assert len(model.requests) == 1, 'uploading must not invoke a model'
                    async with host.engine.connect() as connection:
                        sources = (await connection.execute(select(tables.attachment_sources.c.artifact_id).where(
                            tables.attachment_sources.c.session_id == f'brain:{wid}'))).scalars().all()
                        assert len(sources) == 2
                        runs = (await connection.execute(select(tables.runs.c.status).where(tables.runs.c.session_id == f'brain:{wid}'))).scalars().all()
                        assert runs == ['completed']
                finally:
                    if process is not None and process.returncode is None: process.kill()
                    if communicate is not None: await communicate
                    await worker.stop()
                    server.should_exit = True; await server_task
                    listener.close()
    run_async(scenario())
