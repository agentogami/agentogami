"""Item C: a client-added MCP server goes live like a connector (W7a): its key is sealed to the deployer, stored in the
served agent's own vault and read at each request; its host must be on the operator's reach list (the same rule as a connector's);
and a served container never has the private-network flag, whatever its operator's provider file says."""
import io
import json
import zipfile

import pytest
import yaml

from agentogami import client_mcp
from tests.hosts.test_golive_credentials import REACH, Vault, deployer_with, serve, state
from tests.hosts.test_golive_deployer import SPEC2, compose_of, export_zip

KEY = 'synthetic-mcp-key-golive-0001'
OWNER = {'client_id': 'c1', 'tenant_id': 'acme', 'subject_id': 'owner'}
CLIENTNET = [{'host': 'mcp.example-client.test', 'network': 'clientnet'}]


def mcp_zip(url='https://mcp.example-client.test/mcp', **auth):
    declaration = client_mcp.declaration_of(name='crm', url=url, owner=OWNER, **auth)
    module, source = client_mcp.module_name(declaration), client_mcp.source_of(declaration)
    data = export_zip(capabilities={}, extra={f'src/{module}/__init__.py': source}, inventory={
        'woocommerce': None, 'queries': [], 'client_mcp': [{
            'module': module, 'name': 'crm', 'url': url, 'ref': client_mcp.ref_of(declaration), **OWNER}]})
    source_zip, buffer = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for info in source_zip.infolist():
            body = source_zip.read(info)
            if info.filename == 'agent.yaml':
                body = json.dumps({**json.loads(body), 'tools': {'modules': [module]}}).encode()
            archive.writestr(info.filename, body)
    return module, source, buffer.getvalue()


def test_an_mcp_agent_goes_live_with_its_key_in_its_own_vault_and_the_private_network_flag_forced_off(tmp_path):
    module, source, data = mcp_zip()
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault, reach=CLIENTNET)
    # the operator's provider file (every key of it reaches the container) tries to turn the flag on
    (tmp_path / 'providers.env').write_text('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK=1\n')
    rid = serve(deployer, data, values={'mcp_crm_key': KEY})
    deployer.tick()
    live = state(deployer)
    assert live.status == 'live', live.reason
    assert {ref: (row['kind'], row['value']) for ref, row in vault.rows.items()} == {'mcp_crm_key': ('http', KEY)}
    assert not any(method == 'POST' and 'mcp_crm_key' in path for method, path in vault.calls), 'no probe exists in v1'
    compose = compose_of(deployer, rid)
    for name, service in compose['services'].items():
        if 'env_file' in service and name != 'postgres':
            assert service['environment']['AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK'] == '0', name   # `environment` wins over env_file
    home = deployer.config.home
    project = next(home.glob('ws_*/versions/*/project'))
    assert (project / 'src' / module / '__init__.py').read_text() == source
    deploy = yaml.safe_load((project / 'deploy' / 'dev.yaml').read_text())
    assert not deploy.get('mcp'), 'the server travels as its module, not as an operator binding'
    for path in home.rglob('*'):
        if path.is_file() and path.name != 'staff_token':
            assert KEY not in path.read_text(errors='ignore'), path


def test_an_mcp_server_that_is_not_on_the_reach_list_is_refused_by_name_like_a_connector(tmp_path):
    module, source, data = mcp_zip()
    deployer = deployer_with(tmp_path, reach=REACH)
    serve(deployer, data, values={'mcp_crm_key': KEY})
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'mcp.example-client.test' in failed.reason and 'reach' in failed.reason
    assert not deployer.http.bodies


@pytest.mark.parametrize('url', ['https://10.1.2.3/mcp', 'https://127.0.0.1/mcp', 'https://localhost/mcp',
                                 'https://169.254.169.254/mcp'])
def test_go_live_never_serves_an_mcp_server_on_a_private_address_even_when_the_operator_listed_it(tmp_path, url):
    from urllib.parse import urlsplit
    module, source, data = mcp_zip(url)
    host = urlsplit(url).hostname
    deployer = deployer_with(tmp_path, reach=[{'host': host, 'network': 'clientnet'}])
    serve(deployer, data, values={'mcp_crm_key': KEY})
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'private' in failed.reason, failed.reason
    assert not deployer.http.bodies


def test_a_header_key_server_goes_live_like_a_bearer_one_and_its_module_keeps_the_header_name(tmp_path):
    module, source, data = mcp_zip(auth_kind='header', header='X-Api-Key')
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault, reach=CLIENTNET)
    serve(deployer, data, values={'mcp_crm_key': KEY})
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    assert {ref: (row['kind'], row['value']) for ref, row in vault.rows.items()} == {'mcp_crm_key': ('http', KEY)}
    project = next(deployer.config.home.glob('ws_*/versions/*/project'))
    assert client_mcp.read_declaration(module, (project / 'src' / module / '__init__.py').read_text())['auth']['header'] == 'X-Api-Key'


def test_a_sign_in_server_is_refused_at_go_live_by_name_and_nothing_is_sent_to_the_vault(tmp_path):
    """A sign-in's refresh token rotates: one copy in the live agent's vault and one on the platform would use each other up
   . Until the live copy has its own sign-in, the plain answer is a key."""
    from agentogami.hosts.golive_credentials import CredentialRefused, needs_of_zip
    module, source, data = mcp_zip(auth_kind='oauth')
    with pytest.raises(CredentialRefused, match=r'MCP server crm .*OAuth.*connect the server with a key') as refused:
        needs_of_zip(data)                     # the platform refuses the request before anything is queued or sealed
    assert KEY not in str(refused.value)
