"""05.25: reuse the native Studio socket/worker/CensusTransport harness.

The native host owns identity, sessions, admissions and canonical transcripts.
Only unrelated legacy read chrome is stubbed in the browser.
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
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0525_native_agent_tabs_share_one_brain_session_without_navigation_admission(brain_api_db, brain_client, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('agent-page')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    workspace = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [Text('Your first native design is saved.'), Text('Your shared native design continues.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    worker = Worker(kernel.runtime, worker_id='agent-page-browser', claim_limit=1)
                    worker.start()
                    process = communicate_task = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            if server_task.done():
                                await server_task
                            await asyncio.sleep(0.01)
                        assert server.started, 'native Agent API did not start'
                        env = {**os.environ, 'HOME_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                               'HOME_NATIVE_TOKEN': TOKENS['alice'], 'AGENT_PAGE_WORKSPACE': workspace}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'agent-page-native.playwright.config.ts'], cwd=LANE / 'ui',
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        async with host.engine.connect() as connection:
                            rows = (await connection.execute(select(tables.runs.c.input, tables.runs.c.status,
                                tables.runs.c.session_id))).mappings().all()
                        assert len(rows) == 2
                        assert {row['session_id'] for row in rows} == {f'brain:{workspace}'}
                        assert {row['status'] for row in rows} == {'completed'}
                        assert {row['input'] for row in rows} == {
                            'Keep my design conversation across agent tabs.', 'Continue that same design from Tools.'}
                        assert len(model.requests) == 2
                        assert len(products.list(_who(settings.client_id))) == 1
                    finally:
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communicate_task is not None:
                            await communicate_task
                        await worker.stop()
                        server.should_exit = True
                        await server_task
    run_async(scenario())
