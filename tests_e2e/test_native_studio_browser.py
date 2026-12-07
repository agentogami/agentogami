"""05.16 actual native ASGI/Postgres behind the designer browser journey.

Reuse test_terminal_questions_browser's socket/uvicorn/same-loop worker pattern
and the brain ASGI fixtures. Only CensusTransport supplies model responses.
Test-only routes control/observe the fake model and the existing stream-stop
seam, never admission, run status, canonical messages or durable events.
"""
import asyncio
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
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0516_native_studio_browser_persists_queue_stop_and_typed_reply(brain_api_db, brain_client, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('studio')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    workspace = products.create(_who(settings.client_id))
    products.store().write_file(workspace, 'design/proposed-spec.json',
        '{"v":1,"toggles":{},"system_prompt":"A native saved proposal.","dials":{"max_cost_usd":0.5}}', authority='brain')

    async def scenario():
        first_released, second_started = asyncio.Event(), asyncio.Event()

        async def first_reply(_):
            await first_released.wait()
            return Text('Native saved answer.')

        async def queued_reply(_):
            second_started.set()
            return Text('Queued reply stays cancellable.', chunk_chars=1, delay=0.2)

        question = {'questions': [{'question': 'Which inbox?', 'choices': ['Support', 'Sales'], 'multi_select': False}]}
        model = CensusTransport('anthropic', [first_reply, queued_reply,
            ToolCall('final_result', question), Text('Native answer after question.')])
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                stream_stop = asyncio.Event()
                app = create_app(kernel, await authenticator_for(kernel), products=products, stop=stream_stop)

                @app.post('/_test/release-first')
                async def release_first():
                    first_released.set()
                    return {'released': True}

                @app.get('/_test/state')
                async def fake_model_state():
                    return {'second_started': second_started.is_set()}

                @app.post('/_test/disconnect-streams')
                async def disconnect_streams():
                    # Existing host-stop seam ends only the stream response;
                    # no run state, model response or durable event is forged.
                    stream_stop.set()
                    return {'disconnected': True}

                @app.post('/_test/reconnect-streams')
                async def reconnect_streams():
                    stream_stop.clear()
                    return {'reconnected': True}

                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    # Runtime.cancel cancels its execute task. The production
                    # Worker owns one task per lease, so Stop cannot kill claims
                    # for the next turn as a hand-written claim/execute loop can.
                    worker = Worker(kernel.runtime, worker_id='native-studio-browser', claim_limit=1)
                    worker.start()
                    process = communicate_task = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            if server_task.done():
                                await server_task
                            await asyncio.sleep(0.01)
                        assert server.started, 'native Studio API did not start'
                        env = {**os.environ, 'STUDIO_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                            'STUDIO_NATIVE_WORKSPACE': workspace, 'STUDIO_NATIVE_TOKEN': TOKENS['alice']}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'native-studio-host.playwright.config.ts'], cwd=LANE / 'ui',
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        async with host.engine.connect() as connection:
                            rows = (await connection.execute(select(tables.runs.c.run_id, tables.runs.c.input,
                                tables.runs.c.mode, tables.runs.c.status).where(
                                    tables.runs.c.session_id == f'brain:{workspace}'))).mappings().all()
                        assert len(rows) == 4
                        assert {row['mode'] for row in rows} == {'chat'}
                        assert next(row['status'] for row in rows if row['input'] == 'Native queued request') == 'cancelled'
                        assert next(row['status'] for row in rows if row['input'] == 'Support') == 'completed'
                        assert len(model.requests) == 4
                    finally:
                        first_released.set()
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communicate_task is not None:
                            await communicate_task
                        await worker.stop()
                        server.should_exit = True
                        await server_task
    run_async(scenario())
