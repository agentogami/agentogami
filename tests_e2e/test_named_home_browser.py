"""05.24 actual native Home -> first design admission -> named budget card. Slice 7: the agent is made only by the
person's click on the brain's start_build card at Home, which sends the brief as the first design message.

Reuse the native Studio socket/uvicorn/production Worker/CensusTransport pattern.
Only peripheral legacy chrome GETs are stubbed; every native operation is real.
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


def test_t0524_native_home_creates_only_on_the_cards_click_and_persists_name_and_spend(brain_api_db, brain_client, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('named-home')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'home-workspaces')
    brief = 'Design a named FAQ helper from my own notes.'
    # the Home turn: one card holding the person's words, then a short line; then the agent's own first design turn
    model = CensusTransport('anthropic', [
        ToolCall('offer_actions', {'cards': [{'kind': 'start_build', 'label': 'Build my FAQ helper', 'brief': brief}]}),
        Text('Press the card to start.'), Text('Let us design your FAQ helper.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        assert products.store() is None
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    worker = Worker(kernel.runtime, worker_id='named-home-browser', claim_limit=1)
                    worker.start()
                    process = communicate_task = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            if server_task.done():
                                await server_task
                            await asyncio.sleep(0.01)
                        assert server.started, 'native Home API did not start'
                        env = {**os.environ, 'HOME_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                               'HOME_NATIVE_TOKEN': TOKENS['alice']}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'named-home-native.playwright.config.ts'], cwd=LANE / 'ui',
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        [workspace] = products.list(_who(settings.client_id))
                        assert workspace['agent_name'] == 'Returns helper'
                        assert workspace['spec_current'] is None and workspace.get('spec_ref') is None
                        async with host.engine.connect() as connection:
                            rows = (await connection.execute(select(tables.runs.c.input, tables.runs.c.status,
                                tables.runs.c.session_id, tables.runs.c.mode))).mappings().all()
                        design = [row for row in rows if row['session_id'] == f"brain:{workspace['workspace_id']}"]
                        home = [row for row in rows if row['session_id'].startswith('home:')]
                        assert len(rows) == 2 and len(design) == 1 and len(home) == 1, rows
                        assert design[0]['input'] == brief and home[0]['input'] == brief
                        assert design[0]['status'] == 'completed' and design[0]['mode'] == 'work'
                        assert len(model.requests) == 3
                    finally:
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communicate_task is not None:
                            await communicate_task
                        await worker.stop()
                        server.should_exit = True
                        await server_task
    run_async(scenario())
