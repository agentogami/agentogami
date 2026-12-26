"""Issue #112: the real Studio page, driven by a person signed in with Google under the exact invite grant (a real session cookie from
the real sign-up route), through design, build, self-test, try-out, Go live and Stop, with a scripted model and a real host.

Offline (no live call). What the page cannot do here is said in `ui/e2e/invited-journey.spec.ts`."""
import asyncio
import copy
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlparse

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import httpx
import pytest
import uvicorn
from clients.brain.test_asgi_brain import _secret_values, brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_google_signin import CODE, FakeGoogle
from test_quality_native import configured
from test_rebuild_selftest import _versions
from tests.capabilities.test_quality_sets import CASE
from wiring_harness import edit_yaml, key_secrets
from brain import designer_ops as ops
from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.quality.models import QualityScope
from agentogami.contracts import SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.identity_registry import invite_account
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.test_world import demo_fixture
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.worker import Worker
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]

ORIGIN = 'http://127.0.0.1:5191'
GOOGLE_ID = 'invited-journey.apps.googleusercontent.com'
GRANT = {'scopes': ['tools.read', 'workspace.propose', 'workspace.build'], 'roles': ['client'], 'client_staff': False}
NEWCOMER = 'newcomer@example.com'
WORDS = 'Answer my customers questions about opening hours'


def _secrets():
    values = dict(_secret_values())
    values[variable_for(SecretRef(secret='google_client_id'))] = GOOGLE_ID
    values[variable_for(SecretRef(secret='google_client_secret'))] = 'GOCSPX-planted-google-secret-0042'
    return key_secrets(**values)


async def writer_finds_nothing(sent):
    """Staging a test set asks the platform's independent case writer (capabilities/quality/client_requests.py) once per build,
    on the same model chain as the designer, before the designer's next reply. It finds nothing to add here, so the set stays
    the one the designer staged."""
    assert 'You write test cases' in json.dumps(json.loads(sent.body).get('system')), 'expected the case writer request'
    return Text('{"cases": []}')


async def answer_or_judge(sent):
    body = json.loads(sent.body)
    if 'Grade each supplied criterion' not in json.dumps(body.get('system')):
        return Text('Shipped')
    content = body['messages'][-1]['content']
    payload = content if isinstance(content, str) else ''.join(block.get('text', '') for block in content)
    data = json.loads(re.search(r'<untrusted-evaluation>\n(.*)\n</untrusted-evaluation>', payload, re.S).group(1))
    answer = data['answer'] if isinstance(data['answer'], str) else 'Shipped'
    criteria = [{'result': 'passed', 'reason': f'The answer says "{answer}".'}
                for _ in range(('answer' in data['expected']) + len(data['expected'].get('criteria', ())))]
    return Text(json.dumps({'criteria': criteria}))


def test_an_invited_person_builds_tests_and_puts_their_own_agent_live_on_the_real_page(brain_api_db, brain_client, tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_GOOGLE_OPEN_SIGNUP', '1')
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(tmp_path / 'spool'))
    def invite(deploy):
        deploy['identity']['google'] = {'client_id': {'secret': 'google_client_id'}, 'client_secret': {'secret': 'google_client_secret'},
                                        'public_origin': ORIGIN, 'allow': [], 'invite_grant': copy.deepcopy(GRANT)}
    edit_yaml(brain_client / 'deploy/dev.yaml', invite)
    settings, _, products = configured(brain_api_db, tmp_path, brain_client, inject=False)
    client = load_client(brain_client, 'dev')
    shared = {}

    async def draft(_):
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': WORDS, 'evidence': {'kind': 'client_words', 'text': WORDS}}]})

    async def build(_):
        made = ops.loads(products.owned(shared['actor'], shared['wid']).read_file(shared['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': shared['wid'], 'spec_hash': 'sha256:' + made.spec_hash})

    def world():
        account = invite_account(NEWCOMER)
        return demo_fixture(QualityScope(client_id=settings.client_id, tenant_id=account, subject_id=account,
                                         workspace_id=shared['wid'])).model_dump(mode='json', by_alias=True)

    def quality(name, value=None, make=None, revision=None):
        async def call(_):
            return ToolCall(name, dict(workspace_id=shared['wid'], draft_id='page', payload=make() if make else value, expected_revision=revision))
        return call

    case_set = {'cases': [CASE], 'settings': {}}

    async def evaluate(_):
        # F4: the normal first self-test, the designer's own dispatched eval_run under the build approval
        published = await _versions(shared['kernel'], shared['wid'])
        return ToolCall('eval_run', dict(workspace_id=shared['wid'], set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(shared['wid'])['spec_ref']))
    async def approve_set(sent):
        # An agent for customers gets the platform's own question in its first set (quality/off_purpose.py), so the draft is no longer the
        # payload the designer staged: it is approved by the sha256 the staging receipt gave, as that receipt says.
        results = [block['content'] for message in json.loads(sent.body)['messages'] if isinstance(message['content'], list)
                   for block in message['content'] if block.get('type') == 'tool_result']
        texts = [content if isinstance(content, str) else content[0]['text'] for content in results]
        staged = json.loads(next(text for text in reversed(texts) if 'off_purpose_case' in text))
        return ToolCall('approve_quality_set', dict(workspace_id=shared['wid'], draft_id='page', sha256=staged['sha256'], expected_revision=0))

    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}), Text('Recorded your purpose.'),
        draft, Text('Your first draft is ready.'),
        build, Text('Your agent is built.'),
        quality('stage_quality_set', value=case_set), writer_finds_nothing, Text('Test questions drafted.'),
        approve_set, Text('Test questions published.'),
        quality('stage_quality_fixture', make=world), Text('Test world drafted.'),
        quality('approve_quality_fixture', make=world, revision=0), Text('Test world published.'),
        evaluate, Text('Self-test admitted.'),
        Text('We open at nine.'), *[Text('spare')] * 3])
    target = CensusTransport('anthropic', [answer_or_judge] * 60)

    async def scenario():
        secrets = _secrets()
        deps = await host_brain_deps(settings, client, secrets, products=products)
        google = FakeGoogle()
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox(),
                                   products=products) as kernel:
                authenticator = await authenticator_for(kernel)
                authenticator.google.transport = httpx.MockTransport(google.handler)
                shared['kernel'] = kernel
                stop = asyncio.Event()
                app = create_app(kernel, authenticator, products=products, stop=stop)
                person = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={'Origin': ORIGIN})
                started = await person.get('/api/auth/google/start', params={'return_to': '/'})
                query = {k: v[0] for k, v in parse_qs(urlparse(started.headers['location']).query).items()}
                now = time.time()
                google.claims = {'iss': 'https://accounts.google.com', 'aud': GOOGLE_ID, 'exp': now + 300, 'iat': now - 5, 'nonce': query['nonce'],
                                 'sub': 'sub-1', 'email': NEWCOMER, 'email_verified': True, 'name': 'New Person'}
                done = await person.get('/api/auth/google/callback', params={'code': CODE, 'state': query['state']})
                assert done.status_code == 302 and done.headers['location'] == '/', done.headers.get('location')
                account = invite_account(NEWCOMER)
                shared['actor'] = (await kernel.composer._authority.current(settings.client_id, account, account)).principal
                assert 'tasks.write' not in shared['actor'].scopes and (await kernel.composer._authority.current(settings.client_id, account, account)).client_staff is False
                created = await person.post('/api/workspaces', json={})
                assert created.status_code == 201, created.text
                wid = shared['wid'] = created.json()['workspace_id']
                assert (await person.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', json={'selected_mode': 'work'})).status_code == 200
                assert (await person.put(f'/api/workspaces/{wid}/composition/profile', json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                cookies = [{'name': cookie.name, 'value': cookie.value} for cookie in person.cookies.jar]
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen()
                    server = uvicorn.Server(uvicorn.Config(app, log_level='warning', lifespan='off'))
                    server_task = asyncio.create_task(server.serve(sockets=[listener]))
                    worker = Worker(kernel.runtime, worker_id='invited-browser', claim_limit=2)
                    worker.start()
                    process = communication = scanner_task = None
                    async def scan():
                        hook = kernel.runtime._evaluation_scan
                        async with httpx.AsyncClient(transport=target) as judged:
                            hook.http_client = judged
                            while not stop.is_set():
                                await hook.scan()
                                await asyncio.sleep(0.3)
                    try:
                        for _ in range(500):
                            if server.started:
                                break
                            await asyncio.sleep(0.01)
                        assert server.started
                        scanner_task = asyncio.create_task(scan())
                        env = {**os.environ, 'INVITED_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}', 'INVITED_WORKSPACE': wid,
                               'INVITED_COOKIES': json.dumps(cookies), 'INVITED_SHOTS': os.environ.get('INVITED_SHOTS') or str(tmp_path / 'shots')}
                        process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js', 'test', '--config', 'invited-journey.playwright.config.ts'],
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
                        stop.set()
                        await worker.stop()
                        if scanner_task is not None:
                            await scanner_task
                        server.should_exit = True
                        await server_task
                        await person.aclose()
    run_async(scenario())
