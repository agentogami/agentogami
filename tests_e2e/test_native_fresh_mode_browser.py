"""05.30 fresh brain mode through native routes, Worker and real browser.

Setup reuses the explicit unreadable-SDK compatibility fault from
tests/hosts/test_workspace_run_attribution.py:stop_with_unreadable_history.
Only that intentionally invalid history row is injected. All ownership,
admissions, fresh provenance, mode reads/writes and browser responses are native.
"""
import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import httpx
import pytest
import uvicorn
from sqlalchemy import insert, select
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _secrets, _who, TOKENS
from test_api import Clock, no_network
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.worker import Worker
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0530_native_fresh_chat_selection_reload_submit_work_and_exact_retry(brain_api_db, brain_client, tmp_path_factory):
    tmp = tmp_path_factory.mktemp('native-fresh-mode')
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    workspace = products.create(_who(settings.client_id))
    clock = Clock()
    headers = {'Authorization': 'Bearer ' + TOKENS['alice']}

    async def scenario():
        model = CensusTransport('anthropic', [Text('Fresh native Chat answer.'),
            Text('Fresh selected Chat answered.'), Text('Fresh selected Work answered.')])
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, clock=clock, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://native.test') as api:
                    source_mode = f'/api/workspaces/{workspace}/sessions/brain:{workspace}/mode'
                    assert (await api.put(source_mode, headers=headers, json={'selected_mode': 'chat'})).status_code == 200
                    started = await api.post(f'/api/sessions/brain:{workspace}/runs', headers=headers,
                        json={'input': 'Original native Chat before compatibility fault', 'request_key': 'native-fresh-source'})
                    assert started.status_code == 202, started.text
                    source = started.json()['run_id']
                    # Deliberate compatibility fault, exactly the existing host
                    # fixture's future-SDK row. Never forge a valid transcript,
                    # identity, workspace attribution, grant or admission event.
                    [lease] = await kernel.runtime.claim('native-fresh-source-fault', 1)
                    assert lease.run_id == source
                    async with host.engine.begin() as connection:
                        run = (await connection.execute(select(tables.runs).where(tables.runs.c.run_id == source))).mappings().one()
                        assert run['mode'] == 'chat'
                        await connection.execute(insert(tables.messages).values(client_id=run['client_id'], tenant_id=run['tenant_id'],
                            run_id=source, session_id=run['session_id'], idx=0, segment_id=lease.segment_id, sdk_version='future',
                            payload={'kind': 'request', 'parts': [{'part_kind': 'future-private-source-history'}]}))
                    assert (await api.post(f'/api/runs/{source}/cancel', headers=headers)).status_code == 202
                    clock.now += timedelta(seconds=61)
                    assert (await kernel.runtime.recover(source)).value == 'cancelled'
                    # A later choice in the old session must not widen the
                    # immutable Chat run inherited by continue-fresh.
                    assert (await api.put(source_mode, headers=headers, json={'selected_mode': 'work'})).status_code == 200
                    reply = await api.post(f'/api/runs/{source}/continue-fresh', headers=headers,
                        json={'input': 'Fresh native conversation', 'request_key': 'native-fresh-target'})
                    assert reply.status_code == 202, reply.text
                    fresh = reply.json()['run_id']
                    async with host.engine.connect() as connection:
                        session = (await connection.execute(select(tables.runs.c.session_id).where(tables.runs.c.run_id == fresh))).scalar_one()
                        event = (await connection.execute(select(tables.outbox_events.c.payload).where(
                            tables.outbox_events.c.run_id == fresh, tables.outbox_events.c.type == 'run.admitted'))).scalar_one()
                    assert session.startswith('session_') and event['fresh_from'] == source
                    fresh_mode = f'/api/workspaces/{workspace}/sessions/{session}/mode'
                    selection = await api.get(fresh_mode, headers=headers)
                    assert selection.status_code == 200 and selection.json() == {
                        'session_id': session, 'selected_mode': 'chat', 'updated_at': None}, selection.text

                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    worker = Worker(kernel.runtime, worker_id='native-fresh-mode-browser', claim_limit=1)
                    worker.start()
                    process = communicate_task = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            if server_task.done():
                                await server_task
                            await asyncio.sleep(0.01)
                        assert server.started, 'native fresh-mode API did not start'
                        env = {**os.environ, 'STUDIO_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                            'STUDIO_NATIVE_WORKSPACE': workspace, 'STUDIO_NATIVE_TOKEN': TOKENS['alice'],
                            'STUDIO_NATIVE_FRESH_SESSION': session, 'STUDIO_NATIVE_FRESH_RUN': fresh}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'native-fresh-mode.playwright.config.ts'], cwd=LANE / 'ui',
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        async with host.engine.connect() as connection:
                            runs = (await connection.execute(select(tables.runs).order_by(tables.runs.c.created_at, tables.runs.c.run_id))).mappings().all()
                            requests = (await connection.execute(select(tables.run_requests))).mappings().all()
                            fault = (await connection.execute(select(tables.messages.c.sdk_version, tables.messages.c.payload).where(
                                tables.messages.c.run_id == source))).mappings().one()
                        assert len(runs) == len(requests) == 4, 'toggles/reloads/retry must not admit extra runs'
                        by_input = {row['input']: row for row in runs}
                        assert by_input['Original native Chat before compatibility fault']['status'] == 'cancelled'
                        for text in ('Fresh native conversation', 'Fresh selected Chat request', 'Fresh selected Work request'):
                            assert by_input[text]['session_id'] == session
                            assert by_input[text]['status'] == 'completed'
                        assert by_input['Fresh native conversation']['mode'] == by_input['Fresh selected Chat request']['mode'] == 'chat'
                        assert by_input['Fresh selected Work request']['mode'] == 'work'
                        assert fault['sdk_version'] == 'future' and fault['payload']['parts'][0]['part_kind'] == 'future-private-source-history'
                        assert len(model.requests) == 3
                        observations = json.loads(next((LANE / 'build/item0530-native-fresh/browser').rglob('native-fresh-observations.json')).read_text())
                        chat_run = by_input['Fresh selected Chat request']['run_id']
                        assert observations['firstRunId'] == observations['retryRunId'] == chat_run
                        request = next(row for row in requests if row['run_id'] == chat_run)
                        assert request['request_key'] == request_key_digest(observations['admissions'][0]['body']['request_key'])  # Stored hashed
                        print(json.dumps({'compatibility_fault': 'existing deliberately unreadable future-SDK message only',
                            'source': source, 'fresh': fresh, 'fresh_session': session, 'fresh_from': event['fresh_from'],
                            'persisted_modes': {text: row['mode'] for text, row in by_input.items()},
                            'run_count': len(runs), 'request_count': len(requests), 'model_requests': len(model.requests)}))
                    finally:
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communicate_task is not None:
                            await communicate_task
                        await worker.stop()
                        server.should_exit = True
                        await server_task
    run_async(scenario())
