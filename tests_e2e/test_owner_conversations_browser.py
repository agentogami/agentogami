"""The real Studio page, driven by a customer who signed up with Google under the invite grant (never client staff),
on their own live agent's Conversations tab and on Home's digest. The real host on the test Postgres, a scripted model, a stub served
agent behind the real deployer on the Go live spool (`tests/hosts/test_conversations_workspace_owner.py` builds all of it).

Offline (no live call). Before the tab said "Only your team's staff can read conversations." and Home showed no digest."""
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
from datetime import timezone
from pathlib import Path

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import pytest
import uvicorn
from test_api import api_db, no_network, on_the_host  # noqa: F401
from test_conversations_workspace_owner import (NEWCOMER, customer, live, owner_client, owner_studio, served_agent, signed_in,
                                                try_and_runs_turn)
from tests.hosts.test_golive_reads import Served
from wiring_harness import settings_for

from agentogami.hosts.studio_conversations import period_days
from agentogami.testing.census.models import Text

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_a_customer_owner_sees_their_agents_conversations_and_homes_digest_on_the_real_page(api_db, tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_GOOGLE_OPEN_SIGNUP', '1')
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(tmp_path / 'spool'))
    root, extra = owner_client(tmp_path)
    served = Served()

    async def scenario():
        async with owner_studio(settings_for(api_db, tmp_path, root), root, [Text('We open at nine.'), Text('Spare.')], extra) as s:
            browser = await signed_in(s, NEWCOMER)
            owner = await customer(s, NEWCOMER)
            wid = (await browser.post('/api/workspaces', json={})).json()['workspace_id']
            await try_and_runs_turn(s, owner, wid, 'When do you open?')
            first, last = period_days('this_week', s.kernel.clock().astimezone(timezone.utc).date())
            served_agent(served, first, last)
            cookies = [{'name': cookie.name, 'value': cookie.value} for cookie in browser.cookies.jar]
            await browser.aclose()
            async with live(tmp_path, s, wid, served):
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(s.app, log_level='warning', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    process = communication = None
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            await asyncio.sleep(0.01)
                        assert server.started
                        env = {**os.environ, 'OWNER_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}', 'OWNER_WORKSPACE': wid,
                               'OWNER_COOKIES': json.dumps(cookies), 'OWNER_SHOTS': os.environ.get('OWNER_SHOTS') or str(tmp_path / 'shots')}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js', 'test', '--config',
                                                    'owner-conversations.playwright.config.ts'],
                                                   cwd=LANE / 'ui', env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communication = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communication), timeout=280)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    finally:
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communication is not None:
                            await communication
                        server.should_exit = True
                        await server_task
    on_the_host(root, scenario())
