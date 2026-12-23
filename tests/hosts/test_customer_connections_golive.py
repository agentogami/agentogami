"""Go live of an agent that uses its owner's own systems, on a server whose operator listed nothing (the shipped default).

The rule: a stored credential may go to a host that is a public internet address when Go live is pressed; the served agent looks the
name up and checks the address again on every call (test_customer_connections.py). A host that is not public, or does not resolve,
goes live only when the operator listed it (`reach`). A custom tool's hosts always need the list: its code runs in the sandbox,
whose network has no such guard. Every refusal here is the request's own recorded state, and nothing was opened, stored or started.
"""
import socket

import pytest

from agentogami.hosts.golive_deployer import Refused, Reach, refuse_out_of_reach
from agentogami.hosts.golive_credentials import Need
from tests.hosts.test_client_mcp_golive import KEY as MCP_KEY, mcp_zip
from tests.hosts.test_golive_credentials import (API_KEY, QUERY, REACH, VALUES, Vault, _route, connector, connector_zip,
                                                 credentialed_zip, deployer_with, kept, serve, state)

PUBLIC = '93.184.216.34'
HOSTS = ('api.example-client.test', 'mcp.example-client.test', 'db.example-client.test', 'shop.example-client.test')


@pytest.fixture
def names(monkeypatch):
    """The names of the customer's systems as DNS answers them now: {host: [addresses]}; every other name is the machine's."""
    table, real = {host: [PUBLIC] for host in HOSTS}, socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host not in table:
            return real(host, port, *args, **kwargs)
        if not table[host]:
            raise socket.gaierror(socket.EAI_NONAME, 'no such name')
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, port)) for address in table[host]]
    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    return table


def _an_api():
    return connector_zip(*connector()), {'crm_token': API_KEY}, 'api.example-client.test'


def _an_mcp_server():
    return mcp_zip()[2], {'mcp_crm_key': MCP_KEY}, 'mcp.example-client.test'


def _an_api_without_a_key(host='api.example-client.test', **owner):
    """A connector whose API needs no login: the declaration says `auth: null` and names no credential."""
    from agentogami.adapters.http import recipe, spec_import
    declaration = recipe.declaration_of(spec_import.from_curl(f'curl https://{host}/v1/weather'), name='weather', owner={
        'client_id': 'c1', 'tenant_id': 'acme', 'subject_id': 'owner', **owner}, probe='get_v1_weather')
    assert declaration['auth'] is None
    return recipe.module_name(declaration), recipe.source_of(declaration), declaration


def _a_database():
    return credentialed_zip(shop=False, queries=[QUERY]), VALUES, 'db.example-client.test'


KINDS = pytest.mark.parametrize('make', [_an_api, _an_mcp_server, _a_database], ids=['api', 'mcp', 'database'])


@KINDS
def test_a_public_system_goes_live_with_an_empty_operator_list(tmp_path, names, make):
    data, values, _ = make()
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault, reach=[])
    serve(deployer, data, values=values)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    assert set(vault.rows) <= set(values) and vault.rows, 'the key is in the live agent\'s own vault'


@KINDS
@pytest.mark.parametrize('addresses', [['10.0.0.7'], ['127.0.0.1'], ['169.254.169.254'], ['100.64.0.1'], [PUBLIC, '192.168.1.4'], []],
                         ids=['private', 'loopback', 'metadata', 'shared', 'one-of-two-private', 'no-such-name'])
def test_a_name_that_is_not_public_is_refused_by_name_and_nothing_is_stored_or_started(tmp_path, names, make, addresses):
    data, values, host = make()
    names[host] = addresses
    deployer = deployer_with(tmp_path, reach=[])
    serve(deployer, data, values=values)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and host in failed.reason and 'reach' in failed.reason, failed.reason
    assert 'public internet address' in failed.reason, 'the person is told what is wrong with the address'
    assert not deployer.http.bodies and not deployer.docker.compose_files('up')
    assert not list((deployer.config.spool / 'requests').glob('*.secrets')), 'the sealed key is gone'
    assert not any(value in failed.reason for value in values.values())


def test_a_host_on_the_operators_private_network_still_goes_live_only_by_the_operators_list(tmp_path, names):
    names['db.example-client.test'] = ['10.0.0.7']
    deployer = deployer_with(tmp_path, reach=REACH)
    serve(deployer, credentialed_zip(shop=False, queries=[QUERY]))
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason


def test_a_database_behind_an_ssh_route_is_refused_as_before(tmp_path, names):
    deployer = deployer_with(tmp_path, reach=[])
    serve(deployer, credentialed_zip(shop=False, queries=[kept(ssh=_route())]), seal=False)
    deployer.tick()
    assert state(deployer).status == 'failed' and 'SSH route' in state(deployer).reason
    assert not deployer.http.bodies and not deployer.docker.compose_files('up')


def test_an_oauth_connection_is_refused_when_either_of_its_two_hosts_is_not_public(names):
    """The client's secret goes to the token host and its token to the API: each of the two is checked."""
    names['api.example-client.test'] = ['10.0.0.7']
    need = Need('crm_secret', 'http', 'connector', 'shop.example-client.test', also=('api.example-client.test',))
    with pytest.raises(Refused, match='api.example-client.test'):
        refuse_out_of_reach((need,), ())


def test_a_custom_tools_host_needs_the_operators_list_even_when_it_is_public(names):
    """Its code runs with the key in the sandbox, whose network has no address guard, so a public name proves nothing."""
    need = Need('shop_key', 'http', 'custom tool', 'api.example-client.test', test=False)
    with pytest.raises(Refused, match='api.example-client.test'):
        refuse_out_of_reach((need,), ())
    refuse_out_of_reach((need,), (Reach(host='api.example-client.test', network='clientnet'),))


def test_the_live_agents_containers_never_get_the_private_network_flag(tmp_path, names):
    from tests.hosts.test_golive_deployer import compose_of
    data, values, _ = _an_mcp_server()
    deployer = deployer_with(tmp_path, vault=Vault(None), reach=[])
    (tmp_path / 'providers.env').write_text('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK=1\n')
    rid = serve(deployer, data, values=values)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    compose = compose_of(deployer, rid)
    for name, service in compose['services'].items():
        if 'env_file' in service and name != 'postgres':
            assert service['environment']['AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK'] == '0', name
    assert not [name for name in compose['networks'] if name.startswith('reach')], 'no operator network is joined for a public host'


# --- a connection that needs no login -----------------------------------------------------------------------------------------


def _served_client(deployer):
    """The client id the served host starts with, from the environment file the deployer wrote."""
    from tests.hosts.test_golive_credentials import WID
    env = dict(line.split('=', 1) for line in (deployer.config.home / WID / 'app.env').read_text().splitlines())
    return env['AGENTOGAMI_CLIENT_ID']


def _bound_by_the_served_host(module, source, client):
    """What the served host does with the connector at its start: bind its tools for the client it was started as."""
    from types import SimpleNamespace
    from agentogami.connector_recipes import read_source
    from agentogami.hosts.http_recipes import RecipeTools
    tools = RecipeTools(None, authority=None, env='dev')
    return tools.bind(SimpleNamespace(client_id=client, name='agent'), read_source(module, source))


def test_an_api_without_a_key_goes_live_as_its_owner_with_nothing_sealed_or_stored(tmp_path, names):
    """It named no credential, so the deployer saw no connection and no owner in it: the agent started under its project's name and
    refused its own connector as another client's, 3 of 3."""
    module, source, declaration = _an_api_without_a_key()
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault, reach=[])
    serve(deployer, connector_zip(module, source, declaration), seal=False)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    assert not vault.rows and not [path for _, path in vault.calls if '/api/credentials' in path], 'there is no key to store or test'
    client = _served_client(deployer)
    assert client == 'c1', 'the served agent is its owner\'s'
    assert [tool.spec.name for tool in _bound_by_the_served_host(module, source, client)] == ['get_v1_weather']


@pytest.mark.parametrize('addresses', [['10.0.0.7'], ['127.0.0.1'], ['169.254.169.254'], []],
                         ids=['private', 'loopback', 'metadata', 'no-such-name'])
def test_an_api_without_a_key_is_held_to_the_same_address_rule(tmp_path, names, addresses):
    names['api.example-client.test'] = addresses
    deployer = deployer_with(tmp_path, reach=[])
    serve(deployer, connector_zip(*_an_api_without_a_key()), seal=False)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'api.example-client.test' in failed.reason, failed.reason
    assert 'public internet address' in failed.reason and not deployer.docker.compose_files('up')


def test_an_api_without_a_key_on_the_operators_list_joins_its_network(tmp_path, names):
    from tests.hosts.test_golive_deployer import compose_of
    names['api.example-client.test'] = ['10.0.0.7']
    deployer = deployer_with(tmp_path, vault=Vault(None), reach=[{'host': 'api.example-client.test', 'network': 'clientnet'}])
    rid = serve(deployer, connector_zip(*_an_api_without_a_key()), seal=False)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    assert {doc['name'] for name, doc in compose_of(deployer, rid)['networks'].items() if name.startswith('reach')} == {'clientnet'}


def test_connections_of_two_people_are_refused_before_go_live_also_when_neither_has_a_key():
    """One served agent runs as one client, so its host would refuse the other person's connection at start: said at the click."""
    import io
    import json
    import zipfile
    from agentogami.hosts.golive_credentials import CredentialRefused, needs_of_zip
    module, source, declaration = _an_api_without_a_key()
    other, other_source, other_declaration = _an_api_without_a_key(client_id='c2')
    first = zipfile.ZipFile(io.BytesIO(connector_zip(module, source, declaration)))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for info in first.infolist():
            body = first.read(info)
            if info.filename == 'agent.yaml':
                body = json.dumps({**json.loads(body), 'tools': {'modules': [module, other]}}).encode()
            if info.filename == 'export-report.json':
                report = json.loads(body)
                report['inventory']['http_connectors'].append({'module': other, 'name': 'weather', 'refs': [],
                                                                'base_url': other_declaration['base_url'], **other_declaration['owner']})
                body = json.dumps(report).encode()
            archive.writestr(info.filename, body)
        archive.writestr(f'src/{other}/__init__.py', other_source)
    with pytest.raises(CredentialRefused, match='different people'):
        needs_of_zip(buffer.getvalue())


def test_a_connection_without_a_key_seals_nothing_and_still_belongs_to_its_owner():
    import asyncio
    from dataclasses import replace
    from agentogami.hosts.golive_credentials import CredentialRefused, needs_of_zip, seal_credentials
    from tests.hosts.test_quality_named_risk import principal
    [need] = needs_of_zip(connector_zip(*_an_api_without_a_key()))
    assert need.keyless and need.owner == ('c1', 'acme', 'owner') and need.hosts == ('api.example-client.test',)

    class Sealer:
        def add(self, *args):
            raise AssertionError('nothing may be sealed')
    who = principal()
    mine = replace(need, owner=(who.client_id, who.tenant_id, who.subject_id))
    asyncio.run(seal_credentials(None, who, [mine], Sealer()))
    with pytest.raises(CredentialRefused, match='another person'):
        asyncio.run(seal_credentials(None, who, [need], Sealer()))
