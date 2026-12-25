"""05.13: real designed SpecRef, authenticated host, Worker, Postgres and SSE.

Reuse test_native_studio_browser's same-loop socket/Worker pattern and
test_kernel_build_native's consumed approval setup. Only CensusTransport fakes
the provider wire. Test routes delay delivery or observe the scripted provider;
they never manufacture admission, authorization, events, messages or results.
"""
import asyncio
from dataclasses import replace
import hashlib
import json
import os
import shutil
from pathlib import Path
import re
import socket
import subprocess
import sys

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import httpx
import pytest
import uvicorn
import yaml
from sqlalchemy import select
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who, TOKENS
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
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0513_native_designed_console_reconnect_reload_dedupe_saved_and_stop(brain_api_db, brain_client, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('console')
    deploy_path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    with deploy_path.open('w', encoding='utf-8', newline='') as stream:
        stream.write(yaml.safe_dump(deploy, sort_keys=False))
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(_who(settings.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'You are the native console agent.',
                          'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')

    async def scenario():
        first_started, first_released, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        result_released, stream_stop = asyncio.Event(), asyncio.Event()
        timing = {'hold_result': False, 'result_waiting': False}

        async def first_reply(_):
            first_started.set()
            await first_released.wait()
            return Text('Native designed saved answer.', chunk_chars=1, delay=0.025)

        async def stoppable_reply(_):
            second_started.set()
            return Text('This native designed reply stays cancellable.', chunk_chars=1, delay=0.2)

        model = CensusTransport('anthropic', [ToolCall('brain.build_agent', {
            'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
            Text('The approved native build finished.'), first_reply, stoppable_reply])
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        binding = None
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, stop=stream_stop)

                @app.middleware('http')
                async def hold_actual_result_delivery(request, call_next):
                    if (timing['hold_result'] and request.method == 'GET'
                            and re.fullmatch(r'/api/workspaces/[^/]+/agent/runs/[^/]+', request.url.path)):
                        timing['result_waiting'] = True
                        await result_released.wait()
                    return await call_next(request)

                @app.post('/_test/disconnect-streams')
                async def disconnect_streams():
                    stream_stop.set()
                    return {'disconnected': True}

                @app.post('/_test/reconnect-streams')
                async def reconnect_streams():
                    stream_stop.clear()
                    return {'reconnected': True}

                @app.post('/_test/release-first')
                async def release_first():
                    timing['hold_result'] = True
                    first_released.set()
                    return {'released': True}

                @app.post('/_test/release-result')
                async def release_result():
                    timing['hold_result'] = False
                    result_released.set()
                    return {'released': True}

                @app.get('/_test/state')
                async def state():
                    return {'first_started': first_started.is_set(), 'second_started': second_started.is_set(),
                            'result_waiting': timing['result_waiting']}

                worker = Worker(kernel.runtime, worker_id='native-console-browser', claim_limit=1)
                worker.start()
                process = communicate_task = server_task = listener = None
                try:
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                        selected = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                            json={'profile': 'act', 'expected_revision': 0})
                        assert selected.status_code == 200, selected.text
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                            json={'input': 'Build the native console agent', 'request_key': 'console-build'})
                        assert started.status_code == 202, started.text
                        build_id = started.json()['run_id']

                        async def until_status(run_id, status):
                            async def wait():
                                while True:
                                    response = await api.get(f'/api/runs/{run_id}', headers=_headers())
                                    assert response.status_code == 200, response.text
                                    if response.json()['status'] == status:
                                        return response.json()
                                    await asyncio.sleep(0.02)
                            return await asyncio.wait_for(wait(), timeout=30)

                        await until_status(build_id, 'waiting_approval')
                        pending = await api.get('/api/approvals', headers=_headers())
                        assert pending.status_code == 200, pending.text
                        [approval] = pending.json()
                        assert approval['tool'] == 'brain.build_agent'
                        decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                            json={'decision': 'approve', 'revision': approval['revision']})
                        assert decided.status_code == 200, decided.text
                        await until_status(build_id, 'completed')
                        binding = products.store().status(wid)['spec_ref']
                        assert binding['spec_hash'] != kernel.spec_ref.spec_hash
                        async with host.engine.connect() as connection:
                            assert (await connection.execute(select(tables.approvals.c.status).where(
                                tables.approvals.c.approval_id == approval['approval_id']))).scalar_one() == 'consumed'
                        other = await api.post('/api/workspaces', headers=_headers('bob'), json={})
                        assert other.status_code == 201
                        foreign_workspace = other.json()['workspace_id']
                        own_other = await api.post('/api/workspaces', headers=_headers(), json={})
                        assert own_other.status_code == 201
                        own_other_workspace = own_other.json()['workspace_id']

                    listener = socket.socket()
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started, 'native console API did not start'
                    env = {**os.environ, 'CONSOLE_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                        'CONSOLE_NATIVE_WORKSPACE': wid, 'CONSOLE_NATIVE_OTHER_WORKSPACE': own_other_workspace,
                        'CONSOLE_NATIVE_FOREIGN_WORKSPACE': foreign_workspace, 'CONSOLE_NATIVE_TOKEN': TOKENS['alice'],
                        'CONSOLE_NATIVE_OTHER_TOKEN': TOKENS['bob']}
                    process = subprocess.Popen([shutil.which('node'),
                        'node_modules/@playwright/test/cli.js', 'test', '--config', 'native-console-host.playwright.config.ts'],
                        cwd=LANE / 'ui', env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    async with host.engine.connect() as connection:
                        rows = (await connection.execute(select(tables.runs.c.run_id, tables.runs.c.input,
                            tables.runs.c.spec_hash, tables.runs.c.status, tables.runs.c.session_id).where(
                                tables.runs.c.session_id.startswith(f'agent:{wid}')).order_by(tables.runs.c.created_at))).mappings().all()
                        assert len(rows) == 2
                        # the try-out's own new conversation, and after the reload that showed it the next message went on in it
                        assert re.fullmatch(f'agent:{wid}:[0-9a-f]{{32}}', rows[0]['session_id'])
                        assert rows[1]['session_id'] == rows[0]['session_id']
                        first, stopped = rows
                        assert first['input'] == 'Native first request' and first['status'] == 'completed'
                        assert stopped['input'] == 'Native request to stop' and stopped['status'] == 'cancelled'
                        assert {row['spec_hash'] for row in rows} == {binding['spec_hash']}
                        keys = (await connection.execute(select(tables.run_requests.c.request_key).where(
                            tables.run_requests.c.run_id == first['run_id']))).scalars().all()
                        assert len(keys) == 1
                    assert len(model.requests) == 4
                    assert all(b'You are the native console agent.' in request.body for request in model.requests[2:])
                finally:
                    first_released.set()
                    result_released.set()
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    await worker.stop()
                    if server_task is not None:
                        server.should_exit = True
                        await server_task
                    if listener is not None:
                        # Uvicorn must remove the registered selector socket
                        # before its owner closes it (Windows WinError 10038).
                        listener.close()

        # A real host reopen with a changed token kind supplies current service
        # identity through the actual deployment authenticator. It cannot read
        # the prior USER turn even though client/tenant/subject still match.
        service_deploy = client.deploy.model_dump(mode='json')
        service_deploy['identity']['tokens'][0]['kind'] = 'service'
        service_client = replace(client, deploy=DeploySpec.model_validate(service_deploy))
        service_deps = await host_brain_deps(settings, service_client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(
                settings, secrets=_secrets()) as host:
            async with open_kernel(host, service_client, http_client=http, client_deps=service_deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    refused = await api.get(f"/api/workspaces/{wid}/agent/runs/{first['run_id']}", headers=_headers())
                    assert refused.status_code == 404, refused.text
    run_async(scenario())
