"""05.26 browser on the real authenticated host, real records, fake transports."""
import asyncio
import hashlib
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

import pytest
import uvicorn
from test_api import no_network
from test_blueprint_records import blueprint_client, blueprint_host, brain_api_db, DRAFT, NEED
from clients.brain.test_asgi_brain import _headers, TOKENS
from agentogami.hosts.worker import Worker
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0526_native_blueprint_browser_truth_review_phone_and_reload(blueprint_client, brain_api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp('bb')
    captured = {}
    async def build_request(_):
        content = await asyncio.to_thread(captured['products'].store().read_file, captured['wid'], 'design/proposed-spec.json')
        return ToolCall('brain.build_agent', {'workspace_id': captured['wid'],
            'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})
    model = CensusTransport('anthropic', [Text('The connection works perfectly.'),
        ToolCall('record_needs', {'statements': 'Answer order questions privately.'}),
        ToolCall('record_connection_need', NEED), ToolCall('propose_spec', {'spec': json.dumps(DRAFT)}),
        Text('Your design is saved.'), build_request, Text('Your approved build is saved.')])

    async def scenario():
        async with blueprint_host(brain_api_db, tmp, blueprint_client, model) as (api, app, kernel, products):
            wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            captured.update(wid=wid, products=products)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                worker = Worker(kernel.runtime, worker_id='blueprint-browser', claim_limit=1)
                worker.start()
                process = communicate_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(.01)
                    assert server.started
                    env = {**os.environ, 'BLUEPRINT_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                        'BLUEPRINT_WORKSPACE': wid, 'BLUEPRINT_TOKEN': TOKENS['alice'], 'BLUEPRINT_OTHER_TOKEN': TOKENS['bob']}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                        'test', '--config', 'blueprint-native.playwright.config.ts'], cwd=LANE / 'ui',
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=150)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    assert len(model.requests) == 7
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    await worker.stop()
                    server.should_exit = True
                    await server_task
    run_async(scenario())
