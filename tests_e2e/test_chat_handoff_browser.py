"""browser journey: a hand-off on the REAL host, seen by an open chat page that never reloads.

The live check of (bc1, check 4) found that an open chat page kept saying "Working on it" while the run waited on its
hand-off card: the page reads the run again only on a `refresh` frame, and the status change to waiting came with an event the
visitor's stream dropped. The fixture specs could not see that, because they play the host. Here the host is `create_app` on
real Postgres with a worker and a scripted model (no live call), served by uvicorn; Vite serves the chat page and proxies the
public channel to it. The Playwright side is `ui/e2e/chat-handoff-native.spec.ts`, in the live order: the page opens, the
visitor asks, the run streams and calls `hand_off_to_person`; then, with no reload, the page shows the waiting sentence and the
contact form; the visitor leaves a contact; the client's staff take the card (the staff desk and the decision route, with the
staff token); the run goes on and the page shows the answer.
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
from delivery_harness import PUBLIC_KEY, SITE, delivery_client, serving_delivery, widget_block, working
from test_api import BOB_TOKEN, api_db, fetch, no_network, on_the_host  # noqa: F401  (fixtures)
from wiring_harness import edit_yaml, settings_for

from agentogami.testing.census.models import Text, ToolCall

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]

ASK = {'reason': 'visitor_asked', 'summary': 'Wants a person about a birthday cake order.'}
NOTE = 'Let me pass this on to someone on our team who can help you with the birthday cake. ' * 3
TAKEN = 'A colleague from the bakery has your request and will email you about the cake today. TAKEN-END'


async def answer(sent):
    """The first turn streams a note and calls the hand-off; after the staff took it, the answer."""
    body = json.loads(sent.body)
    last = body.get('messages', [])[-1].get('content') if body.get('messages') else None
    if isinstance(last, list) and any(isinstance(part, dict) and part.get('type') == 'tool_result' for part in last):
        return Text(TAKEN, chunk_chars=6)
    await asyncio.sleep(0.5)       # the page is following the stream before the hand-off is raised
    return ToolCall('hand_off_to_person', ASK, text=NOTE, chunk_chars=6)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize('language', ['en', 'fa'])
def test_d706_an_open_chat_page_follows_a_hand_off_on_the_real_host_with_no_reload(api_db, tmp_path, language):
    vite_port = free_port()
    page_origin = f'http://127.0.0.1:{vite_port}'
    root = delivery_client(tmp_path, widget=widget_block(allowed_origins=[page_origin, SITE], title='Bakery helper',
                                                         language=language, scopes=['text.read', 'handoff.ask']))

    def spec(raw):
        raw.update(profile='act', capabilities={**raw.get('capabilities', {}), 'handoff': {}})
        raw['policy'] = {'approvals': {'hand_off_to_person': {'reviewers': {'role': 'supervisor', 'not_requester': True}}}}
    edit_yaml(root / 'agent.yaml', spec)
    edit_yaml(root / 'deploy' / 'dev.yaml', lambda raw: raw['identity']['tokens'][1].update(client_staff=True, roles=['supervisor']))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[answer] * 10) as api, working(api.kernel):
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(api.app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communicate_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        await asyncio.sleep(0.01)
                    assert server.started, 'the host did not start'
                    env = {**os.environ, 'CHAT_E2E_API': f'http://127.0.0.1:{listener.getsockname()[1]}',
                           'CHAT_E2E_PORT': str(vite_port), 'CHAT_E2E_STAFF': BOB_TOKEN, 'CHAT_E2E_LANGUAGE': language,
                           'CHAT_E2E_TAKEN': TAKEN}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js', 'test', '--config',
                                                'chat-handoff-native.playwright.config.ts'], cwd=LANE / 'ui', env=env,
                                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=300)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    return await fetch(api.host, "SELECT kind, contact, name FROM handoff_contacts WHERE client_id = :c",
                                       c=settings.client_id)
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    server.should_exit = True
                    await server_task

    rows = on_the_host(root, scenario())
    assert [(row['kind'], row['contact']) for row in rows] == [('email', 'sara@example.com')], 'the contact the open page sent was stored'
