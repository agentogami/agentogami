"""05.37 native review card -> real routes -> the phases follow the engine ledger; the page can approve and deliver nothing."""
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
from sqlalchemy import select, func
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
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0537_native_review_card_follows_the_phases_and_clicks_nothing(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    actor = _who(settings.client_id)
    workspace = products.create(actor)
    store = products.owned(actor, workspace)
    raw = 'Help café staff answer questions.\nKeep the client’s own words.'.encode('utf-8')
    store.write_file(workspace, 'needs/user-needs.md', raw.decode('utf-8'), authority='brain')
    with store.writer(workspace):
        store._proposal_path(workspace, 'needs/user-needs.md').write_bytes(raw)
    model = CensusTransport('anthropic', [])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                stop = asyncio.Event()
                authenticator = await authenticator_for(kernel)
                app = create_app(kernel, authenticator, products=products, stop=stop)
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    task = asyncio.create_task(server.serve(sockets=[listener]))
                    process = communication = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            if task.done():
                                await task
                            await asyncio.sleep(0.01)
                        assert server.started
                        env = {**os.environ, 'DESIGNER_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                            'DESIGNER_NATIVE_TOKEN': TOKENS['alice'], 'DESIGNER_NATIVE_WORKSPACE': workspace}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'designer-native.playwright.config.ts'], cwd=LANE / 'ui', env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communication = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communication), timeout=100)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        assert not [e for e in store._events(workspace) if e['type'].startswith('user_')]   # The page records no answer
                        async with host.engine.connect() as connection:
                            assert (await connection.execute(select(func.count()).select_from(tables.runs))).scalar_one() == 0
                            assert (await connection.execute(select(func.count()).select_from(tables.operations))).scalar_one() == 0
                        assert not model.requests
                        assert store.status(workspace)['spec_current'] is None
                    finally:
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communication is not None:
                            await communication
                        stop.set()
                        server.should_exit = True
                        await task
    run_async(scenario())
