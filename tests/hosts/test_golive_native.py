"""(1) on the real host: the routes mounted by create_app, the real 05.44 export of a committed build written into the
spool, the real deployer (Docker and HTTP stand-ins) serving it, the receipt in the ledger and the blueprint's Live step."""
import io
import json
import zipfile

import pytest
import yaml
from test_api import ALICE, BOB, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from wiring_harness import settings_for

from agentogami.contracts import SpecRef
from agentogami.hosts.delivery_receipt import receipt_state
from agentogami.hosts.golive_deployer import Deployer, DeployerConfig
from agentogami.hosts.golive_spool import ServeRequest
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from tests.hosts.test_client_export import committed
from tests.hosts.test_golive_deployer import Docker, Http, routes_file_of


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.postgres
def test_go_live_on_the_host_exports_the_build_into_the_spool_and_records_what_was_read_back(api_db, tmp_path_factory,
                                                                                            monkeypatch):
    path = tmp_path_factory.mktemp('golive')
    root = api_client(path)
    spool = path / 'spool'
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(spool))

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, owner = await committed(api)
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            live_url = f'/api/workspaces/{wid}/designer/live'
            first = await api.client.get(live_url, headers=ALICE)
            assert first.status_code == 200 and first.json()['status'] == 'not_live', first.text
            # the Go live click's own record (its gates are 05.37's tests); then the next read writes the request
            record_spec_decision(store, wid, owner, ref, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
            assert (await api.client.get(live_url, headers=BOB)).status_code == 404
            assert (await api.client.get(live_url)).status_code == 401
            view = (await api.client.get(live_url, headers=ALICE)).json()
            assert (view['configured'], view['status']) == (True, 'waiting')
            [name] = sorted((spool / 'requests').glob('gl-*.json'))
            request = ServeRequest.model_validate(json.loads(name.read_text()))
            assert (request.kind, request.spec_ref, request.audience) == ('serve', ref, 'customer')
            data = name.with_suffix('.zip').read_bytes()
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                agent = json.loads(archive.read('agent.yaml'))
                deploy = json.loads(archive.read('deploy/dev.yaml'))
                assert agent['audience'] == 'customer' and 'public_widget' in deploy['channels']
            # the host's deployer serves it (its Docker and HTTP are stand-ins here; the real run is the e2e evidence)
            ui = path / 'ui'
            ui.mkdir()
            (ui / 'index.html').write_text('<html></html>')       # P74: an empty chat page folder is refused
            holder = []
            config = DeployerConfig.model_validate(dict(spool=spool, home=path / 'home', image='agentogami:test', env='dev',
                ui_dist=ui, ports=(18470, 18479), project_prefix='aklive', provider_label='offline-smoke',
                providers={name_: {'base_url': 'http://gateway:9000/x'} for name_ in deploy['providers']}))
            deployer = Deployer(config, docker=Docker(), http=Http(holder), port_free=lambda port: True, log=lambda _: None,
                                routes_file=routes_file_of(path))
            holder.append(deployer)
            deployer.heartbeat()
            assert deployer.tick() == [request.request_id]
            live = (await api.client.get(live_url, headers=ALICE)).json()
            # A client who is not the operator is never shown this server's loopback addresses
            assert (live['status'], live['current'], live.get('chat_url'), live.get('api_url'), live.get('snippet')) == (
                'live', True, None, None, None)
            assert live['public_key'] and live['local'] is True and '127.0.0.1' not in json.dumps(live)
            assert receipt_state(store, wid, owner, ref) is not None
            blueprint = (await api.client.get(f'/api/workspaces/{wid}/blueprint', headers=ALICE)).json()
            step = next(item for item in blueprint['steps'] if item['key'] == 'live')
            assert step['summary'].startswith('Delivered — tested locally (not yet deployed)')
            stopped = await api.client.post(f'{live_url}/stop', json={'request_id': 's1'}, headers=ALICE)
            assert stopped.status_code == 200 and stopped.json()['status'] == 'stopping'
            assert (await api.client.post(f'{live_url}/stop', json={'request_id': 's2', 'extra': 1},
                                          headers=ALICE)).status_code == 422
            deployer.tick()
            assert (await api.client.get(live_url, headers=ALICE)).json()['status'] == 'stopped'
            blueprint = (await api.client.get(f'/api/workspaces/{wid}/blueprint', headers=ALICE)).json()
            assert next(item for item in blueprint['steps'] if item['key'] == 'live')['state'] == 'unavailable'

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_d524_the_start_route_takes_up_to_four_starter_questions_from_the_owner_only_and_the_served_page_offers_them(
        api_db, tmp_path_factory, monkeypatch):
    """Issue #85 item 6 on the real host: `POST .../designer/live/start` with `starters` (the same route and the same owner check as
    the allowed websites), refused with 422 when over the limits the page reads, 404 for a stranger and 401 without a token; a good
    one reaches the spool, the deployer writes it into the agent's delivery file, and the owner's view reads it back."""
    path = tmp_path_factory.mktemp('starters')
    root = api_client(path)
    spool = path / 'spool'
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(spool))
    good = ['What do you sell?', 'مدارک شما چیست؟', '<b>not html</b>']

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, owner = await committed(api)
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            live_url = f'/api/workspaces/{wid}/designer/live'
            record_spec_decision(store, wid, owner, ref, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
            assert (await api.client.get(live_url, headers=ALICE)).status_code == 200
            [first] = sorted((spool / 'requests').glob('gl-*.json'))
            deploy = json.loads(zipfile.ZipFile(io.BytesIO(first.with_suffix('.zip').read_bytes())).read('deploy/dev.yaml'))
            ui = path / 'ui'
            ui.mkdir()
            (ui / 'index.html').write_text('<html></html>')
            holder = []
            config = DeployerConfig.model_validate(dict(spool=spool, home=path / 'home', image='agentogami:test', env='dev',
                ui_dist=ui, ports=(18470, 18479), project_prefix='aklive', provider_label='offline-smoke',
                providers={name_: {'base_url': 'http://gateway:9000/x'} for name_ in deploy['providers']}))
            deployer = Deployer(config, docker=Docker(), http=Http(holder), port_free=lambda port: True, log=lambda _: None,
                                routes_file=routes_file_of(path))
            holder.append(deployer)
            deployer.heartbeat()
            deployer.tick()
            start = f'{live_url}/start'
            assert (await api.client.get(live_url, headers=ALICE)).json()['starters'] == []
            for bad in (['a', 'b', 'c', 'd', 'e'], ['a', ' '], ['x' * 121], ['a\nb'], 'a', [1]):
                refused = await api.client.post(start, json={'request_id': 'r-bad', 'starters': bad}, headers=ALICE)
                assert refused.status_code == 422, (bad, refused.text)
            assert (await api.client.post(start, json={'request_id': 'r-x', 'starters': good}, headers=BOB)).status_code == 404
            assert (await api.client.post(start, json={'request_id': 'r-x', 'starters': good})).status_code == 401
            assert len(list((spool / 'requests').glob('gl-*.json'))) == 0, 'a refusal wrote no request'
            saved = await api.client.post(start, json={'request_id': 'r-ok', 'starters': good}, headers=ALICE)
            assert saved.status_code == 200, saved.text
            [pending] = sorted((spool / 'requests').glob('gl-*.json'))
            assert ServeRequest.model_validate(json.loads(pending.read_text())).starters == tuple(good)
            deployer.tick()
            view = (await api.client.get(live_url, headers=ALICE)).json()
            assert (view['status'], view['starters']) == ('live', good)
            written = [yaml.safe_load(item.read_text())['widget']['starters']
                       for item in (path / 'home').glob('ws_*/versions/gl-*/project/deploy/dev.delivery.yaml')
                       if 'starters' in yaml.safe_load(item.read_text())['widget']]
            assert written == [good]

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_visitor_uploads_stay_off_until_the_agents_owner_chooses_and_the_choice_reaches_the_served_widget(
        api_db, tmp_path_factory, monkeypatch):
    """Visitors' documents: a Start without `uploads` leaves them off (the request carries no field, the delivery file no key, so an
    agent that never chose keeps its files and its hash); a choice is said in plain words, refused when it is not one of the three,
    refused for a stranger, written into the agent's delivery file by the deployer, and kept by a later Start that does not name it."""
    path = tmp_path_factory.mktemp('uploads')
    root = api_client(path)
    spool = path / 'spool'
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(spool))

    def widgets():
        return [yaml.safe_load(item.read_text())['widget']
                for item in sorted((path / 'home').glob('ws_*/versions/gl-*/project/deploy/dev.delivery.yaml'),
                                         key=lambda item: item.stat().st_mtime_ns)]

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, owner = await committed(api)
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            live_url = f'/api/workspaces/{wid}/designer/live'
            record_spec_decision(store, wid, owner, ref, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
            assert (await api.client.get(live_url, headers=ALICE)).status_code == 200
            [first] = sorted((spool / 'requests').glob('gl-*.json'))
            assert 'uploads' not in json.loads(first.read_text()), 'an agent that never chose sends no field'
            deploy = json.loads(zipfile.ZipFile(io.BytesIO(first.with_suffix('.zip').read_bytes())).read('deploy/dev.yaml'))
            ui = path / 'ui'
            ui.mkdir()
            (ui / 'index.html').write_text('<html></html>')
            holder = []
            config = DeployerConfig.model_validate(dict(spool=spool, home=path / 'home', image='agentogami:test', env='dev',
                ui_dist=ui, ports=(18470, 18479), project_prefix='aklive', provider_label='offline-smoke',
                providers={name_: {'base_url': 'http://gateway:9000/x'} for name_ in deploy['providers']}))
            http = Http(holder)
            deployer = Deployer(config, docker=Docker(), http=http, port_free=lambda port: True, log=lambda _: None,
                                routes_file=routes_file_of(path))
            holder.append(deployer)
            deployer.heartbeat()
            deployer.tick()
            view = (await api.client.get(live_url, headers=ALICE)).json()
            assert (view['status'], view['uploads'], view['uploads_words']) == ('live', 'off', 'Visitors cannot attach files.')
            assert [widget.get('uploads') for widget in widgets()] == [None], 'the delivery file of an agent that never chose is unchanged'
            start = f'{live_url}/start'
            for bad in ('everyone', True, ['anyone'], 'OFF'):
                refused = await api.client.post(start, json={'request_id': 'u-bad', 'uploads': bad}, headers=ALICE)
                assert refused.status_code == 422, (bad, refused.text)
            assert (await api.client.post(start, json={'request_id': 'u-x', 'uploads': 'anyone'}, headers=BOB)).status_code == 404
            assert (await api.client.post(start, json={'request_id': 'u-x', 'uploads': 'anyone'})).status_code == 401
            assert len(list((spool / 'requests').glob('gl-*.json'))) == 0, 'a refusal wrote no request'
            saved = await api.client.post(start, json={'request_id': 'u-ok', 'uploads': 'anyone'}, headers=ALICE)
            assert saved.status_code == 200, saved.text
            [pending] = sorted((spool / 'requests').glob('gl-*.json'))
            assert ServeRequest.model_validate(json.loads(pending.read_text())).uploads == 'anyone'
            deployer.tick()
            view = (await api.client.get(live_url, headers=ALICE)).json()
            assert (view['status'], view['uploads']) == ('live', 'anyone'), view
            assert view['uploads_words'].startswith('Anyone who uses the chat can attach documents')
            assert widgets()[-1]['uploads'] == 'anyone'
            # a later Start that names only its starters keeps the choice
            again = await api.client.post(start, json={'request_id': 'u-keep', 'starters': ['What do you sell?']}, headers=ALICE)
            assert again.status_code == 200, again.text
            [kept] = sorted((spool / 'requests').glob('gl-*.json'))
            assert ServeRequest.model_validate(json.loads(kept.read_text())).uploads == 'anyone'
            deployer.tick()
            assert (await api.client.get(live_url, headers=ALICE)).json()['uploads'] == 'anyone'
            # an image that does not take files is not live with them: the check after the deploy refuses it
            http.takes_files = False
            older = await api.client.post(start, json={'request_id': 'u-old', 'uploads': 'signed_in'}, headers=ALICE)
            assert older.status_code == 200, older.text
            deployer.tick()
            view = (await api.client.get(live_url, headers=ALICE)).json()
            assert view['status'] == 'failed' and 'does not take the files' in view['reason'], view

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_stop_through_studios_route_asks_the_hosts_before_stop_hook_once_while_the_agent_serves(api_db, tmp_path_factory,
                                                                                                    monkeypatch):
    """Regression (test copy): a host plugin sets `before_stop` on `app.state.golive`, but the Stop route Studio calls
    (`POST /api/workspaces/{ws}/designer/live/stop`) was mounted with a Go live entry of its own that never had the hook, so a
    live turn just before Stop was charged at the next Start or never. Every Go live entry of the app now reads the one hook.
    A hook that fails, or takes longer than the bound, never holds the person's stop."""
    import asyncio
    import agentogami.hosts.golive as golive_module
    path = tmp_path_factory.mktemp('golive-hook')
    root = api_client(path)
    spool = path / 'spool'
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(spool))
    monkeypatch.setattr(golive_module, 'BEFORE_STOP_WAIT_S', 0.2)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, owner = await committed(api)
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            live_url = f'/api/workspaces/{wid}/designer/live'
            record_spec_decision(store, wid, owner, ref, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
            assert (await api.client.get(live_url, headers=ALICE)).json()['status'] == 'waiting'
            [name] = sorted((spool / 'requests').glob('gl-*.json'))
            providers = json.loads(zipfile.ZipFile(io.BytesIO(name.with_suffix('.zip').read_bytes())).read('deploy/dev.yaml'))['providers']
            ui = path / 'ui'
            ui.mkdir()
            (ui / 'index.html').write_text('<html></html>')
            holder = []
            config = DeployerConfig.model_validate(dict(spool=spool, home=path / 'home', image='agentogami:test', env='dev',
                ui_dist=ui, ports=(18470, 18479), project_prefix='aklive', provider_label='offline-smoke',
                providers={item: {'base_url': 'http://gateway:9000/x'} for item in providers}))
            deployer = Deployer(config, docker=Docker(), http=Http(holder), port_free=lambda port: True, log=lambda _: None,
                                routes_file=routes_file_of(path))
            holder.append(deployer)
            deployer.heartbeat()
            deployer.tick()
            assert (await api.client.get(live_url, headers=ALICE)).json()['status'] == 'live'

            asked = []

            async def final_pull(workspace_id):
                # what the plugin's last usage read sees: the agent still serving, no stop request written yet
                asked.append((workspace_id, api.client._transport.app.state.golive.state_of(workspace_id).status,
                              sorted(item.name for item in (spool / 'requests').glob('*.json'))))
                raise RuntimeError('the agent did not answer')
            app = api.client._transport.app
            app.state.golive.before_stop = final_pull      # exactly how a host plugin registers it
            stopped = await api.client.post(f'{live_url}/stop', json={'request_id': 's1'}, headers=ALICE)
            assert stopped.status_code == 200 and stopped.json()['status'] == 'stopping', 'a failing hook never holds the stop'
            assert [item[0] for item in asked] == [wid], 'the route Studio calls asked the hook, once'
            assert asked[0][1] == 'live', 'asked while the agent still serves'
            assert not any('stop' in item for item in asked[0][2]), 'asked before the stop was recorded'
            assert (await api.client.post(f'{live_url}/stop', json={'request_id': 's2'}, headers=ALICE)).status_code == 200
            assert len(asked) == 1, 'a second click with nothing meant to serve asks nothing'
            deployer.tick()

            started = await api.client.post(f'{live_url}/start', json={'request_id': 'g1', 'origins': []}, headers=ALICE)
            assert started.status_code == 200, started.text
            deployer.tick()
            assert (await api.client.get(live_url, headers=ALICE)).json()['status'] == 'live'

            async def hangs(workspace_id):
                asked.append((workspace_id, 'hung', []))
                await asyncio.sleep(30)
            app.state.golive.before_stop = hangs
            slow = await api.client.post(f'{live_url}/stop', json={'request_id': 's3'}, headers=ALICE)
            assert slow.status_code == 200 and slow.json()['status'] == 'stopping', 'a hook past its bound never holds the stop'
            assert len(asked) == 2

    on_the_host(root, scenario())
