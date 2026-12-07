"""T05.22 walk test: every page, both themes, phone width, plain words, no raw IDs.

The real kernel host (`create_app` on real Postgres) serves the API; the Vite dev
server serves the pages; Chromium opens each page and reads its visible text.
No model is called: the walk only reads. The Playwright side is `ui/e2e/walk-native.spec.ts`.
"""
import asyncio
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
from sqlalchemy import func, select
from test_api import OPS_TOKEN, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.contracts import Principal
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices, principal_binding
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE
from agentogami.kernel.state import tables

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0522_walk_opens_every_page_in_both_themes_and_at_phone_width(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    products = ProductServices(tmp_path / 'walk-workspaces')
    owner = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u9',
                      kind='user', scopes=('text.read', OPERATOR_SCOPE))
    workspace = products.create(owner)
    products.store().set_agent_name(workspace, name='Walk returns helper', principal=principal_binding(owner))
    store = products.store()
    store.write_spec_version(workspace, {'v': 1, 'enabled_cards': ['memory', 'web_search'], 'auto_enabled': []})
    store.write_spec_version(workspace, {'v': 1, 'enabled_cards': ['memory', 'knowledge'], 'auto_enabled': []})
    store.set_current(workspace, 2, reason='build')
    store.write_spec_diff(workspace, 1, 2, {
        'schema': 1, 'cards': {'added': ['knowledge'], 'removed': ['web_search']},
        'dials': {'changed': [{'key': 'temperature', 'from': 0.2, 'to': 0.4}]},
        'system_prompt_changed': True, 'evidence': {'driven_by': 'saved-confirmation'},
    })
    raw_ids = [workspace, store.status(workspace).get('client_agent_id') or '']

    async def scenario():
        async with serving(settings, root) as api:
            app = create_app(api.kernel, await authenticator_for(api.kernel), products=products)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communicate_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started, 'native walk API did not start'
                    env = {**os.environ, 'WALK_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                           'WALK_NATIVE_TOKEN': OPS_TOKEN, 'WALK_NATIVE_WORKSPACE': workspace,
                           'WALK_NATIVE_RAW_IDS': json.dumps([value for value in raw_ids if value])}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                        'test', '--config', 'walk-native.playwright.config.ts'], cwd=LANE / 'ui',
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=300)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    async with api.host.engine.connect() as connection:
                        assert await connection.scalar(select(func.count()).select_from(tables.runs)) == 0, \
                            'the walk only reads: it must not admit a run'
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    server.should_exit = True
                    await server_task
    on_the_host(root, scenario())
