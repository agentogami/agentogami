"""Real packaged brain, canonical transcript, sealed routes and Chromium."""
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
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _secret_values, _who, TOKENS
from test_api import no_network
from test_credential_introspection import sql_database
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import settings_for
from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.adapters.sql import PostgresDriver
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.worker import Worker
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from dataclasses import asdict

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]
PLAN = 'done: the order database is requested\nnow: ask which language the replies use'   # a plan needs one now: line (project_record.apply_update)


def test_packaged_brain_mounting_native_studio_card_routes_reload_and_tabs(brain_api_db, brain_client, sql_database, tmp_path_factory):
    tmp = tmp_path_factory.mktemp('bmb')
    path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
    deploy['identity']['tokens'][0]['scopes'] += ['workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write']
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    secrets = EnvSecretResolver({**_secret_values(), variable_for(KEY_REF): KEY})
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'w')
    workspace = products.create(_who(settings.client_id))
    need = {'ref': 'orders', 'service': 'Order database', 'kind': 'postgresql', 'scope': 'Read order schema',
        'destination': asdict(sql_database.binding.destination)}
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': 'Keep order details private'}),
        ToolCall('record_connection_need', need), Text('Order connection requested.'),
        ToolCall('update_project', {'section': 'now', 'text': PLAN}), Text('Project record updated from Tools.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                app.state.credentials._probe_driver = PostgresDriver(dev=True)
                app.state.credential_introspection._driver = PostgresDriver(dev=True)
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0)); listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    worker = Worker(kernel.runtime, worker_id='brain-mounting-browser', claim_limit=1)
                    worker.start()
                    process = communication = None
                    try:
                        for _ in range(500):
                            if server.started: break
                            if server_task.done(): await server_task
                            await asyncio.sleep(0.01)
                        assert server.started
                        env = {**os.environ, 'HOME_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                            'HOME_NATIVE_TOKEN': TOKENS['alice'], 'AGENT_PAGE_WORKSPACE': workspace,
                            'BRAIN_MOUNTING_CREDENTIAL': sql_database.credential.reveal()}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js', 'test',
                            '--config', 'brain-mounting.playwright.config.ts'], cwd=LANE / 'ui', env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communication = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communication), 120)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        assert 'Keep order details private' in products.store().read_file(workspace, 'needs/user-needs.md')
                        # RF-22: update_project replaced update_briefing; the designer's "Now and next" lands in the project notes the mount reads
                        assert 'now: ask which language the replies use' in products.store().read_file(workspace, 'project/notes.json')
                        assert all(sql_database.credential.reveal().encode() not in request.body for request in model.requests)
                    finally:
                        if process is not None and process.returncode is None: process.kill()
                        if communication is not None: await communication
                        await worker.stop()
                        server.should_exit = True
                        await server_task
    run_async(scenario())
