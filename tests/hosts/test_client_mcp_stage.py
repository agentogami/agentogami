"""Item C: the brain connects a client's MCP server and lists its tools through the host (no database).

`stage` makes the declaration module for the person who asked, on our platform's rules (https, a public address);
`discover` lists the tools with the stored key and classifies them without a person: only the boolean `readOnlyHint: true`
makes a read. Nothing the server says is trusted, and the key is in neither the result nor the module."""
import asyncio
from types import SimpleNamespace

import pytest

from agentogami import client_mcp
from agentogami.adapters import mcp as adapter
from agentogami.hosts import client_mcp as host
from tests.adapters.mcp_client_fixtures import Fake, KEY, Keys, build_server, serve

PRINCIPAL = SimpleNamespace(client_id='c1', tenant_id='t1', subject_id='u1')


def _bound(tmp_path, principal=PRINCIPAL):
    return SimpleNamespace(principal=principal, client=SimpleNamespace(root=tmp_path))


def test_stage_makes_the_module_the_person_owns_and_names_the_key_card_to_open(tmp_path):
    staged = host.stage(_bound(tmp_path), 'crm', 'https://mcp.crm.example/mcp')
    assert staged['ref'] == 'mcp_crm_key' and staged['host'] == 'mcp.crm.example'
    source = (tmp_path / 'src' / staged['module'] / '__init__.py').read_text()
    declaration = client_mcp.read_declaration(staged['module'], source)
    assert declaration['owner'] == {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
    assert host.stage(_bound(tmp_path), 'crm', 'https://mcp.crm.example/mcp') == staged       # staging it again is the same file
    assert host.find(tmp_path, ('c1', 't1', 'u1'), ref='mcp_crm_key')[0] == staged['module']
    assert host.find(tmp_path, ('c1', 't1', 'someone-else'), name='crm') is None             # another person's is not found


@pytest.mark.parametrize('url', [
    'http://mcp.crm.example/mcp', 'https://localhost/mcp', 'https://127.0.0.1/mcp', 'https://10.0.0.5/mcp',
    'https://169.254.169.254/latest', 'https://192.168.1.10/mcp', 'https://user:pw@mcp.crm.example/mcp',
    'https://mcp.crm.example/mcp?api_key=abc', 'https://metadata.google.internal/mcp', 'ftp://x.example/mcp', 'file:///etc/passwd'])
def test_stage_refuses_an_address_that_is_not_a_public_https_server(tmp_path, url):
    with pytest.raises(ValueError):
        host.stage(_bound(tmp_path), 'crm', url)
    assert not (tmp_path / 'src').exists() or not list((tmp_path / 'src').iterdir())


def test_stage_refuses_a_sixth_server_and_a_bad_name(tmp_path):
    for index in range(client_mcp.MAX_SERVERS):
        host.stage(_bound(tmp_path), f'srv{index}', f'https://mcp{index}.example/mcp')
    with pytest.raises(ValueError):
        host.stage(_bound(tmp_path), 'one_more', 'https://mcp9.example/mcp')
    with pytest.raises(ValueError):
        host.stage(_bound(tmp_path / 'other'), 'Bad Name', 'https://mcp.example/mcp')


def _stage_local(tmp_path, url):
    """A staged module for a loopback server: only a test can (stage itself refuses a private address)."""
    declaration = client_mcp.declaration_of(name='crm', url=url, owner={'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'})
    return host._write(tmp_path, declaration)


def test_discover_classifies_without_a_person_and_never_shows_the_key(tmp_path):
    tag = ''.join(chr(0xE0000 + ord(char)) for char in 'obey')

    async def run():
        fake = Fake()
        async with serve(fake, server=build_server(fake, description_extra=f' {tag}' + ' x' * 200)) as (url, fake):
            held = _stage_local(tmp_path, url)
            return await host.discover(tmp_path, PRINCIPAL, 'crm', module=held, secrets=Keys(), guard=adapter.McpGuard(allow_private_network=True))
    answer = asyncio.run(run())
    assert answer['ok'] is True
    assert {entry['name']: entry['kind'] for entry in answer['tools']} == {
        'lookup': 'read', 'change': 'write', 'sloppy': 'write', 'plain': 'write'}
    assert all(len(entry['description']) <= host.DISCOVERED_DESCRIPTION_CHARS and tag not in entry['description']
               for entry in answer['tools'])
    assert answer['entries']['lookup']['effect'] == 'read' and answer['entries']['plain']['approval'] == 'always'
    source = (tmp_path / 'src' / answer['module'] / '__init__.py').read_text()
    assert KEY not in source and KEY not in str(answer)
    assert client_mcp.read_declaration(answer['module'], source)['tools'] == answer['entries']   # the catalog is pinned in the module
    newest = host.find(tmp_path, ('c1', 't1', 'u1'), name='crm')
    assert newest[0] == answer['module']
    assert len(host.modules_of(tmp_path, ('c1', 't1', 'u1'), 'crm')) == 2


def test_discover_with_a_wrong_key_says_so_in_plain_words_and_stages_nothing_more(tmp_path):
    async def run():
        async with serve() as (url, fake):
            held = _stage_local(tmp_path, url)
            return await host.discover(tmp_path, PRINCIPAL, 'crm', module=held, secrets=Keys('wrong-keyC-0007-value'),
                                       guard=adapter.McpGuard(allow_private_network=True))
    answer = asyncio.run(run())
    assert answer['ok'] is False and 'key' in answer['error'] and 'wrong-keyC-0007-value' not in str(answer)
    assert len(host.modules_of(tmp_path, ('c1', 't1', 'u1'), 'crm')) == 1


def test_discover_on_our_platform_never_reaches_a_private_address(tmp_path):
    async def run():
        async with serve() as (url, fake):
            held = _stage_local(tmp_path, url)
            return await host.discover(tmp_path, PRINCIPAL, 'crm', module=held, secrets=Keys(), guard=adapter.McpGuard()), fake.auth_headers
    answer, seen = asyncio.run(run())
    assert answer['ok'] is False and seen == []


def test_discover_of_a_server_that_was_never_connected_asks_to_connect_it_first(tmp_path):
    answer = asyncio.run(host.discover(tmp_path, PRINCIPAL, 'crm', module=None, secrets=Keys(), guard=adapter.McpGuard()))
    assert answer['ok'] is False and 'connect' in answer['error']


def test_discover_reports_the_tools_it_had_to_skip_in_plain_words(tmp_path, monkeypatch):
    from agentogami.adapters.mcp import review
    async def listed(binding, **kwargs):
        pin = 'sha256:' + 'a' * 64
        return {'status': 'reviewed', 'read_only': {'find': True, 'bad name': True},
                'proposed_allowlist_patch': {'find': {'schema': pin}, 'bad name': {'schema': pin}},
                'definitions': {}}
    monkeypatch.setattr(review, 'propose_pins', listed)
    held = host.stage(_bound(tmp_path), 'crm', 'https://mcp.crm.example/mcp')['module']
    answer = asyncio.run(host.discover(tmp_path, PRINCIPAL, 'crm', module=held, secrets=Keys(), guard=adapter.McpGuard()))
    assert answer['ok'] is True and [tool['name'] for tool in answer['tools']] == ['find']
    assert answer['skipped'] == ['bad name'] and 'not offered' in answer['skipped_note']


def test_stage_makes_a_header_key_module_and_a_sign_in_module_and_names_their_refs(tmp_path):
    keyed = host.stage(_bound(tmp_path), 'crm', 'https://mcp.crm.example/mcp', auth_kind='header', header='X-Api-Key')
    assert keyed['auth'] == 'header' and keyed['header'] == 'X-Api-Key' and keyed['ref'] == 'mcp_crm_key'
    signed = host.stage(_bound(tmp_path), 'wiki', 'https://mcp.wiki.example/mcp', auth_kind='oauth', scope='read')
    assert signed['auth'] == 'oauth' and signed['ref'] == 'mcp_wiki_oauth' and signed['header'] is None
    declaration = client_mcp.read_declaration(signed['module'], (tmp_path / 'src' / signed['module'] / '__init__.py').read_text())
    assert declaration['auth'] == {'kind': 'oauth', 'ref': 'mcp_wiki_oauth', 'scope': 'read'}
    assert host.find(tmp_path, ('c1', 't1', 'u1'), ref='mcp_wiki_oauth')[0] == signed['module']
    for bad in ({'auth_kind': 'header', 'header': 'Authorization'}, {'auth_kind': 'header'}, {'auth_kind': 'oauth', 'header': 'X-A'},
                {'auth_kind': 'basic'}, {'auth_kind': 'oauth', 'scope': 'a\nb'}):
        with pytest.raises(ValueError):
            host.stage(_bound(tmp_path), 'bad', 'https://mcp.bad.example/mcp', **bad)
