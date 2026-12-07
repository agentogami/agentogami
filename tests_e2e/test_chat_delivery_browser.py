"""T05.53 / T05.57 browser test: the delivered chat page and the embeddable widget, in Chromium, against the real host.

The host is `create_app` on real Postgres with a worker and a scripted model (no live call); Vite serves the chat page and
proxies the public channel to the host; the widget runs on a routed https "site" and talks to the host across origins
(real CORS). The Playwright side is `ui/e2e/chat-delivery.spec.ts`. Ports are picked free per run, so this runs beside
the other native specs.
"""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import pytest
import uvicorn
from delivery_harness import (
    EVIL, IDENTITY_SECRET, PUBLIC_KEY, SITE, delivery_client, serving_delivery, widget_block, working,
)
from test_api import api_db, fetch, no_network, on_the_host
from wiring_harness import settings_for

from agentogami.hosts.delivery_widget import sign_identity
from agentogami.kernel.context.identity import IDENTITY_RETRY
from agentogami.testing.census.models import Text, ToolCall

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def last_user_text(body: bytes) -> str:
    messages = json.loads(body).get('messages', [])
    for message in reversed(messages):
        if message.get('role') != 'user':
            continue
        content = message.get('content')
        if isinstance(content, str):
            return content
        return ''.join(part.get('text', '') for part in content if isinstance(part, dict))
    return ''


# / Issue #101: three scripted turns for the streaming journey. The model writes `note` and calls a tool; after the
# tool's result it writes `answer`. The visitor's question carries a marker that picks the script. `ARGUMENT_TEXT` is the
# tool's argument: it must be on no page and in no stream byte.
ARGUMENT_TEXT = 'ARGUMENT-TEXT-5521'
STREAM = {
    'zq-short': {
        'note': 'Let me look that order up for you. NOTE-SHORT-777',
        'answer': 'Your order ORD-123 has shipped and is on its way. ' + 'The carrier will deliver it to your door within three working days. ' * 7 + 'ANSWER-END-EN',
    },
    'zq-long': {
        'note': 'Let me search the documents carefully for everything relevant to this question first. NOTE-LONG-888 ' * 3,
        'answer': 'Your order ORD-123 has shipped and is on its way. ' + 'The carrier will deliver it to your door within three working days. ' * 7 + 'ANSWER-END-EN',
    },
    'zq-fa': {
        'note': 'یک لحظه صبر کنید، سفارش شما را بررسی می‌کنم. NOTE-SHORT-FA',
        'answer': 'سلام! سفارش شما ORD-123 ارسال شد و در راه است. ' + 'پیک ظرف سه روز کاری سفارش را به درب منزل شما می‌رساند. ' * 7 + 'ANSWER-END-FA',
    },
}


# The owner's chat with agent-aqt4aa, 2026-11-08. A vague question gets a question card (the `final_result` output tool),
# which the page must show as text; a follow-up first gets the gateway's identity, long enough to pass the stream's hold, which the
# kernel refuses (`context/identity.py`), then, on the retry, the real answer. "Claude Code" must never be on the page.
IDENTITY_CARD = {'questions': [{'question': 'What would you like me to research? CARD-QUESTION-530',
                                'choices': ['South Korea support programs CARD-CHOICE-ONE', 'Germany support programs'],
                                'multi_select': False}]}
IDENTITY_LEAK = ("I'm Claude Code, Anthropic's official Claude command-line tool. I can help you write code, run commands, edit "
                 "files, debug issues, and handle other development tasks. " * 2 + "What can I help you with?")
IDENTITY_ANSWER = 'The South Korea report describes the support programs for technology-based firms. ' * 4 + 'ANSWER-END-530'


def after_a_tool(body: bytes) -> bool:
    messages = json.loads(body).get('messages', [])
    content = messages[-1].get('content') if messages else None
    return isinstance(content, list) and any(isinstance(part, dict) and part.get('type') == 'tool_result' for part in content)


async def answer(sent) -> Text | ToolCall:
    """A scripted model that answers by what the visitor wrote: Persian for Persian, English otherwise. A question with a
    `zq-` marker gets the streaming script: a note and a tool call, then, after the tool's result, the long answer."""
    asked = last_user_text(sent.body)
    if 'zq-card' in asked:
        return ToolCall('final_result', IDENTITY_CARD)
    # After the card the visitor's message shares its user turn with the card's tool result (the shape that preceded the
    # gateway's identity on production), so the script reads the turn's text, not "after a tool".
    if IDENTITY_RETRY in asked:
        return Text(IDENTITY_ANSWER, chunk_chars=6, delay=0.01)
    if 'zq-leak' in asked:
        return Text(IDENTITY_LEAK, chunk_chars=6, delay=0.01)
    for marker, script in STREAM.items():
        if marker in sent.body.decode('utf-8', errors='replace'):   # the question is in the history after the tool's result too
            if after_a_tool(sent.body):
                return Text(script['answer'], chunk_chars=6, delay=0.03)
            return ToolCall('text.word_count', {'text': ARGUMENT_TEXT}, text=script['note'], chunk_chars=6)
    if any('؀' <= char <= 'ۿ' for char in asked):
        return Text('سلام! سفارش شما ORD-123 ارسال شد.', chunk_chars=6)
    return Text('Your order **ORD-123** has shipped.', chunk_chars=6)


def test_t0553_chat_page_and_widget_in_a_browser(api_db, tmp_path):
    vite_port = free_port()
    page_origin = f'http://127.0.0.1:{vite_port}'
    root = delivery_client(tmp_path, widget=widget_block(
        allowed_origins=[page_origin, SITE], title='Orders helper'))
    settings = settings_for(api_db, tmp_path, root)
    ts = int(time.time())
    identity = {'userId': '42', 'ts': ts, 'hmac': sign_identity(IDENTITY_SECRET, PUBLIC_KEY, '42', ts)}
    pair = [{'userId': user, 'ts': ts, 'hmac': sign_identity(IDENTITY_SECRET, PUBLIC_KEY, user, ts)} for user in ('51', '52', 'anon')]
    forged = {'userId': '42', 'ts': ts, 'hmac': sign_identity(IDENTITY_SECRET, PUBLIC_KEY, '43', ts)}

    async def scenario():
        async with serving_delivery(settings, root, replies=[answer] * 60) as api:
            async with working(api.kernel):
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
                            if server_task.done():
                                await server_task
                            await asyncio.sleep(0.01)
                        assert server.started, 'the host did not start'
                        env = {**os.environ, 'CHAT_E2E_API': f'http://127.0.0.1:{listener.getsockname()[1]}',
                               'CHAT_E2E_PORT': str(vite_port), 'CHAT_E2E_KEY': PUBLIC_KEY, 'CHAT_E2E_SITE': SITE,
                               'CHAT_E2E_EVIL': EVIL, 'CHAT_E2E_IDENTITY': json.dumps(identity),
                               'CHAT_E2E_FORGED': json.dumps(forged), 'CHAT_E2E_PAIR': json.dumps(pair),
                               'CHAT_E2E_STREAM': json.dumps(STREAM), 'CHAT_E2E_ARGUMENT': ARGUMENT_TEXT}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js',
                            'test', '--config', 'chat-delivery.playwright.config.ts'], cwd=LANE / 'ui',
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                        communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                        output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=420)
                        print(output.decode('utf-8', errors='replace'))
                        assert process.returncode == 0, output.decode('utf-8', errors='replace')
                        from sqlalchemy import select
                        from agentogami.capabilities.quality.tables import feedback
                        async with api.host.engine.connect() as conn:
                            stored = [dict(row) for row in (await conn.execute(select(feedback).where(
                                feedback.c.client_id == settings.client_id))).mappings().all()]
                        runs = await fetch(api.host, "SELECT principal->>'subject_id' AS subject FROM runs WHERE client_id = :c",
                                           c=settings.client_id)
                        return runs, stored
                    finally:
                        if process is not None and process.returncode is None:
                            process.kill()
                        if communicate_task is not None:
                            await communicate_task
                        server.should_exit = True
                        await server_task

    runs, stored = on_the_host(root, scenario())
    subjects = [row['subject'] for row in runs]
    assert subjects.count('widget-user:42') == 1, 'the signed widget user ran exactly once'
    assert subjects.count('widget-user:51') == 1 and subjects.count('widget-user:52') == 1, 'two people in one tab ran once each'
    assert subjects.count('widget-user:anon') == 1, 'a signed user named anon ran once, apart from the anonymous visitor'
    assert not any(subject == 'widget-user:43' for subject in subjects), 'a forged signature started nothing'
    assert all(subject.startswith(('widget-visitor:', 'widget-user:')) for subject in subjects)
    # 05.55: the thumbs the browser tests gave reached the table, with the customer's own words and no staff giver.
    assert {row['giver_kind'] for row in stored} == {'end_user'} and all(row['workspace_id'] is None for row in stored)
    downs = [row for row in stored if row['rating'] == 'down']
    assert any(row['comment'] == 'It gave me the wrong date.' for row in downs), 'the comment on the thumbs-down was kept'
    assert any(row['rating'] == 'up' for row in stored) and all(row['state'] == 'new' for row in stored)
