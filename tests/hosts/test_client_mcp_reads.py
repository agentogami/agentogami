"""The Brain names which tools of a connected MCP server only read, and which of those a website visitor may ask for.

Most public servers send no `readOnlyHint`, so every tool of theirs counted as a write and waited for a click, a plain question
too. The names go into the listing's own declaration (content-addressed, part of the build the client approves), apart from the
server's hint, so the record says who said it. The server is a real FastMCP app on loopback."""
import asyncio

import pytest
from fastmcp import FastMCP
from pydantic import ValidationError

from agentogami import client_mcp
from agentogami.adapters import mcp as adapter
from agentogami.contracts import AgentSpec, Principal, PrincipalKind
from agentogami.hosts import client_mcp as host
from brain.connector_drafts import ConnectorArgs
from tests.adapters.mcp_client_fixtures import Fake, change_plain, serve
from tests.hosts.test_client_mcp_no_login import NoKeys, _open
from tests.hosts.test_client_mcp_stage import PRINCIPAL
from tests.hosts.test_lean_plugins import owned, page, rigs  # noqa: F401  (fixtures)

LOCAL = adapter.McpGuard(allow_private_network=True)
WHO = ('c1', 't1', 'u1')


def _listing(tmp_path, *calls, server=None, between=None):
    """The answers of `calls` (each the keyword arguments of one listing) against one running server without a login."""
    async def run():
        fake, answers = Fake(), []
        async with serve(fake, require_key=False, server=server) as (url, fake):
            host._write(tmp_path, _open(url))
            for index, names in enumerate(calls):
                if index and between is not None:
                    between(fake)
                answers.append(await host.discover(tmp_path, PRINCIPAL, 'docs', secrets=NoKeys(), guard=LOCAL, **names))
        return answers
    return asyncio.run(run())


def _kinds(answer):
    return {tool['name']: tool['kind'] for tool in answer['tools']}


def test_a_named_tool_becomes_a_read_and_the_declaration_says_the_client_said_so(tmp_path):
    first, named = _listing(tmp_path, {}, {'reads': ['plain'], 'public': ['plain', 'lookup']})
    assert _kinds(first) == {'lookup': 'read', 'change': 'write', 'sloppy': 'write', 'plain': 'write'}
    assert named['ok'] is True, named
    assert _kinds(named) == {'lookup': 'read', 'change': 'write', 'sloppy': 'write', 'plain': 'read'}
    assert {tool['name']: tool.get('public') for tool in named['tools']} == {
        'lookup': True, 'change': None, 'sloppy': None, 'plain': True}
    declared = client_mcp.read_declaration(named['module'],
                                           (tmp_path / 'src' / named['module'] / '__init__.py').read_text())['tools']
    assert declared == named['entries']
    assert declared['plain']['client_read'] is True and 'client_read' not in declared['lookup']
    assert declared['change'] == first['entries']['change'], 'every other tool asks, as before'
    assert named['module'] != first['module'], 'the list is part of what the client approves'


def test_each_listing_says_the_whole_list_and_the_newest_one_is_found_again(tmp_path):
    first, named, again = _listing(tmp_path, {}, {'reads': ['plain']}, {})
    assert _kinds(again)['plain'] == 'write' and again['module'] == first['module'], 'a list that is not said again is gone'
    assert host.find(tmp_path, WHO, name='docs')[0] == first['module'], 'the newest listing is the one in use, also when its file is older'


@pytest.mark.parametrize('names, said', [
    ({'reads': ['plan']}, 'no tool named'),                                     # not a tool of the server
    ({'public': ['plain']}, 'reads'),                                           # public, and nobody said it reads
    ({'public': ['change'], 'reads': ['plain']}, 'reads'),
    ({'reads': ['sloppy']}, 'itself says')])                                    # the server says it is not a read
def test_attack_a_name_the_rule_does_not_cover_is_refused_in_plain_words_and_nothing_is_staged(tmp_path, names, said):
    first, refused = _listing(tmp_path, {}, names)
    assert refused['ok'] is False and said in refused['error'], refused
    assert len(host.modules_of(tmp_path, WHO, 'docs')) == 2, 'the address and the first listing, nothing more'


def test_attack_a_server_that_calls_its_tool_destructive_is_believed(tmp_path):
    server = FastMCP('client-d')

    @server.tool(annotations={'destructiveHint': True}, description='Search the archive.')
    async def sweep(thing: str) -> str:
        return thing
    first, refused = _listing(tmp_path, {}, {'reads': ['sweep']}, server=server)
    assert refused['ok'] is False and 'sweep' in refused['error'] and 'itself says' in refused['error']


def test_attack_a_tool_is_named_only_after_its_listing_was_read(tmp_path):
    [blind] = _listing(tmp_path, {'reads': ['plain']})
    assert blind['ok'] is False and 'without reads' in blind['error'], blind


def test_attack_a_tool_that_changed_since_its_listing_was_read_is_not_named_as_a_read(tmp_path):
    first, refused = _listing(tmp_path, {}, {'reads': ['plain']},
                              between=lambda fake: change_plain(fake, 'Deletes a thing for good.'))
    assert refused['ok'] is False and 'plain' in refused['error'] and 'changed' in refused['error'], refused


def test_a_long_description_is_shown_far_enough_to_choose_by_and_says_that_it_was_cut(tmp_path):
    server = FastMCP('client-e')

    @server.tool(description='Finds an order. ' + 'It reads the archive. ' * 12 + 'Then it deletes the order.')
    async def find(thing: str) -> str:
        return thing

    @server.tool(description='x' * 5000)
    async def long(thing: str) -> str:
        return thing
    [answer] = _listing(tmp_path, {}, server=server)
    shown = {tool['name']: tool['description'] for tool in answer['tools']}
    assert shown['find'].endswith('deletes the order.'), shown['find']
    assert len(shown['long']) == host.DISCOVERED_DESCRIPTION_CHARS and shown['long'].endswith('\u2026')


# what the Brain says, and what the draft holds --------------------------------------------------------------------------------

def _listed(**named):
    pins = {tool: 'sha256:' + mark * 64 for tool, mark in (('faq', '1'), ('orders', '2'), ('book', '3'))}
    entries = client_mcp.classify('docs', pins, {}, client_reads=frozenset(named.get('reads', ())),
                                  public=frozenset(named.get('public', ())))
    return {'ok': True, 'name': 'docs', 'module': 'agentogami_mcp_' + ('b' if named else 'a') * 64, 'entries': entries,
            'tools': [{'name': tool, 'kind': 'read' if entry['effect'] == 'read' else 'write',
                       **({'public': True} if entry.get('public') else {}), 'description': ''} for tool, entry in entries.items()]}


def test_the_draft_holds_the_named_reads_and_its_spec_only_the_plain_entries(rigs):
    rig, _ = rigs
    rig.propose_connector('c1', name='docs', source='mcp', text='https://mcp.example.com/mcp', auth={'kind': 'none'})
    plain = rig.propose_connector('c2', discovered=_listed(), name='docs', source='mcp_discover', text='x')
    assert 'reads' in plain['note'] and 'public' in plain['note'], 'the listing says how to name them'
    named = {'reads': ['faq', 'orders'], 'public': ['faq']}
    said = rig.propose_connector('c3', discovered=_listed(**named), name='docs', source='mcp_discover', text='x', **named)
    assert said['ok'] is True, said
    batch = rig.batch('b1', {'op': 'set_purpose', 'text': 'Answer questions.', 'evidence': page('instructions.md')},
                      {'op': 'add_mcp_server', 'name': 'docs', 'evidence': page('plugins/docs.yaml')})
    assert batch['ok'] is True, batch
    spec = rig.draft().spec
    allow = spec['mcp']['docs']['allow']
    assert {tool: (entry['effect'], tuple(entry['scopes'])) for tool, entry in allow.items()} == {
        'faq': ('read', ('visitor.read',)), 'orders': ('read', ('tools.read',)), 'book': ('write_unsafe', ('connectors.write',))}
    assert not any({'client_read', 'public'} & set(entry) for entry in allow.values())
    assert spec['tools']['modules'] == [_listed(**named)['module']], 'the module that says who named them'


@pytest.mark.parametrize('source, text', [('mcp', 'https://mcp.example.com/mcp'), ('openapi', '{}'), ('curl', 'curl x')])
def test_attack_the_names_are_taken_only_with_the_listing_of_a_server(source, text):
    """Not with an address nobody listed, and not for a web API (its reads are its GETs)."""
    for names in ({'reads': ['faq']}, {'public': ['faq']}):
        with pytest.raises(ValidationError):
            ConnectorArgs.model_validate({'name': 'docs', 'source': source, 'text': text, **names})
    assert ConnectorArgs.model_validate({'name': 'docs', 'source': 'mcp_discover', 'text': 'x', 'reads': ['faq']}).reads == ['faq']


def test_attack_no_design_operation_makes_a_read_of_a_tool():
    """The one place that says a tool reads is the listing (`propose_connector source mcp_discover`), whose module the build card binds."""
    from brain.designer_ops import AddMcpServer
    for extra in ({'reads': ['book']}, {'public': ['faq']}, {'effect': 'read'}):
        with pytest.raises(ValidationError):
            AddMcpServer.model_validate({'op': 'add_mcp_server', 'name': 'docs', 'evidence': page('x'), **extra})
    AddMcpServer.model_validate({'op': 'add_mcp_server', 'name': 'docs', 'evidence': page('x')})


# who holds the scope of a public read ------------------------------------------------------------------------------------------

STAFF, NEWCOMER = {'visitor.read', 'tools.read'}, frozenset({'tools.read', 'workspace.build'})


def _served_spec(*, public=(), audience='customer'):
    from tests.hosts.test_golive_visitor import shop_spec
    entries = _listed(reads=['faq', 'orders'], public=list(public))['entries']
    raw = shop_spec(audience).model_dump(mode='json')
    raw.update(capabilities={}, mcp={'docs': {'allow': {tool: client_mcp.allow_entry(entry) for tool, entry in entries.items()}}},
               policy={'roles': {'client': ['tools.read', 'visitor.read'], 'viewer': ['tools.read']}})
    return AgentSpec.model_validate(raw)


def test_a_visitor_holds_the_read_scope_only_when_the_build_has_a_public_read_and_never_tools_read():
    from agentogami.hosts.client_export import visitor_scopes
    assert visitor_scopes(_served_spec(public=['faq']), {}, {}) == ['visitor.read']
    assert visitor_scopes(_served_spec(), {}, {}) == [], 'reads nobody marked public stay for staff'


def test_whoever_serves_or_tries_the_agent_may_ask_what_a_visitor_may():
    """The scope is the visitor's; the client's staff, their keys, the self-test's person and the owner in "Try it here" hold it too,
    each through the agent's own role ceiling, and only for an agent that has such a read."""
    from agentogami.hosts import golive_deployer, owner_access
    from agentogami.hosts.builder_runs import as_builder
    from agentogami.hosts.client_export import served_grants
    from agentogami.kernel.policy.authority import CurrentIdentity
    for grant in (golive_deployer.STAFF_SCOPES, owner_access.STAFF_SCOPES, owner_access.KEY_SCOPES):
        assert STAFF <= set(grant)

    def person(scopes=NEWCOMER, roles=('client',), kind=PrincipalKind.USER):
        return CurrentIdentity(Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=kind, scopes=scopes), frozenset(roles),
                               client_staff=False)
    public, plain = _served_spec(public=['faq']), _served_spec()
    assert served_grants(public) == {'visitor.read'} and served_grants(plain) == frozenset()
    assert as_builder(public, person()).principal.scopes == NEWCOMER | {'visitor.read'}
    for spec, who in ((plain, person()), (public, person(frozenset({'tools.read'}))), (public, person(roles=('viewer',))),
                      (public, person(kind=PrincipalKind.SERVICE))):
        assert as_builder(spec, who) is who, 'no such read, a person who may not build, a role without it, not a person'


# the build card ---------------------------------------------------------------------------------------------------------------

def test_the_card_says_per_connection_what_runs_what_asks_and_what_visitors_can_ask(tmp_path):
    """From the build's own allowlist and the server's declaration, so it is what the approval binds; nothing the Brain says is on it."""
    from agentogami.hosts.build_checks import connection_tools
    entries = _listed(reads=['faq', 'orders'], public=['faq'])['entries']
    module = host._write(tmp_path, _open(tools=entries))
    spec = {'tools': {'modules': [module]}, 'mcp': {
        'docs': {'allow': {tool: client_mcp.allow_entry(entry) for tool, entry in entries.items()}},
        'theirs': {'allow': {'x': {'effect': 'read', 'scopes': ['tools.read']}}}}}        # the operator's own server: not the client's
    [said] = connection_tools({'spec': spec}, tmp_path, 'customer')
    assert said == {'connection': 'docs', 'runs': ['faq', 'orders'], 'asks': ['book'], 'visitors': ['faq']}
    [team] = connection_tools({'spec': spec}, tmp_path, 'internal')
    assert team == {'connection': 'docs', 'runs': ['faq', 'orders'], 'asks': ['book']}, 'an agent for the team has no visitors'
    del spec['mcp']['docs']['allow']['book']
    assert connection_tools({'spec': spec}, tmp_path, 'internal')[0]['asks'] == [], 'only the tools the build holds'
    assert connection_tools({'spec': {'tools': {'modules': []}, 'mcp': {}}}, None, 'customer') == []
