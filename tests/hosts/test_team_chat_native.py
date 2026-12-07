"""on the real host (`create_app`): the public-link switch and the team door as the one app mounts them.

- The switch holds at once: the owner turns the public link on, a visitor's chat page is forwarded; the owner turns it off through the
  HTTP route (its own human-owner check, `body_of`), and the next visitor request is the 404 of no agent with nothing forwarded (the
  route reaches the app's one gateway, whose slug cache would otherwise keep the door open for up to SLUG_CACHE_S).
- `mount_gateway(..., authenticator=...)` mounts the team door on the real app: signed out is 401, a public widget's visitor token
  is no Studio sign-in (401), and a customer agent has no team chat (404). Nothing reaches any agent on a refusal.
"""
import json

import httpx
import pytest
from test_api import ALICE, BOB, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from wiring_harness import settings_for

from agentogami.contracts import SpecRef
from agentogami.hosts.golive_deployer import Deployer, DeployerConfig
from agentogami.hosts.golive_spool import ServeRequest
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from tests.hosts.test_client_export import committed
from tests.hosts.test_golive_deployer import Docker, Http, routes_file_of

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")
PUBLIC = 'https://app.example.test'
SECRET = 'platform-gateway-secret-0123456789abcdef0123456789abcdef'


@pytest.mark.postgres
def test_the_public_link_switch_holds_at_once_and_the_team_door_is_mounted_on_the_real_app(api_db, tmp_path_factory, monkeypatch):
    path = tmp_path_factory.mktemp('teamchat')
    root = api_client(path)
    spool = path / 'spool'
    for name, value in (('AGENTOGAMI_GOLIVE_DIR', str(spool)), ('AGENTOGAMI_SECRET_DEVELOPER_GATEWAY', SECRET),
                        ('AGENTOGAMI_PUBLIC_URL', PUBLIC), ('AGENTOGAMI_TRUST_PROXY', '1')):
        monkeypatch.setenv(name, value)
    forwarded: list[str] = []

    def agent(request: httpx.Request) -> httpx.Response:
        forwarded.append(request.url.path)
        return httpx.Response(200, content=b'<!doctype html>chat', headers={'Content-Type': 'text/html'})

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            app = api.client._transport.app
            gateway = app.state.agent_gateway
            gateway._transport = httpx.MockTransport(agent)       # the agent's own container, answered here
            _, store, wid, owner = await committed(api)
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            live_url = f'/api/workspaces/{wid}/designer/live'
            record_spec_decision(store, wid, owner, ref, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
            assert (await api.client.get(live_url, headers=ALICE)).status_code == 200
            [name] = sorted((spool / 'requests').glob('gl-*.json'))
            request = ServeRequest.model_validate(json.loads(name.read_text()))
            deploy = json.loads(__import__('zipfile').ZipFile(name.with_suffix('.zip')).read('deploy/dev.yaml'))
            ui = path / 'ui'
            ui.mkdir()
            (ui / 'index.html').write_text('<html></html>')
            holder = []
            config = DeployerConfig.model_validate(dict(spool=spool, home=path / 'home', image='agentogami:test', env='dev',
                ui_dist=ui, ports=(18470, 18479), project_prefix='aklive', provider_label='openrouter', ingress_network='agentogami-ingress',
                providers={item: {'base_url': 'http://gateway:9000/x'} for item in deploy['providers']}))
            deployer = Deployer(config, docker=Docker(), http=Http(holder), port_free=lambda port: True, log=lambda _: None,
                                routes_file=routes_file_of(path))
            holder.append(deployer)
            deployer.heartbeat()
            assert deployer.tick() == [request.request_id]
            view = (await api.client.get(live_url, headers=ALICE)).json()
            assert (view['status'], view['public_chat'], view['public_link'], view.get('chat_url')) == ('live', 'ready', 'off', None)

            seen = {}
            turned = await api.client.post(f'{live_url}/public-link', json={'request_id': 'pl-on', 'on': True}, headers=ALICE)
            assert turned.status_code == 200, turned.text
            page = turned.json()['chat_url'].removeprefix(PUBLIC)
            seen['on'] = await api.client.get(page)
            calls_on = list(forwarded)
            seen['bob_off'] = await api.client.post(f'{live_url}/public-link', json={'request_id': 'pl-bob', 'on': False}, headers=BOB)
            seen['still_on'] = await api.client.get(page)
            off = await api.client.post(f'{live_url}/public-link', json={'request_id': 'pl-off', 'on': False}, headers=ALICE)
            assert off.status_code == 200 and off.json()['public_link'] == 'off'
            before = len(forwarded)
            seen['off'] = await api.client.get(page)
            seen['widget_off'] = await api.client.post(page.removesuffix('/chat') + '/widget/v1/session', json={'public_key': 'x'},
                                                       headers={'Origin': 'https://shop.example'})
            after = len(forwarded)

            team = f'/api/workspaces/{wid}/team-chat/widget/v1/session'
            seen['team_signed_out'] = await api.client.post(team, json={'public_key': 'x'})
            seen['team_visitor_token'] = await api.client.post(team, json={'public_key': 'x'},
                                                               headers={'Authorization': 'Bearer wst1.eyJ2IjoxfQ.c2ln'})
            seen['team_customer'] = await api.client.post(team, json={'public_key': 'x'}, headers=ALICE)
            seen['team_bob'] = await api.client.post(team, json={'public_key': 'x'}, headers=BOB)
            return seen, calls_on, before, after, len(forwarded)

    seen, calls_on, before, after, total = on_the_host(root, scenario())
    assert seen['on'].status_code == 200 and calls_on == ['/chat']
    assert seen['bob_off'].status_code == 404, "another person cannot switch the owner's link"
    assert seen['still_on'].status_code == 200
    assert (seen['off'].status_code, seen['widget_off'].status_code) == (404, 404), 'off at once, not after the slug cache'
    assert after == before and total == before, 'nothing reached the agent once the link was off, nor from the team door'
    assert (seen['team_signed_out'].status_code, seen['team_visitor_token'].status_code) == (401, 401)
    assert (seen['team_customer'].status_code, seen['team_bob'].status_code) == (404, 404)
