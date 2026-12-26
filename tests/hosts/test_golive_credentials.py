"""§8: Go live carries a shop's key pair and a kept query's database login into the served agent's own vault
(design/go-live-d353.md §8.1). Docker and the served agent's HTTP API are stand-ins in the deployer tests; the app's release
runs on the real 04.86 vault (Postgres). The disposable real-Docker run is in the evidence folder.

Attack-asserting: a sealed value opens only for its own request, workspace, export, ref and kind; a request runs once; only
the person releases a value, and only their own; no value reaches a file, a state or a log; a destination outside the
operator's reach list is refused; a failed served test never leaves the new version serving."""
import base64
import hashlib
import json
import os
import stat
import struct
import time

import pytest
import yaml

from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination, SqlSshRoute
from agentogami.contracts import SecretRef
from agentogami.hosts.buildspec_candidate import kept_query_candidate
from agentogami.hosts.golive_credentials import CredentialRefused, needs_of_zip
from agentogami.hosts.golive_seal import SealRefused, Sealer, deployer_key, open_sealed
from agentogami.hosts.golive_spool import request_id_for
from agentogami.hosts.kept_queries import query_source
from tests.hosts.test_golive_deployer import (SPEC, SPEC2, WID, Docker, Crash, compose_of, config_of, enqueue,
                                              export_zip, routes_file_of, stamped, state)
from agentogami.hosts.golive_deployer import Deployer
from test_api import api_db, no_network  # noqa: F401  (the 04.86 tests' fixtures: a migrated schema, no real HTTP)

SHOP = 'https://shop.example-client.test'
WOO_KEY, WOO_SECRET, DB_LOGIN = 'ck_synthetic_key_0353', 'cs_synthetic_secret_0353', '{"user":"ro","password":"pw-synthetic-0353"}'
VALUES = {'woo-key': WOO_KEY, 'woo-secret': WOO_SECRET, 'shop_db': DB_LOGIN}
REACH = [{'host': 'shop.example-client.test', 'network': 'clientnet'}, {'host': 'db.example-client.test', 'network': 'clientnet'}]


def kept(*, client='c1', tenant='acme', subject='owner', ref='shop_db', version='2', host='db.example-client.test',
         ssh=None, name='orders', open_=False):
    binding = SqlBinding(client, tenant, subject, SecretRef(secret=ref), version,
                         SqlDestination(host, 3306, 'wordpress', 'wordpress', 'mysql'), ssh)
    query = NamedQuery(name, 'SELECT tenant_id,total FROM orders WHERE label=%(label)s', {'label': str}, not open_,
                       None if open_ else 'tenant_id', 100, 1000)
    candidate = kept_query_candidate(binding, query)
    return 'agentogami_kept_' + candidate['version'], query_source(candidate), binding


def credentialed_zip(*, shop=True, queries=(), inventory=None, roles=None, shop_file=None):
    """An export of a customer agent with the shop and/or kept queries, as client_export.render_project writes it."""
    extra, modules, listed = {}, [], []
    for module, source, binding in queries:
        extra[f'src/{module}/__init__.py'] = source
        modules.append(module)
        listed.append({'module': module, 'name': 'orders', 'client_id': binding.client_id,
                       'tenant_id': binding.tenant_id, 'subject_id': binding.subject_id})
    capabilities = {'retrieval': {'index': 'client-knowledge'}}
    if shop:
        capabilities['woocommerce'] = {'idempotency_window_s': 60.0}
        for env in ('dev', 'prod'):
            extra[f'deploy/{env}.woocommerce.yaml'] = json.dumps(shop_file or {
                'shop': SHOP, 'key': 'woo-key', 'secret': 'woo-secret', 'customer_facing': True})
    data = export_zip(capabilities=capabilities, extra=extra, inventory={
        'woocommerce': {'shop': SHOP, 'credential_refs': ['woo-key', 'woo-secret']} if shop else None,
        'queries': listed, **(inventory or {})})
    if modules:          # agent.yaml names the kept modules (export_zip writes no tools)
        import io
        import zipfile
        source = zipfile.ZipFile(io.BytesIO(data))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            for info in source.infolist():
                body = source.read(info)
                if info.filename == 'agent.yaml':
                    agent = json.loads(body)
                    agent['tools'] = {'modules': modules}
                    if roles is not None:
                        agent['policy'] = {'roles': roles}
                    body = json.dumps(agent).encode()
                archive.writestr(info.filename, body)
        data = buffer.getvalue()
    return data


class Vault:
    """The served agent's credential API (credential_routes.py) and the read-back pages, as the deployer reaches them."""

    def __init__(self, deployer_ref, *, rows=None, test=None):
        self.deployer, self.rows, self.test = deployer_ref, dict(rows or {}), dict(test or {})
        self.calls, self.bodies = [], []

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        self.calls.append((method, url.split('127.0.0.1:', 1)[-1]))
        path = '/' + url.split('/', 3)[3]
        if path.startswith('/api/credentials'):
            token = (headers or {}).get('Authorization', '')
            staff = next(self.deployer[0].config.home.glob('ws_*/secrets/staff_token')).read_text().strip()
            if token != 'Bearer ' + staff:
                return 401, None
        if path == '/api/credentials' and method == 'GET':
            return 200, {'credentials': [dict(row, ref=ref) for ref, row in self.rows.items()]}
        if path.startswith('/api/credentials/') and method == 'PUT':
            ref = path.rsplit('/', 1)[1]
            self.bodies.append((ref, dict(body)))
            held = self.rows.get(ref)
            if body['expected_revision'] != (None if held is None else held['revision']):
                return 409, None
            self.rows[ref] = {'kind': body['kind'], 'destination': body['destination'],
                              'revision': 0 if held is None else held['revision'] + 1, 'value': body['value']}
            return 204, None
        if '/test' in path and method == 'POST':
            ref = path.split('/')[3]
            return 200, self.test.get(ref, {'ok': True, 'error': None})
        if path == '/api/healthz':
            return 200, {'status': 'ok'}
        if path == '/chat':
            return 200, '<!doctype html><html><body>chat</body></html>'
        if path == '/widget/v1/config':
            agent = json.loads(next(self.deployer[0].config.home.glob('ws_*/agent.json')).read_text())
            return 200, {'public_key': agent['public_key']}
        return 404, None


def deployer_with(tmp_path, *, docker=None, vault=None, reach=REACH, logs=None, **over):
    holder = []
    deployer = Deployer(config_of(tmp_path, reach=reach, **over), docker=docker or Docker(), port_free=lambda port: True, memory_available=lambda: None,
                        http=vault or Vault(holder), log=(logs.append if logs is not None else (lambda line: None)),
                        routes_file=routes_file_of(tmp_path))
    if vault is not None:
        vault.deployer = holder
    holder.append(deployer)
    deployer.heartbeat()
    return deployer


def seal_for(deployer, rid, data, *, wid=WID, values=VALUES, sha=None, binding_rid=None, binding_wid=None,
             kinds=None):
    """What the app writes beside a request (golive.GoLive._seal): each needed value sealed to the deployer."""
    key = deployer_key(deployer.config.spool / 'state')
    sha = sha or hashlib.sha256(data).hexdigest()
    sealer = Sealer(key, request_id=binding_rid or rid, workspace_id=binding_wid or wid, export_sha256=sha)
    for need in needs_of_zip(data):
        sealer.add(need.ref, (kinds or {}).get(need.ref, need.kind), values[need.ref])
    (deployer.config.spool / 'requests' / f'{rid}.secrets').write_bytes(sealer.dump())


def serve(deployer, data, *, event='e1', order=1, spec=SPEC, seal=True, **seal_options):
    rid = request_id_for(WID, event)
    data = stamped(data, spec)           # the export names the build the request is for (B3-08); its sha256 is what is sealed
    if seal:
        seal_for(deployer, rid, data, **seal_options)
    enqueue(deployer, data=data, event=event, order=order, spec=spec)
    return rid


QUERY = kept()


def test_a_shop_and_query_agent_goes_live_with_its_credentials_in_its_own_vault(tmp_path):
    docker = Docker()
    deployer = deployer_with(tmp_path, docker=docker)
    rid = serve(deployer, credentialed_zip(queries=[QUERY]))
    deployer.tick()
    live = state(deployer)
    assert live.status == 'live', live.reason
    vault = deployer.http
    assert {ref: (row['kind'], row['revision'], row['value']) for ref, row in vault.rows.items()} == {
        'woo-key': ('http', 0, WOO_KEY), 'woo-secret': ('http', 0, WOO_SECRET), 'shop_db': ('mysql', 2, DB_LOGIN)}
    assert vault.rows['shop_db']['destination'] == {'host': 'db.example-client.test', 'port': 3306, 'database': 'wordpress',
                                                    'schema': 'wordpress', 'driver': 'mysql'}
    assert [ref for ref, _ in vault.bodies].count('shop_db') == 3, 'a kept query pins revision 2: three writes reach it'
    tested = [path for method, path in vault.calls if method == 'POST']
    assert [path.split('/')[3] for path in tested] == ['shop_db', 'woo-key'], 'each login and the shop key pair are tested'
    assert 'credentials stored and tested: shop_db, woo-key, woo-secret' in live.receipt['checks']
    assert not any(call[:1] == ['compose'] and 'restart' in call for call in docker.calls), 'a first store needs no restart'
    # the served identity is the kept query's approving owner (C8); the shop file names it; shop scopes are granted
    home = deployer.config.home / WID
    env = dict(line.split('=', 1) for line in (home / 'app.env').read_text().splitlines())
    assert env['AGENTOGAMI_CLIENT_ID'] == 'c1'
    project = home / 'versions' / rid / 'project'
    deploy = yaml.safe_load((project / 'deploy' / 'dev.yaml').read_text())
    [token] = deploy['identity']['tokens']
    assert (token['account'], token['user']) == ('acme', 'owner') and 'woocommerce.write' in token['scopes']
    woo = yaml.safe_load((project / 'deploy' / 'dev.woocommerce.yaml').read_text())
    assert (woo['account'], woo['user'], woo['key'], woo['shop']) == ('acme', 'owner', 'woo-key', SHOP)
    widget = yaml.safe_load((project / 'deploy' / 'dev.delivery.yaml').read_text())['widget']
    assert widget['account'] == 'acme' and 'woocommerce.read' in widget['scopes']
    knowledge = next(call for call in docker.calls if 'knowledge' in call)
    assert knowledge[knowledge.index('--tenant') + 1] == 'acme'
    compose = compose_of(deployer, rid)
    assert compose['networks']['reach1'] == {'external': True, 'name': 'clientnet'}
    assert 'reach1' in compose['services']['aklive-aaaaaaaaaaaa-app']['networks']
    assert compose['services']['migrate']['networks'] == ['backend'], 'a reach network is the app\'s only (P27)'
    for service in compose['services'].values():          # a valid Compose file: every dependency is a service of it
        assert set(service.get('depends_on') or {}) <= set(compose['services'])
    # the sealed file ends with its request (C4)
    assert not list((deployer.config.spool / 'requests').rglob('*.secrets'))


def test_no_value_reaches_a_file_or_a_log(tmp_path):
    logs = []
    deployer = deployer_with(tmp_path, logs=logs, docker=Docker(fail={'knowledge': 1}))
    serve(deployer, credentialed_zip(queries=[QUERY]))     # a failure path too: the refusal and the revert
    deployer.tick()
    assert state(deployer).status == 'failed'
    deployer.docker.fail = {}
    serve(deployer, credentialed_zip(queries=[QUERY]), event='e2', order=2, spec=SPEC2)
    deployer.tick()
    assert state(deployer).status == 'live'
    for path in [*tmp_path.rglob('*')]:
        if path.is_file():
            text = path.read_bytes()
            for value in VALUES.values():
                assert value.encode() not in text, f'{value[:6]}... reached {path.relative_to(tmp_path)}'
    for line in logs + [json.dumps(state(deployer).dump())]:
        assert not any(value in line for value in VALUES.values())


@pytest.mark.parametrize('field', ['request_id', 'workspace_id', 'export_sha256', 'ref', 'kind', 'deployer'])
def test_a_sealed_blob_opens_only_for_its_own_binding(tmp_path, field):
    deployer = deployer_with(tmp_path)
    key = deployer_key(deployer.config.spool / 'state')
    binding = dict(request_id='gl-' + 'a' * 32, workspace_id=WID, export_sha256='e' * 64)
    sealer = Sealer(key, **binding)
    sealer.add('woo-key', 'http', WOO_KEY)
    raw = sealer.dump()
    assert WOO_KEY.encode() not in raw
    own = deployer._credential_key
    assert open_sealed(raw, own, **binding, expected={'woo-key': 'http'}) == {'woo-key': WOO_KEY}
    expected = {'woo-key': 'http'}
    if field == 'ref':
        doc = json.loads(raw)
        doc['entries'][0]['ref'] = 'woo-secret'
        raw, expected = json.dumps(doc).encode(), {'woo-secret': 'http'}
    elif field == 'kind':
        expected = {'woo-key': 'mysql'}
    elif field == 'deployer':
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        own = X25519PrivateKey.generate()
    else:
        binding[field] = {'request_id': 'gl-' + 'b' * 32, 'workspace_id': 'ws_' + 'b' * 12,
                          'export_sha256': 'f' * 64}[field]
    with pytest.raises(SealRefused):
        open_sealed(raw, own, **binding, expected=expected)


def test_a_blob_copied_to_another_request_is_refused(tmp_path):
    deployer = deployer_with(tmp_path)
    first = serve(deployer, credentialed_zip(queries=[QUERY]))
    deployer.tick()
    assert state(deployer).status == 'live'
    writes = len(deployer.http.bodies)
    data = stamped(credentialed_zip(queries=[QUERY]), SPEC2)
    second = request_id_for(WID, 'e2')
    seal_for(deployer, second, data, binding_rid=first)       # a copy of the first request's sealed values
    enqueue(deployer, data=data, event='e2', order=2, spec=SPEC2)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'do not open for it' in failed.reason
    assert failed.serving == SPEC and failed.serving_request_id == first, 'the version that serves keeps serving'
    assert len(deployer.http.bodies) == writes, 'nothing was stored for the replayed blob'
    assert not (deployer.config.spool / 'requests' / f'{second}.secrets').exists()


@pytest.mark.parametrize('other', ['workspace', 'export'])
def test_a_blob_for_another_workspace_or_export_is_refused(tmp_path, other):
    deployer = deployer_with(tmp_path)
    data = credentialed_zip(queries=[QUERY])
    serve(deployer, data, **({'binding_wid': 'ws_' + 'b' * 12} if other == 'workspace' else {'sha': 'f' * 64}))
    deployer.tick()
    assert state(deployer).status == 'failed' and 'do not open for it' in state(deployer).reason
    assert not deployer.http.bodies and not deployer.docker.compose_files('up')


def test_a_finished_request_never_runs_again(tmp_path):
    deployer = deployer_with(tmp_path)
    data = credentialed_zip()
    rid = serve(deployer, data)
    deployer.tick()
    assert state(deployer).status == 'live'
    requests = deployer.config.spool / 'requests'
    calls = len(deployer.docker.calls)
    # the same request comes back (its files copied into the queue again): it is retired unread
    for suffix in ('.json', '.zip'):
        (requests / f'{rid}{suffix}').write_bytes((requests / 'done' / f'{rid}{suffix}').read_bytes())
    seal_for(deployer, rid, data)
    assert deployer.tick() == []
    assert len(deployer.docker.calls) == calls and not (requests / f'{rid}.secrets').exists()
    # and so is the last request of the workspace even before it was moved to done/ (a crash right after its final state)
    (requests / 'done' / f'{rid}.json').rename(requests / f'{rid}.json')
    (requests / 'done' / f'{rid}.zip').rename(requests / f'{rid}.zip')
    assert deployer.tick() == [] and len(deployer.docker.calls) == calls


def test_a_crash_after_storing_is_repaired_by_the_replay(tmp_path):
    vault = Vault(None)
    deployer = deployer_with(tmp_path, docker=Docker(crash='knowledge'), vault=vault)
    data = credentialed_zip(queries=[QUERY])
    rid = serve(deployer, data)
    with pytest.raises(Crash):
        deployer.tick()
    assert (deployer.config.spool / 'requests' / f'{rid}.secrets').exists(), 'kept for the replay of the same request'
    assert vault.rows['woo-key']['revision'] == 0 and vault.rows['shop_db']['revision'] == 2
    again = deployer_with(tmp_path, vault=vault)
    assert again.tick() == [rid]
    live = state(again)
    assert live.status == 'live' and live.request_id == rid
    assert vault.rows['woo-key']['revision'] == 1, 'the shop value is stored again'
    assert vault.rows['shop_db']['revision'] == 2, 'a login already at its pin is not written again'
    assert any(call[:1] == ['compose'] and 'restart' in call for call in again.docker.calls), \
        'the app restarts so its shop host pins the new revision'


def test_a_new_go_live_rotates_the_shop_value_and_restarts_the_app(tmp_path):
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault)
    serve(deployer, credentialed_zip())
    deployer.tick()
    rotated = {**VALUES, 'woo-secret': 'cs_rotated_secret_0353'}
    serve(deployer, credentialed_zip(), event='e2', order=2, spec=SPEC2, values=rotated)
    deployer.tick()
    assert state(deployer).status == 'live'
    assert (vault.rows['woo-secret']['revision'], vault.rows['woo-secret']['value']) == (1, 'cs_rotated_secret_0353')
    steps = [deployer.docker.step(call) for call in deployer.docker.calls]
    assert steps.count('restart') == 1
    restart = steps.index('restart')
    post = [index for index, (method, _) in enumerate(vault.calls) if method == 'POST']
    assert restart > steps.index('up') and post, 'stored, restarted, then tested'


def test_a_destination_outside_the_reach_list_is_refused(tmp_path):
    deployer = deployer_with(tmp_path, reach=[REACH[0]])            # the shop only, not the database
    serve(deployer, credentialed_zip(queries=[QUERY]))
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'db.example-client.test' in failed.reason and 'reach' in failed.reason
    assert not deployer.http.bodies and not deployer.docker.compose_files('up')
    assert not list((deployer.config.spool / 'requests').glob('*.secrets'))


def test_a_failed_served_test_brings_the_previous_version_back(tmp_path):
    vault = Vault(None, test={'shop_db': {'ok': False, 'error': 'credential_not_readonly'}})
    docker = Docker()
    deployer = deployer_with(tmp_path, docker=docker, vault=vault)
    first = request_id_for(WID, 'e1')
    enqueue(deployer, data=export_zip(), event='e1')                # a docs-only version serves first
    deployer.tick()
    assert state(deployer).status == 'live'
    serve(deployer, credentialed_zip(queries=[QUERY]), event='e2', order=2, spec=SPEC2)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'did not pass its test on the served agent (credential_not_readonly)' in failed.reason
    assert failed.serving == SPEC and failed.serving_request_id == first
    assert docker.compose_files('up')[-1].endswith(f'/versions/{first}/compose.yaml')


def test_a_served_login_newer_than_the_pin_is_refused(tmp_path):
    vault = Vault(None, rows={'shop_db': {'kind': 'mysql', 'revision': 5, 'destination': None, 'value': 'x'}})
    deployer = deployer_with(tmp_path, vault=vault)
    serve(deployer, credentialed_zip(shop=False, queries=[QUERY]))
    deployer.tick()
    assert state(deployer).status == 'failed' and 'newer database login shop_db' in state(deployer).reason


def test_missing_or_foreign_sealed_values_are_refused_by_name(tmp_path):
    deployer = deployer_with(tmp_path)
    serve(deployer, credentialed_zip(), seal=False)
    deployer.tick()
    assert state(deployer).status == 'failed' and 'did not arrive' in state(deployer).reason
    (tmp_path / 'other').mkdir()
    other = deployer_with(tmp_path / 'other')
    data = stamped(credentialed_zip(), SPEC2)
    rid = request_id_for(WID, 'e2')
    seal_for(other, rid, data)                                       # sealed to another deployer's key
    (deployer.config.spool / 'requests' / f'{rid}.secrets').write_bytes(
        (other.config.spool / 'requests' / f'{rid}.secrets').read_bytes())
    enqueue(deployer, data=data, event='e2', order=2, spec=SPEC2)
    deployer.tick()
    assert state(deployer).status == 'failed' and 'do not open' in state(deployer).reason


def _route():
    raw = b'ssh-ed25519'
    blob = struct.pack('>I', len(raw)) + raw + struct.pack('>I', 32) + b'k' * 32
    return SqlSshRoute(SecretRef(secret='bastion'), '0', 'bastion.example-client.test', 22,
                       'ssh-ed25519 ' + base64.b64encode(blob).decode(), '11.79.0.5')


@pytest.mark.parametrize('data, reason', [
    (lambda: credentialed_zip(shop=False, queries=[kept(ssh=_route())]), 'SSH route'),
    (lambda: credentialed_zip(queries=[kept(ref='woo-key')]), 'named for two different uses'),
    (lambda: credentialed_zip(shop=False, queries=[kept(), kept(ref='other_db', subject='someone', name='other')]),
     'approved by different people'),
    (lambda: credentialed_zip(inventory={'woocommerce': None}), 'disagree about its connections'),
    (lambda: credentialed_zip(shop_file={'shop': SHOP, 'key': 'woo-key', 'secret': 'woo-secret', 'account': 'x',
                                         'user': 'y'}), 'names more than the shop'),
    (lambda: export_zip(deploy_extra={'mcp': {'crm': {'url': 'https://crm.example'}}}), 'MCP connector'),
])
def test_what_go_live_cannot_carry_is_refused_by_name(tmp_path, data, reason):
    deployer = deployer_with(tmp_path)
    enqueue(deployer, data=data())
    deployer.tick()
    assert state(deployer).status == 'failed' and reason in state(deployer).reason
    assert not deployer.docker.compose_files('up')


def test_orphan_sealed_files_are_swept_and_the_key_stays_home(tmp_path):
    deployer = deployer_with(tmp_path)
    requests = deployer.config.spool / 'requests'
    fresh, stale = requests / ('gl-' + '1' * 32 + '.secrets'), requests / ('gl-' + '2' * 32 + '.secrets')
    fresh.write_text('{}')
    stale.write_text('{}')
    os.utime(stale, (time.time() - 3600, time.time() - 3600))
    deployer.tick()
    assert fresh.exists() and not stale.exists(), 'a request being written keeps its file; an orphan goes'
    key = deployer.config.home / '.credential_key'
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and key.stat().st_size == 32
    beat = json.loads((deployer.config.spool / 'state' / 'deployer.json').read_text())
    assert deployer_key(deployer.config.spool / 'state') == beat['credential_key']
    assert key.read_bytes() not in b''.join(p.read_bytes() for p in deployer.config.spool.rglob('*') if p.is_file())


def test_the_app_and_the_deployer_read_the_same_needs(tmp_path):
    data = credentialed_zip(queries=[QUERY])
    from_zip = needs_of_zip(data)
    assert [(n.ref, n.kind, n.purpose, n.host, n.revision, n.owner) for n in from_zip] == [
        ('shop_db', 'mysql', 'query', 'db.example-client.test', 2, ('c1', 'acme', 'owner')),
        ('woo-key', 'http', 'shop', 'shop.example-client.test', None, None),
        ('woo-secret', 'http', 'shop', 'shop.example-client.test', None, None)]
    from agentogami.hosts.golive_deployer import _needs, unpack
    archive = tmp_path / 'x.zip'
    archive.write_bytes(data)
    unpack(archive, tmp_path / 'project')
    assert _needs(tmp_path / 'project') == from_zip
    module, source, binding = QUERY
    altered = credentialed_zip(queries=[(module, source.replace('SELECT tenant_id,total', 'SELECT tenant_id,price'),
                                         binding)])
    with pytest.raises(CredentialRefused, match='not its approved source'):
        needs_of_zip(altered)


# ---- the app's release, on the real 04.86 vault (Postgres) ----------------------------------------------------------


@pytest.fixture
def platform(api_db, tmp_path):
    """The 04.86 test deployment; bob (t1/u2) may hold credentials too, so one of his can be named."""
    from test_sealed_credentials import credential_root
    from wiring_harness import edit_yaml
    root = credential_root(tmp_path)

    def bob(deploy):
        for token in deploy['identity']['tokens']:
            if token['user'] == 'u2':
                token['scopes'].append('credentials.write')
    edit_yaml(root / 'deploy/dev.yaml', bob)
    return root


def _app_run(api_db, tmp_path, root, body):
    from test_api import on_the_host
    from test_sealed_credentials import credential_api

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
            return await body(client, service, actor, host)
    return on_the_host(root, scenario())


def _golive(tmp_path, service, actor, data):
    from agentogami.hosts.golive import GoLive
    from agentogami.hosts.product import ProductServices
    from tests.hosts.test_golive import Exporter
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(actor)
    golive = GoLive(None, products, service._authority, tmp_path / 'spool', exporter=Exporter(data), credentials=service)
    golive._committed = lambda who, workspace: (SPEC, 'customer')
    return golive, products, wid


def _click(products, actor, wid):
    from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
    store = products.owned(actor, wid)
    return record_spec_decision(store, wid, actor, SPEC, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)


def _destination(query):
    from dataclasses import asdict
    return asdict(query[2].destination)


async def _put(client, ref, value, kind='http', destination=None, revision=None, who=None):
    from test_api import ALICE
    response = await client.put(f'/api/credentials/{ref}', headers=who or ALICE,
                                json={'value': value, 'kind': kind, 'expected_revision': revision, 'destination': destination})
    assert response.status_code == 204, response.text


@pytest.mark.postgres
def test_go_live_seals_the_persons_own_values_and_the_spool_holds_ciphertext_only(api_db, tmp_path, platform, caplog):
    import logging

    async def body(client, service, actor, host):
        caplog.set_level(logging.DEBUG)
        query = kept(client=host.settings.client_id, tenant='t1', subject='u1', version='0')
        data = credentialed_zip(queries=[query])
        await _put(client, 'woo-key', WOO_KEY)
        await _put(client, 'woo-secret', WOO_SECRET)
        await _put(client, 'shop_db', DB_LOGIN, kind='mysql', destination=_destination(query))
        deployer = deployer_with(tmp_path)
        golive, products, wid = _golive(tmp_path, service, actor, data)
        event = _click(products, actor, wid)['event_id']
        await golive.view(actor, wid)
        rid = request_id_for(wid, event)
        requests = tmp_path / 'spool' / 'requests'
        sealed = requests / f'{rid}.secrets'
        assert sealed.exists() and (requests / f'{rid}.json').exists()
        assert stat.S_IMODE(sealed.stat().st_mode) == 0o600
        for path in requests.rglob('*'):
            if path.is_file():
                assert not any(value.encode() in path.read_bytes() for value in VALUES.values()), path.name
        opened = open_sealed(sealed.read_bytes(), deployer._credential_key, request_id=rid, workspace_id=wid,
                             export_sha256=hashlib.sha256(data).hexdigest(),
                             expected={'woo-key': 'http', 'woo-secret': 'http', 'shop_db': 'mysql'})
        assert opened == VALUES
        assert not any(value in caplog.text for value in VALUES.values())
    _app_run(api_db, tmp_path, platform, body)


@pytest.mark.postgres
def test_only_the_person_releases_a_credential(api_db, tmp_path, platform):
    from starlette.exceptions import HTTPException
    from agentogami.contracts import PrincipalKind
    from agentogami.hosts.golive_credentials import seal_credentials

    async def body(client, service, actor, host):
        await _put(client, 'woo-key', WOO_KEY)
        await _put(client, 'woo-secret', WOO_SECRET)
        data = credentialed_zip()
        deployer_with(tmp_path)
        golive, products, wid = _golive(tmp_path, service, actor, data)
        _click(products, actor, wid)
        for kind in (PrincipalKind.SERVICE, PrincipalKind.TRIGGER):     # a scheduled trigger or a service, never a person
            robot = actor.model_copy(update={'kind': kind})
            with pytest.raises(HTTPException) as refused:
                await golive.view(robot, wid)
            assert refused.value.status_code == 403
            assert not list((tmp_path / 'spool' / 'requests').glob('gl-*')), 'nothing is written for a trigger'
            sealer = Sealer(deployer_key(tmp_path / 'spool' / 'state'), request_id='gl-' + 'a' * 32, workspace_id=wid,
                            export_sha256='e' * 64)
            with pytest.raises(CredentialRefused, match='Only the person'):
                await seal_credentials(service, robot, needs_of_zip(data), sealer)
    _app_run(api_db, tmp_path, platform, body)


@pytest.mark.postgres
@pytest.mark.parametrize('case, reason', [
    ('missing', 'is not entered in Studio yet'),
    ('foreign', 'belongs to another person'),
    ('rotated', 'changed after this version was built'),
])
def test_a_credential_that_cannot_travel_is_refused_by_name(api_db, tmp_path, platform, case, reason):
    from test_api import BOB

    async def body(client, service, actor, host):
        query = kept(client=host.settings.client_id, tenant='t1', subject='u1', version='0')
        destination = _destination(query)
        if case == 'rotated':
            await _put(client, 'shop_db', DB_LOGIN, kind='mysql', destination=destination)
            await _put(client, 'shop_db', DB_LOGIN, kind='mysql', destination=destination, revision=0)   # now revision 1
            data = credentialed_zip(shop=False, queries=[query])
        else:
            if case == 'foreign':
                await _put(client, 'woo-key', WOO_KEY, who=BOB)
            data = credentialed_zip()
        deployer_with(tmp_path)
        golive, products, wid = _golive(tmp_path, service, actor, data)
        event = _click(products, actor, wid)['event_id']
        view = await golive.view(actor, wid)
        rid = request_id_for(wid, event)
        requests = tmp_path / 'spool' / 'requests'
        assert view.status == 'failed' and reason in view.reason, view.reason
        assert not (requests / f'{rid}.json').exists() and not (requests / f'{rid}.secrets').exists()
    _app_run(api_db, tmp_path, platform, body)


def test_a_served_kept_query_host_needs_no_product_layer(tmp_path):
    """A delivered agent's client root is its export, not the brain: the kept-query host must import without `brain`
    (found by the real-Docker e2e: the served agent crashed at start with `No module named 'brain'`)."""
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    code = ('import sys; import agentogami.hosts.kept_query_reads, agentogami.hosts.credentials, agentogami.hosts.sql_tools; '
            'assert "brain" not in sys.modules, sorted(m for m in sys.modules if m.startswith("brain"))')
    done = subprocess.run([sys.executable, '-B', '-c', code], cwd=tmp_path, capture_output=True, text=True, timeout=120,
                          env={'PATH': os.environ.get('PATH', ''), 'PYTHONPATH': str(root), 'HOME': str(tmp_path)})
    assert done.returncode == 0, done.stderr[-2000:]


@pytest.mark.parametrize('change', ['none', 'unselected', 'file', 'record_source', 'record_declaration', 'link'])
def test_the_served_kept_query_host_still_refuses_an_unapproved_source(tmp_path, change):
    """The brain-free re-check (kept_query_reads.verify_kept_sources) keeps hosts/kept_queries.verify_kept_sources' rule:
    selected, canonical, and the file at the client root is exactly that approved source (read inertly, no link)."""
    from agentogami.adapters.sql.kept import _source_read
    from agentogami.hosts.kept_query_reads import verify_kept_sources
    module, source, _ = QUERY
    other_module, other_source, _ = kept(name='other')
    candidate = kept_query_candidate(*_source_read(module, source).fn._agentogami_kept_query)
    record = {**candidate, 'registered_version': 1, 'module': module, 'source': source}
    package = tmp_path / 'src' / module
    package.mkdir(parents=True)
    modules = (module,)
    if change == 'file':
        (package / '__init__.py').write_text(other_source)
    elif change == 'link':
        (tmp_path / 'elsewhere.py').write_text(source)
        (package / '__init__.py').symlink_to(tmp_path / 'elsewhere.py')
    else:
        (package / '__init__.py').write_text(source)
    if change == 'unselected':
        modules = (other_module,)
    elif change == 'record_source':
        record = {**record, 'source': other_source}
    elif change == 'record_declaration':
        record = {**record, 'declaration': kept_query_candidate(*_source_read(other_module, other_source)
                                                                 .fn._agentogami_kept_query)['declaration']}
    if change == 'none':
        verify_kept_sources((record,), modules, client_root=tmp_path)
        return
    with pytest.raises((ValueError, OSError)):
        verify_kept_sources((record,), modules, client_root=tmp_path)


def test_a_login_that_an_open_query_reads_is_marked_so_in_its_need():
    """A query with no tenant filter reads the whole database, so the need says so; two queries on one login make it
    open if either is, and a login of tenant-filtered queries only is not."""
    plain, open_ = kept(version='0'), kept(version='0', open_=True, name='whole')
    assert [need.open_query for need in needs_of_zip(credentialed_zip(shop=False, queries=[plain]))] == [False]
    assert [need.open_query for need in needs_of_zip(credentialed_zip(shop=False, queries=[open_]))] == [True]
    for pair in ([plain, open_], [open_, plain]):
        assert [need.open_query for need in needs_of_zip(credentialed_zip(shop=False, queries=pair))] == [True]


@pytest.mark.postgres
def test_go_live_rereads_the_owners_mark_for_a_login_an_open_query_reads(api_db, tmp_path, platform):
    """The mark was the owner's word at the build; Go live is the second time the login leaves their vault, so it asks again."""
    from agentogami.hosts.golive_credentials import seal_credentials

    async def body(client, service, actor, host):
        query = kept(client=host.settings.client_id, tenant='t1', subject='u1', version='0', open_=True)
        data = credentialed_zip(shop=False, queries=[query])
        await _put(client, 'shop_db', DB_LOGIN, kind='mysql', destination=_destination(query))
        deployer_with(tmp_path)                      # the deployer's key, which the app seals to

        def sealer():
            return Sealer(deployer_key(tmp_path / 'spool' / 'state'), request_id='gl-' + 'a' * 32, workspace_id=WID,
                          export_sha256='e' * 64)

        async def mark(value, seen):
            from test_api import ALICE
            response = await client.post('/api/credentials/shop_db/dedicated', headers=ALICE,
                                         json={'dedicated': value, 'expected_revision': 0, 'expected_mark': seen})
            assert response.status_code == 204, response.text
        with pytest.raises(CredentialRefused, match='no longer marked as belonging only to this client'):
            await seal_credentials(service, actor, needs_of_zip(data), sealer())          # never marked
        await mark(True, 0)
        await seal_credentials(service, actor, needs_of_zip(data), sealer())              # marked: released
        await mark(False, 1)
        with pytest.raises(CredentialRefused, match='tick the box on its card again'):
            await seal_credentials(service, actor, needs_of_zip(data), sealer())          # unmarked after the build
        tenant = credentialed_zip(shop=False, queries=[kept(client=host.settings.client_id, tenant='t1', subject='u1', version='0')])
        await seal_credentials(service, actor, needs_of_zip(tenant), sealer())            # a tenant-filtered query never needed it
    _app_run(api_db, tmp_path, platform, body)


# P111: the app and the deployer run as different users ------------------------------------------------------------
def _hand_over(tmp_path, beat, monkeypatch, *, fchown=None):
    """The app's `_write` of a sealed request with the deployer's heartbeat `beat` in `state/`; the app's user is the test's own."""
    from agentogami.hosts.golive import GoLive
    from agentogami.hosts.golive_spool import ServeRequest
    state = tmp_path / 'spool' / 'state'
    state.mkdir(parents=True)
    (state / 'deployer.json').write_text(json.dumps(beat))
    if fchown is not None:
        monkeypatch.setattr(os, 'fchown', fchown)
    golive = GoLive.__new__(GoLive)
    golive.root = tmp_path / 'spool'
    rid = request_id_for(WID, 'ev1')
    request = ServeRequest(request_id=rid, kind='serve', reason='go_live', workspace_id=WID, spec_ref=SPEC, order=1,
                           audience='customer', export_sha256='a' * 64, requested_at='2026-10-21T00:00:00Z')
    golive._write(rid, request, b'zip', None, b'sealed-bytes')
    return rid, golive.root / 'requests'


def test_p111_a_deployer_of_another_user_reads_the_sealed_file_through_its_group_and_nobody_else_does(tmp_path, monkeypatch):
    """G2 run 8: the app (uid 10001) wrote `<id>.secrets` 0600, the deployer (the operator, uid 1000) could not open it, and Go live
    failed for every agent with credentials ("could not be read; press Start"). The heartbeat now names the deployer's user and
    primary group; for another user the file is 0640 in that group (the group the app's container carries as `group_add`)."""
    chowned = []
    rid, requests = _hand_over(tmp_path, {'uid': os.geteuid() + 1, 'gid': 4242}, monkeypatch,
                               fchown=lambda fd, uid, gid: chowned.append((uid, gid)))
    sealed = requests / f'{rid}.secrets'
    assert chowned == [(-1, 4242)], 'the group is the deployer\'s primary group'
    assert stat.S_IMODE(sealed.stat().st_mode) == 0o640, 'the group reads it; other users never'
    assert (requests / f'{rid}.json').exists() and sealed.read_bytes() == b'sealed-bytes'


def test_p111_the_same_user_keeps_0600_and_an_old_deployer_without_an_identity_too(tmp_path, monkeypatch):
    for index, beat in enumerate(({'uid': os.geteuid(), 'gid': os.getgid()}, {}, {'uid': 'x', 'gid': 5})):
        rid, requests = _hand_over(tmp_path / str(index), beat, monkeypatch, fchown=lambda *args: pytest.fail('no group change'))
        assert stat.S_IMODE((requests / f'{rid}.secrets').stat().st_mode) == 0o600


def test_p111_an_app_outside_the_deployers_group_refuses_by_name_and_writes_no_credentials(tmp_path, monkeypatch):
    def refused(fd, uid, gid):
        raise PermissionError(1, 'Operation not permitted')
    rid, requests = _hand_over(tmp_path, {'uid': os.geteuid() + 1, 'gid': 4242}, monkeypatch, fchown=refused)
    assert not (requests / f'{rid}.secrets').exists() and not (requests / f'{rid}.json').exists() and not (requests / f'{rid}.zip').exists()
    assert not list(requests.glob('.*.tmp')), 'no temp file is left'
    reason = json.loads((requests / f'refused-{rid}.json').read_text())['reason']
    assert 'group_add' in reason and 'press Start' in reason


def test_p111_the_deployers_heartbeat_names_its_user_and_primary_group(tmp_path):
    deployer = deployer_with(tmp_path)
    beat = json.loads((tmp_path / 'spool' / 'state' / 'deployer.json').read_text())
    assert beat['uid'] == os.getuid() and beat['gid'] == deployer._result_group


def test_p111_a_nonsense_group_in_the_heartbeat_is_refused_by_name_and_writes_nothing(tmp_path, monkeypatch):
    """Round-17 review: the gid comes from a file the deployer writes; a negative or absurd one is a named refusal, never a chown."""
    for index, gid in enumerate((-1, 2 ** 40, 2 ** 32 - 1)):
        rid, requests = _hand_over(tmp_path / str(index), {'uid': os.geteuid() + 1, 'gid': gid}, monkeypatch,
                                   fchown=lambda *args: pytest.fail('no chown for a nonsense group'))
        assert not (requests / f'{rid}.secrets').exists() and not (requests / f'{rid}.json').exists()
        reason = json.loads((requests / f'refused-{rid}.json').read_text())['reason']
        assert 'group this server cannot use' in reason and 'group_add' not in reason


def test_p111_a_folder_that_cannot_be_written_is_not_blamed_on_the_group(tmp_path, monkeypatch):
    """A PermissionError from the temp file (the requests folder) used to be reported as 'not in the deployer's group'."""
    import tempfile

    real = tempfile.mkstemp

    def denied(*args, **kwargs):
        if kwargs.get('prefix') == f".{request_id_for(WID, 'ev1')}_":      # the sealed file's temp only; the refusal marker is written
            raise PermissionError(13, 'Permission denied')
        return real(*args, **kwargs)
    monkeypatch.setattr(tempfile, 'mkstemp', denied)
    rid, requests = _hand_over(tmp_path, {'uid': os.geteuid() + 1, 'gid': 4242}, monkeypatch, fchown=lambda *args: None)
    reason = json.loads((requests / f'refused-{rid}.json').read_text())['reason']
    assert 'could not write' in reason and 'requests folder' in reason and 'group_add' not in reason


# W7a (B1-02): a connector recipe goes live as a kept query does --------------------------------------------
API_KEY = 'synthetic-connector-key-w7a'


def connector(*, client='c1', tenant='acme', subject='owner', host='api.example-client.test'):
    from agentogami.adapters.http import recipe, spec_import
    draft = spec_import.from_curl(f"curl -H 'Authorization: Bearer tok_planted_0123456789' https://{host}/v1/account")
    declaration = recipe.declaration_of(draft, name='crm', owner={'client_id': client, 'tenant_id': tenant,
                                        'subject_id': subject}, probe='get_v1_account')
    return recipe.module_name(declaration), recipe.source_of(declaration), declaration


def connector_zip(module, source, declaration):
    """An export of a customer agent with one connector recipe, as client_export.render_project writes it."""
    import io
    import zipfile
    data = export_zip(capabilities={}, extra={f'src/{module}/__init__.py': source}, inventory={
        'woocommerce': None, 'queries': [], 'http_connectors': [{'module': module, 'name': 'crm',
            'base_url': declaration['base_url'], 'refs': ['crm_token'] if declaration['auth'] else [], **declaration['owner']}]})
    source_zip, buffer = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for info in source_zip.infolist():
            body = source_zip.read(info)
            if info.filename == 'agent.yaml':
                body = json.dumps({**json.loads(body), 'tools': {'modules': [module]}}).encode()
            archive.writestr(info.filename, body)
    return buffer.getvalue()


def test_a_connector_agent_goes_live_with_its_key_in_its_own_vault_tested_by_its_probe(tmp_path):
    module, source, declaration = connector()
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault, reach=[{'host': 'api.example-client.test', 'network': 'clientnet'}])
    rid = serve(deployer, connector_zip(module, source, declaration), values={'crm_token': API_KEY})
    deployer.tick()
    live = state(deployer)
    assert live.status == 'live', live.reason
    assert {ref: (row['kind'], row['revision'], row['value']) for ref, row in vault.rows.items()} == {
        'crm_token': ('http', 0, API_KEY)}
    assert [path.split('/')[3] for method, path in vault.calls if method == 'POST'] == ['crm_token'], \
        'the served agent tests the key with the connector\'s probe'
    home = deployer.config.home / WID
    deploy = yaml.safe_load((home / 'versions' / rid / 'project' / 'deploy' / 'dev.yaml').read_text())
    [token] = deploy['identity']['tokens']
    assert (token['account'], token['user']) == ('acme', 'owner'), 'the served identity owns the connector\'s key'
    assert (home / 'versions' / rid / 'project' / 'src' / module / '__init__.py').read_text() == source
    # a second Go live stores the current value again and needs no restart: a connector reads its key at each call
    again = deployer_with(tmp_path, vault=vault, reach=[{'host': 'api.example-client.test', 'network': 'clientnet'}])
    serve(again, connector_zip(module, source, declaration), event='e2', order=2, spec=SPEC2,
          values={'crm_token': API_KEY + '-rotated'})
    again.tick()
    assert state(again).status == 'live' and vault.rows['crm_token']['revision'] == 1
    assert not any(again.docker.step(call) == 'restart' for call in again.docker.calls)


@pytest.mark.parametrize('error, status', [('key_not_checked', 'live'), ('key_refused', 'failed'), ('probe_unsupported', 'failed')])
def test_a_connector_key_with_nothing_to_try_goes_live_and_a_refused_one_does_not(tmp_path, error, status):
    """Every read of its API needs a value, so the served agent sends nothing for the test: that is no failed test."""
    module, source, declaration = connector()
    vault = Vault(None, test={'crm_token': {'ok': False, 'error': error}})
    deployer = deployer_with(tmp_path, vault=vault, reach=[{'host': 'api.example-client.test', 'network': 'clientnet'}])
    serve(deployer, connector_zip(module, source, declaration), values={'crm_token': API_KEY})
    deployer.tick()
    assert state(deployer).status == status, state(deployer).reason
    assert status == 'live' or error in state(deployer).reason


def test_only_a_connectors_key_may_be_stored_without_a_test(tmp_path):
    vault = Vault(None, test={'woo-key': {'ok': False, 'error': 'key_not_checked'}})
    deployer = deployer_with(tmp_path, vault=vault)
    serve(deployer, credentialed_zip())
    deployer.tick()
    assert state(deployer).status == 'failed' and 'did not pass its test on the served agent (key_not_checked)' in state(deployer).reason


def test_a_connector_whose_api_is_not_on_the_reach_list_is_refused_by_name(tmp_path):
    module, source, declaration = connector()
    deployer = deployer_with(tmp_path, reach=REACH)
    serve(deployer, connector_zip(module, source, declaration), values={'crm_token': API_KEY})
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'api.example-client.test' in failed.reason and 'reach' in failed.reason
    assert not deployer.http.bodies


def test_a_changed_connector_source_in_the_export_is_refused_and_never_served(tmp_path):
    module, source, declaration = connector()
    with pytest.raises(CredentialRefused, match='connector'):
        needs_of_zip(connector_zip(module, source.replace('api.example-client.test', 'other.example'), declaration))


def oauth_connector():
    from agentogami.adapters.http import recipe, spec_import
    draft = spec_import.from_curl("curl https://api.example-client.test/v1/account")
    declaration = recipe.declaration_of(draft, name='crm', owner={'client_id': 'c1', 'tenant_id': 'acme',
        'subject_id': 'owner'}, probe='get_v1_account', auth={'kind': 'oauth2_client_credentials',
        'token_url': 'https://login.example-client.test/oauth/token'})
    return recipe.module_name(declaration), recipe.source_of(declaration), declaration


OAUTH_VALUES = {'crm_client_id': 'client-id-w7a', 'crm_client_secret': 'client-secret-w7a'}


def test_an_oauth2_connectors_api_host_must_be_on_the_reach_list_too(tmp_path):
    """W7a review (2): the client values go to the token host, and the token itself to the API's host: both are reached by the
    served agent, so both are on the operator's reach list, and both of their networks are attached."""
    module, source, declaration = oauth_connector()
    data = connector_zip(module, source, declaration)
    deployer = deployer_with(tmp_path, reach=[{'host': 'login.example-client.test', 'network': 'idpnet'}])
    serve(deployer, data, values=OAUTH_VALUES)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'api.example-client.test' in failed.reason and 'reach' in failed.reason
    assert not deployer.http.bodies
    both = deployer_with(tmp_path, reach=[{'host': 'login.example-client.test', 'network': 'idpnet'},
                                          {'host': 'api.example-client.test', 'network': 'apinet'}])
    rid = serve(both, data, event='e2', order=2, spec=SPEC2, values=OAUTH_VALUES)
    both.tick()
    assert state(both).status == 'live', state(both).reason
    networks = {doc['name'] for name, doc in compose_of(both, rid)['networks'].items() if name.startswith('reach')}
    assert networks == {'idpnet', 'apinet'}


def _free_kept(version='1'):
    """A free-SQL access on a PostgreSQL login, as its approved kept-query source."""
    from agentogami.adapters.sql.free import FreeSqlAccess
    binding = SqlBinding('c1', 'acme', 'owner', SecretRef(secret='shop_db'), version,
                         SqlDestination('db.example-client.test', 5432, 'reports', 'public', 'postgresql'))
    candidate = kept_query_candidate(binding, FreeSqlAccess('ask_database', {'public.orders': ('id', 'total')}))
    return 'agentogami_kept_' + candidate['version'], query_source(candidate), binding


class MarkingVault(Vault):
    """The served agent's credential API with its mark route (credential_routes.py `POST /{ref}/dedicated`)."""

    def __init__(self, deployer_ref, **kwargs):
        super().__init__(deployer_ref, **kwargs)
        self.marks = []

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        path = '/' + url.split('/', 3)[3]
        if method == 'POST' and path.startswith('/api/credentials/') and path.endswith('/dedicated'):
            self.calls.append((method, url.split('127.0.0.1:', 1)[-1]))
            ref = path.split('/')[3]
            row = self.rows.get(ref)
            self.marks.append((ref, dict(body)))
            if row is None or body['expected_revision'] != row['revision'] or body['expected_mark'] != row.get('dedicated_mark', 0):
                return 409, None
            row.update(dedicated=body['dedicated'], dedicated_mark=row.get('dedicated_mark', 0) + 1)
            return 204, None
        return super().__call__(method, url, headers=headers, body=body, timeout=timeout)


def test_d606_the_deployer_marks_the_served_agents_copy_of_a_login_a_free_sql_access_reads(tmp_path):
    """The served agent rereads the mark at each call from its own copy of the login, so after Go live checked the
    owner's mark the deployer marks that copy, at the exact revision it stored. An open named query's login is not marked:
    nothing there reads the mark at run time."""
    free = _free_kept()
    [need] = needs_of_zip(credentialed_zip(shop=False, queries=[free]))
    assert (need.kind, need.open_query, need.free_sql, need.revision) == ('postgresql', True, True, 1)
    open_named = kept(version='0', open_=True, name='whole')
    assert [n.free_sql for n in needs_of_zip(credentialed_zip(shop=False, queries=[open_named]))] == [False]
    vault = MarkingVault([])
    deployer = deployer_with(tmp_path, vault=vault)
    serve(deployer, credentialed_zip(shop=False, queries=[free]), values={'shop_db': DB_LOGIN})
    deployer.tick()
    live = state(deployer)
    assert live.status == 'live', live.reason
    assert vault.rows['shop_db']['revision'] == 1 and vault.rows['shop_db']['dedicated'] is True
    assert vault.marks == [('shop_db', {'dedicated': True, 'expected_revision': 1, 'expected_mark': 0})]
    assert 'marked as belonging only to this client: shop_db' in live.receipt['checks']
