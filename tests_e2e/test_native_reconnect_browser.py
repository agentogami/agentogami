"""05.35: real host/Worker/Postgres cancellation replay during a gated tool.

Reuse native Studio's socket/Worker harness and cancel_writes' pre-finalization
gate. Only tool latency/finalization timing is controlled, never saved status,
events, admission, approval decisions or canonical transcript contents.
"""
import asyncio
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading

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

from brain import draft_check, record_context
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.worker import Worker
from agentogami.kernel.runtime import Runtime
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, ToolCall
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0535_native_reload_stopping_replays_cancel_without_widening_or_restarting(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp('reconnect')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    workspace = products.create(_who(settings.client_id))
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original_check = draft_check.check_draft
    original_cancelled = Runtime._cancelled

    def slow_check(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(60), 'browser never released the slow tool'
            return original_check(*args, **kwargs)
        finally:
            finished.set()

    async def scenario():
        terminal_release = asyncio.Event()

        async def held_cancelled(runtime, step):
            # Existing cancel_writes gate, before native fenced terminal commit.
            await terminal_release.wait()
            await original_cancelled(runtime, step)

        monkeypatch.setattr(draft_check, 'check_draft', slow_check)
        # record_context bound `check_draft` at import: patch the name the check_spec tool actually calls, so the
        # test also passes after another test in the same process imported that module first.
        monkeypatch.setattr(record_context, 'check_draft', slow_check)
        monkeypatch.setattr(Runtime, '_cancelled', held_cancelled)
        model = CensusTransport('anthropic', [ToolCall('check_spec', {'draft': '{}'})])
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)

                @app.get('/_test/state')
                async def state():
                    async with host.engine.connect() as connection:
                        rows = (await connection.execute(select(tables.runs.c.status,
                            tables.runs.c.cancel_requested, tables.runs.c.mode).where(
                            tables.runs.c.session_id == f'brain:{workspace}'))).mappings().all()
                    return {'entered': entered.is_set(), 'finished': finished.is_set(),
                            'requests': len(model.requests), 'runs': [dict(row) for row in rows]}

                @app.post('/_test/release-tool')
                async def release_tool():
                    release.set()
                    assert await asyncio.to_thread(finished.wait, 10), 'slow tool did not finish'
                    terminal_release.set()
                    return {'released': True}

                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    worker = Worker(kernel.runtime, worker_id='native-reconnect-browser', claim_limit=1)
                    worker.start()
                    process = communicate_task = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            if server_task.done():
                                await server_task
                            await asyncio.sleep(0.01)
                        assert server.started, 'native reconnect API did not start'
                        env = {**os.environ, 'STUDIO_NATIVE_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}',
                            'STUDIO_NATIVE_WORKSPACE': workspace, 'STUDIO_NATIVE_TOKEN': TOKENS['alice']}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'native-reconnect.playwright.config.ts'], cwd=LANE / 'ui',
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        saved = await state()
                        assert saved['runs'] == [{'status': 'cancelled', 'cancel_requested': True, 'mode': 'chat'}]
                        assert saved['requests'] == 1
                        assert entered.is_set() and finished.is_set()
                    finally:
                        release.set()
                        terminal_release.set()
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communicate_task is not None:
                            await communicate_task
                        await worker.stop()
                        server.should_exit = True
                        await server_task
    run_async(scenario())
