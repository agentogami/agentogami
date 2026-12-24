"""A public MCP server that asks for no login is connected like any other: declared with no credential, no card, no header sent,
and the same address guard, limits and approval rule for every tool the server does not mark read-only.

The server is a real FastMCP app on loopback that takes any request without a key. A resolver that is asked for a key fails the
test: there is none to ask for."""
import asyncio
import io
import json
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_client_export_guards import export_inputs  # noqa: F401
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import client_mcp
from agentogami.adapters import mcp as adapter
from agentogami.adapters.secrets import variable_for
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
from agentogami.hosts import client_mcp as host
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.adapters.mcp_client_fixtures import Fake, free_port, serve
from tests.hosts.test_client_mcp_export import ALLOW, OWNER as EXPORT_OWNER, _render
from tests.hosts.test_client_mcp_golive import CLIENTNET, mcp_zip
from tests.hosts.test_client_mcp_stage import PRINCIPAL, _bound
from tests.hosts.test_golive_credentials import Vault, deployer_with, serve as go_live, state
from tests.hosts.test_lean_plugins import owned, rigs  # noqa: F401  (fixtures)

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
LOCAL = adapter.McpGuard(allow_private_network=True)


class NoKeys:
    """A server without a login has no key, so nobody may ask for one."""
    async def resolve(self, ref):
        raise AssertionError(f'a key was asked for: {ref}')


def _open(url='https://mcp.docs.example/mcp', **more):
    return client_mcp.declaration_of(name='docs', url=url, owner=more.pop('owner', OWNER), auth_kind='none', **more)


# the declaration --------------------------------------------------------------------------------------------------------------


def test_a_server_without_a_login_declares_none_and_names_no_credential():
    declaration = _open()
    assert declaration['auth'] == {'kind': 'none'} and client_mcp.ref_of(declaration) is None
    assert client_mcp.auth_of(declaration) == ('none', None)
    module, source = client_mcp.module_name(declaration), client_mcp.source_of(declaration)
    assert client_mcp.read_declaration(module, source) == declaration
    keyed = client_mcp.declaration_of(name='docs', url='https://mcp.docs.example/mcp', owner=OWNER)
    assert keyed['auth'] == {'kind': 'bearer', 'ref': 'mcp_docs_key'}, 'a key stays the default, with its bytes'
    assert client_mcp.module_name(keyed) != module


@pytest.mark.parametrize('auth', [{'kind': 'none', 'ref': 'mcp_docs_key'}, {'kind': 'none', 'header': 'X-Key'}, {}, None])
def test_a_declaration_that_says_no_login_and_names_a_key_is_refused(auth):
    with pytest.raises(ValueError):
        client_mcp.check({**_open(), 'auth': auth})


# connecting and listing -------------------------------------------------------------------------------------------------------


def test_staging_it_names_no_card_and_keeps_the_address_rule(tmp_path):
    staged = host.stage(_bound(tmp_path), 'docs', 'https://mcp.docs.example/mcp', auth_kind='none')
    assert staged['auth'] == 'none' and staged['ref'] is None and staged['header'] is None
    assert host.find(tmp_path, ('c1', 't1', 'u1'), name='docs')[0] == staged['module']
    for url in ('http://mcp.docs.example/mcp', 'https://127.0.0.1/mcp', 'https://10.0.0.5/mcp', 'https://169.254.169.254/mcp'):
        with pytest.raises(ValueError):
            host.stage(_bound(tmp_path / 'other'), 'docs', url, auth_kind='none')


def test_its_tools_are_listed_without_a_key_and_classified_by_the_same_rule(tmp_path):
    async def run():
        async with serve(require_key=False) as (url, fake):
            held = host._write(tmp_path, _open(url))
            return await host.discover(tmp_path, PRINCIPAL, 'docs', module=held, secrets=NoKeys(), guard=LOCAL), fake.headers_seen
    answer, seen = asyncio.run(run())
    assert answer['ok'] is True, answer
    assert {tool['name']: tool['kind'] for tool in answer['tools']} == {
        'lookup': 'read', 'change': 'write', 'sloppy': 'write', 'plain': 'write'}
    assert seen and not any('authorization' in headers for headers in seen), 'nothing is sent as a login'


def test_a_server_that_does_want_a_login_says_so_and_names_no_card(tmp_path):
    async def run():
        async with serve(require_key=True) as (url, fake):
            held = host._write(tmp_path, _open(url))
            return await host.discover(tmp_path, PRINCIPAL, 'docs', module=held, secrets=NoKeys(), guard=LOCAL)
    answer = asyncio.run(run())
    assert answer['ok'] is False and 'login' in answer['error'] and 'its card' not in answer['error'], answer


def test_attack_a_private_address_is_never_reached_without_a_login_either(tmp_path):
    async def run():
        async with serve(require_key=False) as (url, fake):
            held = host._write(tmp_path, _open(url))
            return await host.discover(tmp_path, PRINCIPAL, 'docs', module=held, secrets=NoKeys(), guard=adapter.McpGuard()), fake.headers_seen
    answer, seen = asyncio.run(run())
    assert answer['ok'] is False and seen == []


# a running agent --------------------------------------------------------------------------------------------------------------


def _agent(root, client_id, port):
    async def listed():
        async with serve(require_key=False, port=port) as (url, _):
            held = host._write(root, _open(url, owner={**OWNER, 'client_id': client_id}))
            return await host.discover(root, SimpleNamespace(client_id=client_id, tenant_id='t1', subject_id='u1'), 'docs', module=held,
                                       secrets=NoKeys(), guard=LOCAL)
    found = asyncio.run(listed())
    assert found['ok'] is True, found
    allow = {name: entry for name, entry in found['entries'].items() if name in ('lookup', 'plain')}

    def spec(raw):
        raw.update(profile='act', audience='customer', tools={'modules': [found['module']]}, mcp={'docs': {'allow': allow}})
        raw['policy'] = {'approvals': {CONNECTOR_WRITE_RULE: {'reviewers': {'role': 'supervisor', 'not_requester': False}}}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(client_staff=True, scopes=[*alice['scopes'], 'tools.read', 'connectors.write'], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)


def _with_the_agent(api_db, tmp_path, model, steps):
    """`steps(api, turn, fake, host)` on an open kernel whose agent uses the server; `turn(key)` runs one message."""
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    port = free_port()
    _agent(root, settings.client_id, port)

    async def scenario():
        fake = Fake()
        async with serve(fake, port=port, require_key=False):
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as running:
                async with open_kernel(running, load_client(root, 'dev'), http_client=http) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel))
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://docs.test') as api:
                        async def work(key):
                            [lease] = await kernel.runtime._claim_for_worker(key, 1)
                            await kernel.runtime.execute(lease)

                        async def turn(key):
                            started = await api.post('/api/sessions/docs/runs', headers=ALICE, json={'input': 'Go.', 'request_key': key})
                            assert started.status_code == 202, started.text
                            await work(key)
                            return started.json()['run_id']
                        await steps(api, turn, work, fake, running)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_built_agent_reads_without_a_key_and_a_tool_not_marked_read_only_still_waits(api_db, tmp_path_factory, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
    model = CensusTransport('anthropic', [ToolCall('mcp__docs__lookup', {'thing': 'order 7'}), Text('Found it.'),
                                          ToolCall('mcp__docs__plain', {'thing': 'order 8'}), Text('Done.')])

    async def steps(api, turn, work, fake, running):
        await turn('read')
        assert fake.calls == [('lookup', {'thing': 'order 7'})]
        run_id = await turn('write')
        assert len(fake.calls) == 1, 'an unapproved write sent nothing'
        [card] = [item for item in (await api.get('/api/approvals', headers=BOB)).json() if item['run_id'] == run_id]
        assert (await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                               json={'decision': 'approve', 'revision': card['revision']})).status_code == 200
        await work('approved')
        assert fake.calls[1:] == [('plain', {'thing': 'order 8'})]
        assert (await api.get(f'/api/runs/{run_id}', headers=ALICE)).json()['status'] == 'completed'
        assert fake.headers_seen and not any('authorization' in headers for headers in fake.headers_seen)
    _with_the_agent(api_db, tmp_path_factory.mktemp('open'), model, steps)


@pytest.mark.postgres
def test_attack_a_platform_agent_never_reaches_a_private_server_and_the_refusal_is_recorded(api_db, tmp_path_factory, caplog):
    """Without the operator's flag (our own platform and every Go live agent) the guard refuses the address at the connection."""
    model = CensusTransport('anthropic', [ToolCall('mcp__docs__lookup', {'thing': 'order 7'}), Text('I cannot reach it.')])

    async def steps(api, turn, work, fake, running):
        await turn('read')
        assert fake.headers_seen == [] and fake.calls == [], 'the private server was contacted'
        assert 'MCP server docs' in caplog.text and 'Web address is not public' in caplog.text, 'the refusal left no record'
    with caplog.at_level('INFO'):
        _with_the_agent(api_db, tmp_path_factory.mktemp('shut'), model, steps)


# export and Go live -----------------------------------------------------------------------------------------------------------


def test_the_export_asks_for_no_key_and_go_live_counts_only_its_host_and_owner(export_inputs, tmp_path):
    from agentogami.hosts.golive_credentials import needs_of_zip
    declaration = client_mcp.declaration_of(name='crm', url='https://mcp.crm.example/mcp', owner=EXPORT_OWNER, tools=ALLOW,
                                            auth_kind='none')
    module = client_mcp.module_name(declaration)
    _, data = _render(export_inputs, tmp_path, {module: client_mcp.source_of(declaration)}, email_relay=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        report = json.loads(archive.read('export-report.json'))
        env = archive.read('.env.example').decode()
        assert not [name for name in archive.namelist() if name.endswith('.mcp.yaml')], 'no sign-in to relay'
    assert report['structural_ok'] is True, report['check']['validation']
    assert report['inventory']['client_mcp'] == [{'module': module, 'name': 'crm', 'url': 'https://mcp.crm.example/mcp',
                                                  'ref': None, 'auth': 'none', **EXPORT_OWNER}]
    assert not [ref for ref in report['inventory']['credential_refs'] if 'mcp' in ref] and 'MCP' not in env
    assert 'Enter the key of each connected MCP server' not in report['operator_action']
    [need] = needs_of_zip(data)
    assert need.keyless and need.hosts == ('mcp.crm.example',) and need.owner == ('client', 'tenant', 'owner')


def test_it_goes_live_with_nothing_sealed_or_stored_as_its_owners_agent(tmp_path):
    from tests.hosts.test_customer_connections_golive import _served_client
    _, _, data = mcp_zip(auth_kind='none')
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault, reach=CLIENTNET)
    go_live(deployer, data, seal=False)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    assert not vault.rows and _served_client(deployer) == 'c1'


@pytest.mark.parametrize('url', ['https://10.1.2.3/mcp', 'https://127.0.0.1/mcp', 'https://169.254.169.254/mcp'])
def test_attack_go_live_refuses_a_private_server_without_a_login_even_on_the_operators_list(tmp_path, url):
    from urllib.parse import urlsplit
    _, _, data = mcp_zip(url, auth_kind='none')
    deployer = deployer_with(tmp_path, reach=[{'host': urlsplit(url).hostname, 'network': 'clientnet'}])
    go_live(deployer, data, seal=False)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'private' in failed.reason, failed.reason
    assert not deployer.docker.compose_files('up')


# what the Brain is told -------------------------------------------------------------------------------------------------------


def test_the_brain_is_told_to_open_no_card_and_that_no_login_is_a_choice():
    from brain.connector_drafts import ConnectorAuth, _mcp_auth, _mcp_connected
    options = _mcp_auth(ConnectorAuth(kind='none'))
    assert options == {'auth_kind': 'none', 'header': None, 'scope': None}
    told = _mcp_connected({'name': 'docs', 'module': 'm', 'ref': None, 'host': 'mcp.docs.example', 'auth': 'none'})
    assert told['ok'] is True and 'ref' not in told
    assert 'no credential card' in told['note'] and 'mcp_discover' in told['note'] and 'test_connection' not in told['note']
    keyed = _mcp_connected({'name': 'docs', 'module': 'm', 'ref': 'mcp_docs_key', 'host': 'mcp.docs.example', 'auth': 'bearer'})
    assert 'kind none' in keyed['note'], 'the answer that asks for a key says what to do when the server has no login'
    assert 'none' in _mcp_auth(ConnectorAuth(kind='basic'))


def test_a_folder_connects_it_in_one_load_with_no_card(tmp_path, rigs):
    from tests.hosts.test_lean_plugins import BASE, listing
    rig, _ = rigs
    files = {**BASE, 'plugins/helpdesk.yaml': 'mcp: https://mcp.helpdesk.example/mcp\nauth: {kind: none}\ntools: [search_tickets]\n'}
    down = rig.load('k1', files)
    [wait] = [item for item in down['findings'] if item['file'] == 'work/agent/plugins/helpdesk.yaml']
    assert 'waits for its key' not in wait['problem'] and 'record_connection_need' not in wait['fix'], wait
    rig.listing = listing()
    loaded = rig.load('k2', files)
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    assert set(rig.draft().spec['mcp']['helpdesk']['allow']) == {'search_tickets'}
