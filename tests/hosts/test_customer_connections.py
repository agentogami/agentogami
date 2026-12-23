"""An ordinary customer may connect their own system to an agent: an API, a remote MCP server or a database. The attacks.

The right is `credentials.write` in the deployment file's invite grant (clients/brain/deploy/prod.yaml); it is not `tools.execute`.
Every test here is an attack: the forbidden thing is refused, nothing was sent, and the refusal is recorded where the person or the
operator reads it (the tool's own result, the operation's row, the credential's last test, the refusal report). The go-live half is
test_customer_connections_golive.py; the journeys signed in with Google are test_customer_connections_journey.py.
"""
import json
import logging
import socket

import httpcore
import pytest

from agentogami.adapters.http import recipe, spec_import
from agentogami.adapters.http.web import create_web_client, literal_not_public
from agentogami.contracts import OutcomeKind, Secret, SpecRef, SpecRejected
from agentogami.hosts import http_recipes
from agentogami.hosts.http_recipes import RecipeTools
from agentogami.testing.db import run_async

ME = {'client_id': 'c1', 'tenant_id': 'mine', 'subject_id': 'mine'}
THEM = {'client_id': 'c1', 'tenant_id': 'theirs', 'subject_id': 'theirs'}
HOST = 'api.customer-shop.example'
PUBLIC, PRIVATE = '93.184.216.34', '10.0.0.7'
KEY = 'synthetic-customer-key-not-live'
NOT_PUBLIC = ('127.0.0.1', 'localhost', '10.0.0.7', '172.16.4.4', '192.168.1.10', '169.254.169.254', '100.64.0.1', '0.0.0.0',
              'metadata.google.internal')
REF = SpecRef(client_id='c1', name='ws_aaaaaaaaaaaa', version='1', spec_hash='0' * 64)


def _draft(base=f'https://{HOST}/v1', *, security=True):
    document = {'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': base}],
                'paths': {'/account': {'get': {'operationId': 'getAccount', 'summary': 'The account'}},
                          '/orders': {'post': {'operationId': 'createOrder', 'summary': 'Create an order', 'requestBody': {
                              'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'required': ['sku'],
                                  'properties': {'sku': {'type': 'string'}}}}}}}}}}
    if security:
        document.update(components={'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
                        security=[{'key': []}])
    return spec_import.from_openapi(json.dumps(document))


def _declaration(owner=ME, base=f'https://{HOST}/v1', **options):
    return recipe.declaration_of(_draft(base, **options), name='shop_api', owner=owner,
                                 operations=('get_account', 'create_order'), probe='get_account')


# ---- one customer's connection in another customer's agent -------------------------------------------------------------------

def _platform_recipes(owner_of_the_workspace):
    return RecipeTools(None, authority=None, env='prod', spec_owner=lambda name: owner_of_the_workspace)


def test_an_agent_cannot_be_put_together_with_another_customers_api_connection():
    """A connector module is a file named by a hash. Anyone who learns the name could list it in their own agent, and the key it
    sends is its owner's: so the spec's own owner is checked when the agent is put together, before any key is read. The refusal
    is the spec's own report, which the run records."""
    tools = recipe.http_recipe(_declaration(THEM))
    with pytest.raises(SpecRejected) as refused:
        _platform_recipes(('mine', 'mine')).bind(REF, tools)
    assert 'belongs to another person' in json.dumps(refused.value.report), refused.value.report
    with pytest.raises(SpecRejected):
        _platform_recipes(None).bind(REF, tools)           # a spec nobody owns: closed
    with pytest.raises(SpecRejected):
        _platform_recipes(('theirs', 'a colleague')).bind(REF, tools)     # another person of the same account
    assert len(_platform_recipes(('theirs', 'theirs')).bind(REF, tools)) == 2, 'the owner\'s own agent keeps it'
    assert len(RecipeTools(None, authority=None, env='prod').bind(REF, tools)) == 2, 'a delivered host is one account: as before'


def test_a_helper_uses_its_own_agents_connection_and_never_another_customers():
    """A helper (sub-agent) runs under a spec name of its own, made from its agent's: the owner is the agent's."""
    owners = {'ws_aaaaaaaaaaaa': ('mine', 'mine')}
    helper = SpecRef(client_id='c1', name='ws_aaaaaaaaaaaa.helper.order-checker', version='1', spec_hash='0' * 64)
    binder = RecipeTools(None, authority=None, env='prod', spec_owner=owners.get)
    assert len(binder.bind(helper, recipe.http_recipe(_declaration(ME)))) == 2
    with pytest.raises(SpecRejected) as refused:
        binder.bind(helper, recipe.http_recipe(_declaration(THEM)))
    assert 'belongs to another person' in json.dumps(refused.value.report)


def test_the_export_and_go_live_take_no_connection_of_another_customer(tmp_path):
    from agentogami.hosts.client_export import ExportRefused, connector_sources
    declaration = _declaration(THEM)
    module = recipe.module_name(declaration)
    (tmp_path / 'src' / module).mkdir(parents=True)
    (tmp_path / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    assert list(connector_sources(tmp_path, [module], owner=('c1', 'theirs', 'theirs'))) == [module]
    for stranger in (('c1', 'mine', 'mine'), ('c1', 'theirs', 'mine'), ('c2', 'theirs', 'theirs')):
        with pytest.raises(ExportRefused, match='belongs to another person'):
            connector_sources(tmp_path, [module], owner=stranger)


# ---- an address that is not public ------------------------------------------------------------------------------------------

@pytest.mark.parametrize('host', NOT_PUBLIC)
def test_an_api_on_a_private_address_is_refused_when_it_is_entered(host):
    with pytest.raises(recipe.RecipeRefused, match='private or local network'):
        _declaration(base=f'https://{host}/v1')
    with pytest.raises(recipe.RecipeRefused, match='private or local network'):   # where an OAuth client secret would go
        recipe.declaration_of(_draft(security=False), name='shop_api', owner=ME, operations=('get_account',), auth={
            'kind': 'oauth2_client_credentials', 'token_url': f'https://{host}/token'})


# 127.0.0.1 and 10.0.0.1 as the system's own resolver also reads them: one number, hex, octal, a short form, a trailing dot
ODD_SPELLINGS = ('2130706433', '0x7f000001', '0177.0.0.1', '127.1', '0x7f.1', '167772161', '10.0.0.1.', '2852039166')


@pytest.mark.parametrize('host', ODD_SPELLINGS)
def test_a_private_address_in_an_odd_spelling_is_refused_when_it_is_entered(host):
    """An API, an OAuth token address, an MCP server and a database: refused at the door, not first at the call."""
    from agentogami.adapters.http.mcp_guard import checked_mcp_url
    from agentogami.adapters.http.web import WebAddressRefused
    from agentogami.hosts.credential_routes import check_destination
    with pytest.raises(recipe.RecipeRefused):
        _declaration(base=f'https://{host}/v1')
    with pytest.raises(recipe.RecipeRefused):
        recipe.declaration_of(_draft(security=False), name='shop_api', owner=ME, operations=('get_account',), auth={
            'kind': 'oauth2_client_credentials', 'token_url': f'https://{host}/token'})
    with pytest.raises(WebAddressRefused):
        checked_mcp_url(f'https://{host}/mcp')
    with pytest.raises(ValueError):   # AddressNotPublic, or for the trailing dot the destination's own form check
        check_destination('postgresql', {'host': host, 'port': 5432, 'database': 'shop', 'schema': 'public', 'driver': 'postgresql'})


def test_a_name_that_only_looks_like_a_number_is_still_a_name():
    assert not literal_not_public('134744072')     # 8.8.8.8 as one number: public
    for name in ('api.example.com', '0xabc.com', 'dead.beef', '1.2.3.4.5', '365.example'):
        assert not literal_not_public(name), name


def test_a_site_local_address_is_not_public():
    assert literal_not_public('fec0::1')


class _Wire(httpcore.AsyncNetworkBackend):
    """What would leave the process: each address dialled and each byte written. Answers one fixed HTTP response."""

    def __init__(self, answer=b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}'):
        self.answer, self.dialled, self.written = answer, [], b''

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.dialled.append(host)
        return _Stream(self)


class _Stream(httpcore.AsyncNetworkStream):
    def __init__(self, wire):
        self.wire, self.left = wire, wire.answer

    async def read(self, max_bytes, timeout=None):
        out, self.left = self.left[:max_bytes], self.left[max_bytes:]
        return out

    async def write(self, data, timeout=None):
        self.wire.written += data

    async def aclose(self):
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self


class _Names:
    """DNS as the platform sees it, changed by the attacker between two calls."""

    def __init__(self, monkeypatch, *addresses):
        self.addresses = addresses
        real = socket.getaddrinfo

        def resolve(host, port, *args, **kwargs):
            if host != HOST:
                return real(host, port, *args, **kwargs)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, port)) for address in self.addresses]
        monkeypatch.setattr(socket, 'getaddrinfo', resolve)


class _Custody:
    """The owner's one stored key, bound to `origin`; `released` counts the decryptions."""

    def __init__(self, origin=f'https://{HOST}:443'):
        self.origin, self.released = origin, 0

    def _resolver(self, owner, ref, revision=None):
        custody = self

        class Resolver:
            async def _prepare(self, ref):
                return {'kind': 'http', 'revision': 0, 'destination': {'origin': custody.origin}, 'last_test': None}, b'key'

            async def resolve(self, ref):
                custody.released += 1
                return Secret(KEY)
        return Resolver()


class _Authority:
    async def current(self, *owner):
        from types import SimpleNamespace
        return SimpleNamespace(principal=SimpleNamespace(client_id=owner[0], tenant_id=owner[1], subject_id=owner[2]))


def _live(wire, custody=None):
    """The binder a live agent has: the platform's own guarded client; only the last dial is the test's."""
    return RecipeTools(custody or _Custody(), authority=_Authority(), env='prod',
                       client_factory=lambda **options: create_web_client(network_backend=wire, **options))


@pytest.mark.parametrize(('tool', 'args'), [('get_account', {}), ('create_order', {'sku': 'a'})], ids=['read', 'write'])
def test_a_name_that_becomes_private_after_go_live_is_refused_at_the_call_and_recorded_as_not_sent(monkeypatch, tool, args):
    """DNS rebinding. The name was public when the agent went live; the address is looked up and checked again on every call. The
    result says nothing was sent: for a write that is a certain answer, not an unknown one the client has to go and check."""
    names, wire = _Names(monkeypatch, PUBLIC), _Wire()
    found = recipe.decode(_declaration())
    live = _live(wire)
    answered = run_async(live.call(found, tool, args))
    assert answered.kind is OutcomeKind.SUCCESS and wire.dialled == [PUBLIC] and KEY.encode() in wire.written
    wire.written, wire.dialled = b'', []
    for addresses in ((PRIVATE,), ('127.0.0.1',), ('169.254.169.254',), (PUBLIC, PRIVATE)):
        names.addresses = addresses
        refused = run_async(live.call(found, tool, args))
        assert refused.kind is OutcomeKind.NO_EFFECT_FAILURE, (addresses, refused)
        assert refused.model_result['error'] == 'not_sent' and 'public' in refused.model_result['message'], refused.model_result
        assert KEY not in json.dumps(refused.model_result)
    assert wire.dialled == [] and wire.written == b'', 'nothing left the process'


def test_the_keys_test_refuses_a_name_that_resolves_to_a_private_address(monkeypatch):
    _Names(monkeypatch, PRIVATE)
    wire = _Wire()
    answered = run_async(http_recipes.probe(_with_environment(_Custody()), object(), 'shop_api_key', recipe.decode(_declaration()),
                                            client_factory=lambda **options: create_web_client(network_backend=wire, **options)))
    assert answered == {'ok': False, 'error': 'address_not_public'} and wire.dialled == []


def _with_environment(custody):
    custody._kernel = None
    return custody


def test_a_redirect_to_a_private_address_is_not_followed_and_the_key_stays_home(monkeypatch):
    _Names(monkeypatch, PUBLIC)
    wire = _Wire(b'HTTP/1.1 302 Found\r\nLocation: https://169.254.169.254/latest\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
    answered = run_async(_live(wire).call(recipe.decode(_declaration()), 'get_account', {}))
    assert answered.kind is OutcomeKind.NO_EFFECT_FAILURE and answered.model_result['status'] == 302, answered
    assert 'redirect' in answered.model_result['message'] and wire.dialled == [PUBLIC], 'one dial, to the address it was entered for'


def test_a_key_is_not_sent_to_another_host_than_the_one_it_was_entered_for(monkeypatch, caplog):
    """The Brain (or a page it read) proposes the same connection for another public host: the stored key stays where the card
    bound it, nothing is decrypted, and the refusal names the key and is the call's own recorded result."""
    _Names(monkeypatch, PUBLIC)
    wire, custody = _Wire(), _Custody(origin='https://api.other-shop.example:443')
    with caplog.at_level(logging.WARNING):
        refused = run_async(_live(wire, custody).call(recipe.decode(_declaration()), 'create_order', {'sku': 'a'}))
    assert refused.kind is OutcomeKind.NO_EFFECT_FAILURE and refused.model_result['error'] == 'destination_changed', refused
    assert 'entered for another address' in refused.model_result['message']
    assert custody.released == 0 and wire.dialled == [] and KEY not in caplog.text


# ---- the same rule for an MCP server and a database -------------------------------------------------------------------------

@pytest.mark.parametrize('host', NOT_PUBLIC)
def test_an_mcp_server_on_a_private_address_is_refused_when_it_is_entered(host):
    from agentogami.adapters.http.mcp_guard import checked_mcp_url
    from agentogami.adapters.http.web import WebAddressRefused
    with pytest.raises(WebAddressRefused):
        checked_mcp_url(f'https://{host}/mcp')


def test_an_mcp_servers_name_is_looked_up_and_checked_on_every_call(monkeypatch):
    """The client the MCP SDK gets on our platform and in a live agent (the private-network flag off): the same name, public for
    the first request and private for the second."""
    from agentogami.adapters.http import mcp_guard
    from agentogami.adapters.http.web import WebAddressRefused
    names, wire = _Names(monkeypatch, PUBLIC), _Wire()
    monkeypatch.setattr(mcp_guard.httpcore, 'AnyIOBackend', lambda: wire)

    async def scenario():
        async with mcp_guard.mcp_client_factory()(headers={'Authorization': 'Bearer ' + KEY}) as client:
            assert (await client.post(f'https://{HOST}/mcp', json={})).status_code == 200
            wire.written, wire.dialled = b'', []
            for address in (PRIVATE, '127.0.0.1', '169.254.169.254'):
                names.addresses = (address,)
                with pytest.raises(WebAddressRefused):
                    await client.post(f'https://{HOST}/mcp', json={})
    run_async(scenario())
    assert wire.dialled == [] and wire.written == b''


@pytest.mark.parametrize('engine', ['postgresql', 'mysql'])
def test_a_databases_name_is_looked_up_and_checked_in_every_session(monkeypatch, engine):
    """The driver a live agent uses (never `dev`): the name is public for the first session and private for the next. No dial, no
    login sent, and the refusal is the result the credential's last test keeps."""
    import psycopg
    from agentogami.adapters.sql import SqlBinding, SqlDestination, SqlHelper
    from agentogami.adapters.sql.mysql import MySQLDriver
    from agentogami.adapters.sql.postgres import PostgresDriver
    from agentogami.contracts import Principal, PrincipalKind, SecretRef
    dialled = []

    async def connect(**kwargs):
        dialled.append(kwargs['hostaddr'])
        raise RuntimeError('no server')

    def dial(sock, address):
        dialled.append(address[0])
        raise OSError('no server')
    who = Principal(client_id='c1', tenant_id='mine', subject_id='mine', kind=PrincipalKind.USER, scopes=frozenset())
    port = 5432 if engine == 'postgresql' else 3306
    binding = SqlBinding(who.client_id, who.tenant_id, who.subject_id, SecretRef(secret='db'), 'v1',
                         SqlDestination(HOST, port, 'shop', 'shop', engine))

    class Secrets:
        async def resolve(self, ref):
            return Secret(json.dumps({'user': 'reader', 'password': KEY}))

    async def allowed(*args, **kwargs):
        return True
    names = _Names(monkeypatch, PUBLIC)
    helper = SqlHelper(binding=binding, secrets=Secrets(), driver=PostgresDriver() if engine == 'postgresql' else MySQLDriver(),
                       authorize_metadata=allowed, authorize_rows=allowed)
    monkeypatch.setattr(psycopg.AsyncConnection, 'connect', connect)
    if engine == 'mysql':
        monkeypatch.setattr(socket.socket, 'connect', dial)
    assert not run_async(helper.probe(who)).ok
    assert dialled and set(dialled) == {PUBLIC}, dialled
    dialled.clear()
    for address in (PRIVATE, '169.254.169.254'):
        names.addresses = (address,)
        refused = run_async(helper.probe(who))
        assert not refused.ok and refused.error in ('database_address_not_public', 'database_unavailable'), refused
        assert KEY not in repr(refused)
    assert dialled == []
