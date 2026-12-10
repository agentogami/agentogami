"""Team invites on the real Studio page, with two (or three) people signed in through the host's own Google routes on a fake
Google transport, a real host on a fresh schema of the test Postgres, and no model at all.

`TEAM_SPEC` picks the Playwright spec: `team-invites.spec.ts` (slice 5: the owner's Team page, the Join banner and dialog, the member's
shell, Leave team, Cancel invitation; pictures in English, Persian and at 390 px) and `team-journey.spec.ts` (slice 7: a newcomer joins
by signing in, opens the team chat, is removed, and the member route sweep in the browser) and `team-builders.spec.ts` (the owner
invites a builder and changes roles; the builder works in Studio's own shell without the owner's controls, the host refuses the
owner's routes 403 `owner_only`, and made a member the builder is signed out).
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
from urllib.parse import parse_qs, urlparse

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import httpx
import pytest
import uvicorn
from sqlalchemy import text
from test_admin_people import GOOGLE_ID, people_client, run, served
from test_api import api_db, no_network  # noqa: F401 (fixtures)
from test_google_signin import CODE

from agentogami.contracts import Scope
from agentogami.hosts.identity_registry import TEAM_INVITES_VAR, invite_account
from agentogami.kernel.policy import google_invites

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


@pytest.fixture(autouse=True)
def studio_on_this_client(monkeypatch):
    """Studio's backend on the example client (tests/conftest.py `studio_on_a_non_brain_client`, which tests_e2e does not load)."""
    from agentogami.hosts import services
    monkeypatch.setattr(services, 'brings_product_layer', lambda client: client is not None)

NOW_PANEL = ('pat@example.com', 'leo@example.com')
PORT_UI = 5193


async def sign_in(api, base: str, email: str) -> list[dict]:
    """The host's own `/start` and `/callback` for `email`, on the fake Google: the session cookie the browser then carries."""
    person = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=base)
    started = await person.get('/api/auth/google/start', params={'return_to': '/'})
    query = {k: v[0] for k, v in parse_qs(urlparse(started.headers['location']).query).items()}
    now = time.time()
    api.google.claims = {'iss': 'https://accounts.google.com', 'aud': GOOGLE_ID, 'exp': now + 300, 'iat': now - 5, 'nonce': query['nonce'],
                         'sub': 'sub-' + email, 'email': email, 'email_verified': True, 'name': email.split('@')[0].title()}
    done = await person.get('/api/auth/google/callback', params={'code': CODE, 'state': query['state']})
    assert done.status_code == 302 and done.headers['location'] == '/', (email, done.headers.get('location'))
    cookies = [{'name': cookie.name, 'value': cookie.value} for cookie in person.cookies.jar]
    await person.aclose()
    return cookies


def drive(api_db, tmp_path, monkeypatch, spec: str, *, extra=None):
    monkeypatch.setenv(TEAM_INVITES_VAR, '1')
    spool = tmp_path / 'spool'
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(spool))
    root = people_client(tmp_path, extra=lambda deploy: deploy['identity']['google'].update(public_origin=f'http://127.0.0.1:{PORT_UI}'))

    async def scenario():
        async with served(api_db, tmp_path, root) as api:
            async with api.host.engine.begin() as conn:
                await conn.execute(text('DELETE FROM account_members'))
            async with api.host.units(Scope.system('t1')) as uow:
                for email in NOW_PANEL:
                    await google_invites.add_invite(uow, client_id='t1', email=email, account=invite_account(email), admin=False,
                                                    invited_by='boss', invited_at=api.kernel.clock())
        async with served(api_db, tmp_path, root, clean=False) as api:
            base = f'http://127.0.0.1:{PORT_UI}'
            people = {email: await sign_in(api, base, email) for email in NOW_PANEL}
            env = {'TEAM_PEOPLE': json.dumps(people), 'TEAM_SHOTS': os.environ.get('TEAM_SHOTS') or str(tmp_path / 'shots'),
                   'TEAM_SPOOL': str(spool)}
            if extra is not None:
                env.update(await extra(api, base))
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(api.app, log_level='warning', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communication = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        await asyncio.sleep(0.01)
                    assert server.started
                    env = {**os.environ, **env, 'TEAM_BASE': f'http://127.0.0.1:{listener.getsockname()[1]}', 'TEAM_SPEC': spec}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js', 'test', '--config',
                                                'team-invites.playwright.config.ts'], cwd=LANE / 'ui', env=env,
                                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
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

    run(root, scenario())


def live_team_agent(spool: Path):
    """The owner makes a workspace and the deployer's state says it serves as a team (internal) agent: the team agents list has one."""
    async def make(api, base):
        from developer_harness import serve_state, write_state
        owner = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=base, headers={'Origin': base})
        owner.cookies.update({cookie['name']: cookie['value'] for cookie in await sign_in(api, base, 'pat@example.com')})
        made = await owner.post('/api/workspaces', json={})
        assert made.status_code == 201, made.text
        await owner.aclose()
        wid = made.json()['workspace_id']
        write_state(spool, serve_state(wid, audience='internal'))
        return {'TEAM_AGENT_ID': wid}
    return make


def test_an_owner_invites_a_colleague_who_joins_by_a_click_uses_the_member_shell_and_leaves(api_db, tmp_path, monkeypatch):
    drive(api_db, tmp_path, monkeypatch, 'team-invites.spec.ts', extra=live_team_agent(tmp_path / 'spool'))


def newcomer_on_a_live_team_agent(spool: Path):
    """The owner's team agent is served for the team chat (this platform's gateway secret, its page among the agent's sites), the owner
    invites a newcomer, and the newcomer signs in through the host's own routes: signing in is joining (the hook)."""
    async def make(api, base):
        from developer_harness import PUBLIC, serve_state, write_state
        owner = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=base, headers={'Origin': base})
        owner.cookies.update({cookie['name']: cookie['value'] for cookie in await sign_in(api, base, 'pat@example.com')})
        made = await owner.post('/api/workspaces', json={})
        assert made.status_code == 201, made.text
        wid = made.json()['workspace_id']
        write_state(spool, serve_state(wid, audience='internal', origins=(PUBLIC,)))
        invited = await owner.post('/api/account/team/invites', json={'email': 'mia@example.com', 'request_id': 'journey-1'})
        assert invited.status_code == 201, invited.text
        await owner.aclose()
        member = await sign_in(api, base, 'mia@example.com')
        assert api.kernel.identity.member('mia@example.com').role == 'member', 'signing in was joining'
        return {'TEAM_AGENT_ID': wid, 'TEAM_MEMBER': json.dumps(member)}
    return make


def test_a_newcomer_joins_by_signing_in_reaches_the_team_chat_and_nothing_else_and_is_removed(api_db, tmp_path, monkeypatch):
    from developer_harness import PUBLIC, SECRET
    monkeypatch.setenv('AGENTOGAMI_SECRET_DEVELOPER_GATEWAY', SECRET)
    monkeypatch.setenv('AGENTOGAMI_PUBLIC_URL', PUBLIC)
    drive(api_db, tmp_path, monkeypatch, 'team-journey.spec.ts', extra=newcomer_on_a_live_team_agent(tmp_path / 'spool'))


def builder_on_the_owners_agent():
    """The owner makes an agent and invites MIA as a builder; MIA signs in through the host's own routes, which is joining."""
    async def make(api, base):
        owner = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=base, headers={'Origin': base})
        owner.cookies.update({cookie['name']: cookie['value'] for cookie in await sign_in(api, base, 'pat@example.com')})
        made = await owner.post('/api/workspaces', json={})
        assert made.status_code == 201, made.text
        invited = await owner.post('/api/account/team/invites',
                                   json={'email': 'mia@example.com', 'request_id': 'builders-1', 'role': 'builder'})
        assert invited.status_code == 201 and invited.json()['role'] == 'builder', invited.text
        await owner.aclose()
        builder = await sign_in(api, base, 'mia@example.com')
        assert api.kernel.identity.member('mia@example.com').role == 'builder', 'signing in was joining'
        return {'TEAM_AGENT_ID': made.json()['workspace_id'], 'TEAM_BUILDER': json.dumps(builder)}
    return make


def test_an_owner_has_a_builder_who_works_without_the_owners_controls_and_is_made_a_member(api_db, tmp_path, monkeypatch):
    drive(api_db, tmp_path, monkeypatch, 'team-builders.spec.ts', extra=builder_on_the_owners_agent())
