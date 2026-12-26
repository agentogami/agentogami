"""05.31 real host/Worker/Postgres/browser; only provider replies are scripted."""
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests/hosts', LANE / 'tests/product'):
    sys.path.insert(0, str(helper))

import pytest
import uvicorn
from test_chat_work_acceptance import _client, _rows, api_db, no_network, on_the_host, serving, settings_for
from test_api import ALICE, ALICE_TOKEN, BOB_TOKEN
from test_explicit_work import bind_internal_agent
from agentogami.hosts.api import create_app
from agentogami.hosts.product import ProductServices
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.worker import Worker
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


@pytest.mark.parametrize('namespace', ['brain', 'agent'])
def test_t0531_native_browser_explicit_work_retains_request_and_model_count(api_db, tmp_path, namespace):
    root = _client(tmp_path)

    async def scenario():
        model = CensusTransport('anthropic', [ToolCall('recommend_work', {'required_capability': 'tasks'}),
                                              Text('Requested Work run completed.')])
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, products=ProductServices(root / 'workspaces')) as api:
            created = await api.client.post('/api/workspaces', json={}, headers=ALICE)
            assert created.status_code == 201
            workspace = created.json()['workspace_id']
            path = f'/api/workspaces/{workspace}/sessions/{namespace}:{workspace}/mode'
            if namespace == 'agent':
                await bind_internal_agent(api, workspace)
                default = await api.client.get(path, headers=ALICE)
                # a built agent's try-out starts in Work, the mode its live chats run in
                assert default.status_code == 200 and default.json()['selected_mode'] == 'work', default.text
            # the journey is the step from Chat to Work, so it starts in Chat
            assert (await api.client.put(path, headers=ALICE, json={'selected_mode': 'chat'})).status_code == 200
            app = create_app(api.kernel, await authenticator_for(api.kernel))
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                worker = Worker(api.kernel.runtime, worker_id='explicit-work-browser', claim_every_s=0.01)
                worker.start()
                process = communicate = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started
                    env = {**os.environ, 'STUDIO_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                           'STUDIO_NATIVE_WORKSPACE': workspace, 'STUDIO_NATIVE_TOKEN': ALICE_TOKEN,
                           'STUDIO_NATIVE_OTHER_TOKEN': BOB_TOKEN, 'STUDIO_NATIVE_KIND': namespace}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                        'test', '--config', 'explicit-work.playwright.config.ts', '--grep', 'native explicit Work',
                        '--output', f'../build/item0531-fix-native/{namespace}'], cwd=LANE / 'ui', env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate), 120)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    runs = await _rows(api, tables.runs)
                    assert len(runs) == len(model.requests) == 2
                    assert {row['mode'] for row in runs} == {'chat', 'work'}
                    assert {row['input'] for row in runs} == {'Keep this exact request.\nPrepare the report.'}
                    # one conversation: the designer's is the workspace's, a try-out names its own ("Reset chat" starts another)
                    sessions = {row['session_id'] for row in runs}
                    assert len(sessions) == 1
                    own = f'{namespace}:{workspace}' + (':[0-9a-f]{32}' if namespace == 'agent' else '')
                    assert re.fullmatch(own, sessions.pop())
                    assert {row['status'] for row in runs} == {'completed'}
                    observations = json.loads(next((LANE / f'build/item0531-fix-native/{namespace}').rglob('observations.json')).read_text())
                    assert observations['ids'][1] == observations['ids'][2]
                    assert len(observations['admissions'][0]['attachment_refs']) == 1
                    assert observations['admissions'][0]['attachment_refs'] == observations['admissions'][1]['attachment_refs']
                    print(json.dumps({'runs': len(runs), 'model_requests': len(model.requests), 'kept_input': True}))
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate is not None:
                        await communicate
                    await worker.stop()
                    server.should_exit = True
                    await server_task

    on_the_host(root, scenario())
