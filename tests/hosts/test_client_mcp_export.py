"""Item C: the export and Go live carry a client-added MCP server like a connector (W7a): its exact generated module
(the URL and the NAME of the key) and the credential name, never a value; Go live reads the same file for what it must seal."""
import io
import json
import zipfile

import pytest

from test_client_export_guards import export_inputs  # noqa: F401
from agentogami import client_mcp
from agentogami.contracts import AgentSpec, SpecRef
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ExportRefused, render_project
from agentogami.hosts.golive_credentials import CredentialRefused, Need, needs_of_zip
from agentogami.kernel.compose.load import spec_hash

OWNER = {'client_id': 'client', 'tenant_id': 'tenant', 'subject_id': 'owner'}
PIN = 'sha256:' + 'a' * 64
SECRET = 'synthetic-mcp-key-value-0099-not-live'
ALLOW = {'lookup': {'effect': 'read', 'scopes': ['tools.read'], 'schema': PIN},
         'change': {'effect': 'write_unsafe', 'scopes': ['connectors.write'], 'schema': PIN, 'approval': 'always',
                    'resource': 'mcp:crm:change'}}


def _server(url='https://mcp.crm.example/mcp'):
    declaration = client_mcp.declaration_of(name='crm', url=url, owner=OWNER, tools=ALLOW)
    return declaration, client_mcp.module_name(declaration), client_mcp.source_of(declaration)


def _render(inputs, tmp_path, servers, *, allow=ALLOW, email_relay=False):
    spec, deploy = inputs
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'profile': 'act', 'tools': {'modules': sorted(servers)},
                                     'policy': {'roles': {'supervisor': ['connectors.write']},
                                                'approvals': {'connector.write': {'reviewers': {'role': 'supervisor'}}}},
                                     'mcp': {'crm': {'allow': allow}}})
    staging = tmp_path / 'staging-export'
    staging.mkdir(exist_ok=True)
    return spec, render_project(spec, deploy, (), client='crm-agent', audience='customer', channels=('authenticated_api',),
        staging=staging, client_mcp=servers, email_relay=email_relay,
        spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)))


def test_the_export_carries_the_server_module_and_the_key_name_and_go_live_reads_them(export_inputs, tmp_path):
    declaration, module, source = _server()
    spec, data = _render(export_inputs, tmp_path, {module: source})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.read(f'src/{module}/__init__.py').decode() == source
        assert 'AGENTOGAMI_SECRET_MCP_CRM_KEY=\n' in archive.read('.env.example').decode()
        report = json.loads(archive.read('export-report.json'))
        assert report['structural_ok'] is True, report['check']['validation']
        assert report['inventory']['client_mcp'] == [{'module': module, 'name': 'crm', 'url': 'https://mcp.crm.example/mcp',
                                                      'ref': 'mcp_crm_key', **OWNER}]
        assert 'mcp_crm_key' in report['inventory']['credential_refs']
        assert 'AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK=1' in report['operator_action']
        assert report['inventory']['connectors'] == [], 'the operator\'s own bindings are a different list'
        agent = json.loads(archive.read('agent.yaml'))
        assert agent['mcp']['crm']['allow']['change']['effect'] == 'write_unsafe'
        # the connector writes' one rule travels with it, so a delivered host can ask a reviewer
        assert 'connector.write' in agent['policy']['approvals']
        archive.extractall(tmp_path / 'unpacked')
        everything = b''.join(archive.read(name) for name in archive.namelist())
    assert SECRET.encode() not in everything
    assert load_client(tmp_path / 'unpacked', 'dev').spec == spec
    # Go live and the app read the same file: the key goes to the server's host only, under the owner the module names
    # (with the server's origin its card binds the key to, and the identity a key stored before must have passed)
    assert needs_of_zip(data) == (Need('mcp_crm_key', 'http', 'mcp', 'mcp.crm.example', test=False,
                                       owner=('client', 'tenant', 'owner'), origin='https://mcp.crm.example:443',
                                       version=client_mcp.identity_of(declaration)),)


@pytest.mark.parametrize('change', ['source', 'module', 'twice'])
def test_the_export_refuses_a_server_module_that_is_not_its_exact_generated_source(export_inputs, tmp_path, change):
    declaration, module, source = _server()
    if change == 'source':
        servers = {module: source.replace('mcp.crm.example', 'elsewhere.example')}
    elif change == 'module':
        servers = {client_mcp.PREFIX + '0' * 64: source}
    else:   # two modules for one server name are ambiguous: which URL would get the key?
        _, other, other_source = _server('https://mcp.other.example/mcp')
        servers = {module: source, other: other_source}
    with pytest.raises(ExportRefused):
        _render(export_inputs, tmp_path, servers)


def test_go_live_refuses_an_export_whose_report_and_files_disagree_about_its_servers(export_inputs, tmp_path):
    declaration, module, source = _server()
    spec, data = _render(export_inputs, tmp_path, {module: source})
    source_zip = zipfile.ZipFile(io.BytesIO(data))
    report = json.loads(source_zip.read('export-report.json'))
    report['inventory']['client_mcp'] = []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for item in source_zip.infolist():
            archive.writestr(item, json.dumps(report) if item.filename == 'export-report.json' else source_zip.read(item))
    with pytest.raises(CredentialRefused):
        needs_of_zip(buffer.getvalue())


def _kinded(**auth):
    declaration = client_mcp.declaration_of(name='crm', url='https://mcp.crm.example/mcp', owner=OWNER, tools=ALLOW, **auth)
    return declaration, client_mcp.module_name(declaration), client_mcp.source_of(declaration)


def test_a_header_key_server_is_exported_with_its_header_name_and_the_key_name_only(export_inputs, tmp_path):
    declaration, module, source = _kinded(auth_kind='header', header='X-Api-Key')
    spec, data = _render(export_inputs, tmp_path, {module: source})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        report = json.loads(archive.read('export-report.json'))
        assert 'AGENTOGAMI_SECRET_MCP_CRM_KEY=\n' in archive.read('.env.example').decode()
        everything = b''.join(archive.read(name) for name in archive.namelist())
    assert report['inventory']['client_mcp'] == [{'module': module, 'name': 'crm', 'url': 'https://mcp.crm.example/mcp',
                                                  'ref': 'mcp_crm_key', 'auth': 'header', 'header': 'X-Api-Key', **OWNER}]
    assert b'X-Api-Key' in everything and SECRET.encode() not in everything
    assert needs_of_zip(data) == (Need('mcp_crm_key', 'http', 'mcp', 'mcp.crm.example', test=False, owner=('client', 'tenant', 'owner'),
                                       origin='https://mcp.crm.example:443', version=client_mcp.identity_of(declaration)),)


def test_a_sign_in_server_is_exported_with_names_only_and_the_runbook_says_how_to_sign_in_on_the_delivered_host(export_inputs, tmp_path):
    declaration, module, source = _kinded(auth_kind='oauth', scope='read')
    spec, data = _render(export_inputs, tmp_path, {module: source})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        report = json.loads(archive.read('export-report.json'))
        env = archive.read('.env.example').decode()
        readme = archive.read('README.md').decode()
        everything = b''.join(archive.read(name) for name in archive.namelist())
    entry = report['inventory']['client_mcp'][0]
    assert 'Sign in to `crm`' in readme and 'AGENTOGAMI_PUBLIC_ORIGIN' in readme
    assert entry['auth'] == 'oauth' and entry['ref'] == 'mcp_crm_oauth'
    assert 'MCP_CRM_OAUTH' not in env and 'MCP_CRM_KEY' not in env                 # a sign-in is not a value to put in a file
    assert 'mcp_crm_oauth' not in report['inventory']['credential_refs']
    note = report['operator_action']
    assert 'AGENTOGAMI_PUBLIC_ORIGIN' in note and 'sign in' in note and 'key' in note
    assert b'access-' not in everything and b'refresh-' not in everything                  # no token anywhere
    with pytest.raises(CredentialRefused, match='OAuth'):
        needs_of_zip(data)


def test_only_this_platforms_go_live_export_lets_the_live_agent_ask_the_platform_for_its_sign_in(export_inputs, tmp_path):
    """Go live's export (the same flag as the email relay) says `relay: platform` for a signed-in server, so the served agent asks
    the platform for each token and Go live carries the sign-in with nothing sealed; a download has no such file, and a key server
    never gets one."""
    declaration, module, source = _kinded(auth_kind='oauth', scope='read')
    spec, data = _render(export_inputs, tmp_path, {module: source}, email_relay=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        relay = [name for name in archive.namelist() if name.endswith('.mcp.yaml')]
        assert relay and all(json.loads(archive.read(name)) == {'relay': 'platform'} for name in relay)
    assert needs_of_zip(data) == (Need('mcp_crm_oauth', 'mcp_oauth', 'mcp', 'mcp.crm.example', test=False, relayed=True,
                                       owner=('client', 'tenant', 'owner')),)
    key_declaration, key_module, key_source = _kinded(auth_kind='header', header='X-Api-Key')
    (tmp_path / 'keyed').mkdir()
    _, keyed = _render(export_inputs, tmp_path / 'keyed', {key_module: key_source}, email_relay=True)
    with zipfile.ZipFile(io.BytesIO(keyed)) as archive:
        assert not [name for name in archive.namelist() if name.endswith('.mcp.yaml')]
