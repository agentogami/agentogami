"""05.16/05.14 real user profile selection and native brain approval mount.

Same native brain and browser-host fixtures as the conversation journey. The
browser chooses Act through the authenticated profile route, then the existing
03.26 decision transaction alone authorizes the actual build. No injected grant
or compile profile; default ASSIST remains visible before the explicit choice.
"""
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

import httpx
import pytest
import uvicorn
import yaml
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


def test_t0516_native_studio_build_approval_retains_ack_after_canonical_removal(brain_api_db, brain_client, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('studio-build')
    deploy_path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    workspace = products.create(_who(settings.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'A native approved agent.', 'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(workspace, 'design/proposed-spec.json', content, authority='brain')

    async def scenario():
        async def build_request(_):
            return ToolCall('brain.build_agent', {'workspace_id': workspace,
                'spec_hash': 'sha256:' + hashlib.sha256(content.encode('utf-8')).hexdigest()})
        model = CensusTransport('anthropic', [build_request, Text('Native build complete.')])
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    worker = Worker(kernel.runtime, worker_id='native-studio-build-browser', claim_limit=1)
                    worker.start()
                    process = communicate_task = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            if server_task.done():
                                await server_task
                            await asyncio.sleep(0.01)
                        assert server.started, 'native Studio build API did not start'
                        env = {**os.environ, 'STUDIO_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                            'STUDIO_NATIVE_WORKSPACE': workspace, 'STUDIO_NATIVE_TOKEN': TOKENS['alice']}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'native-studio-approval.playwright.config.ts'], cwd=LANE / 'ui',
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        async with host.engine.connect() as connection:
                            approvals = (await connection.execute(select(tables.approvals.c.status).where(
                                tables.approvals.c.run_id.in_(select(tables.runs.c.run_id).where(
                                    tables.runs.c.session_id == f'brain:{workspace}'))))).scalars().all()
                            runs = (await connection.execute(select(tables.runs.c.status).where(
                                tables.runs.c.session_id == f'brain:{workspace}'))).scalars().all()
                        assert approvals == ['consumed']
                        assert runs == ['completed']
                        assert len(products.store().status(workspace)['build_keys']) == 1
                        assert len(model.requests) == 2
                    finally:
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communicate_task is not None:
                            await communicate_task
                        await worker.stop()
                        server.should_exit = True
                        await server_task
    run_async(scenario())
