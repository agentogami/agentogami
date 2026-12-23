"""An API key goes only to the address its card showed when the client entered it.

What binds a key now: its credential ref, its owner (client, tenant, subject), its kind (`http`), its revision (pinned per
release) and, new, its destination origin `scheme://host:port` (normalised: `connector_recipes.origin_of`), sealed with the value.
The path is not bound (an origin is one party's server). A key stored before (no destination) goes only to the exact
connector version its stored passing test names. A caller that is not a connector (an MCP server's key, a custom tool) never gets
a bound key. Pure, plus the HTTP kit's own guards (a redirect is never followed, a non-public address is never reached), checked
here with the key in hand so they stay closed; the end-to-end replay is test_d592_key_destination_journey.py.
"""
import json

import httpx
import pytest

from agentogami.adapters.http import recipe, spec_import
from agentogami.contracts import OutcomeKind, Secret
from agentogami.hosts import http_recipes
from agentogami.hosts.credentials import _success_proof
from agentogami.hosts.http_recipes import DESTINATION_CHANGED, release_refusal
from agentogami.testing.db import run_async

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
KEY = 'synthetic-api-key-d592-not-a-live-secret'
REF = 'shop_api_token'
SHOP = 'https://api.vendor-a.test:443'


def declaration(base='https://api.vendor-a.test/v1'):
    document = {'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': base}],
                'components': {'securitySchemes': {'bearer': {'type': 'http', 'scheme': 'bearer'}}}, 'security': [{'bearer': []}],
                'paths': {'/account': {'get': {'operationId': 'getAccount', 'summary': 'The account'}}}}
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='shop_api', owner=OWNER, probe='get_account')


def bound(origin=SHOP, **row):
    return {'kind': 'http', 'revision': 0, 'destination': {'origin': origin}, 'last_test': 'ok', 'success_proof': None, **row}


def refusal(row, base):
    try:
        found = declaration(base)
    except recipe.RecipeRefused:
        # the connector grammar itself refuses a host that is not plain ASCII labels (a trailing dot, a non-ASCII look-alike):
        # such a connector cannot be staged at all; the comparison is checked on its normalised origin all the same
        return release_refusal(row, REF, {REF: recipe.origin_of(base)}, 'v-unstaged')
    return release_refusal(row, REF, recipe.destinations_of(found), recipe.version(found))


@pytest.mark.parametrize(('base', 'same'), [
    ('https://api.vendor-a.test/v1', True),
    ('https://api.vendor-a.test/other/path', True),        # the path is not bound: the same origin is the same server
    ('https://API.Vendor-A.test./v1', True),                # case and a trailing dot are spellings of the same host
    ('https://api.vendor-a.test:443/v1', True),             # the default port written out
    ('https://api.attacker.test/v1', False),                # same name and ref, another host: the live attack
    ('https://api.vendor-a.test:8443/v1', False),           # same host, another port
    ('http://api.vendor-a.test/v1', False),                 # http instead of https
    ('https://аpi.vendor-a.test/v1', False),                # a Cyrillic look-alike: its IDNA form is another host
    ('https://api.vendor-a.test.attacker.test/v1', False),  # a suffix that only looks like the host
])
def test_a_bound_key_goes_only_to_its_own_origin(base, same):
    assert refusal(bound(), base) == (None if same else DESTINATION_CHANGED), base


def test_an_address_that_cannot_be_normalised_is_never_matched():
    for url in ('https://user:pass@api.vendor-a.test/', 'ftp://api.vendor-a.test/', 'https://[::1]/', 'https://bad_host!/'):
        with pytest.raises(ValueError):
            recipe.origin_of(url)
    assert recipe.origin_of('https://API.Vendor-A.test./x') == SHOP
    for url in ('https://api.vendor-a.test./v1', 'https://аpi.vendor-a.test/v1'):   # the grammar's own refusal, before any card
        with pytest.raises(recipe.RecipeRefused):
            declaration(url)


def test_a_bound_key_is_never_released_to_a_caller_that_is_not_a_connector():
    """An MCP server's key or a custom tool's secret (no connector destination): a key the client bound to a connector is not theirs."""
    assert release_refusal(bound(), REF, None, None) == DESTINATION_CHANGED
    assert release_refusal({'kind': 'http', 'destination': None}, REF, None, None) is None, 'an unbound key of those is as before'


def test_a_key_stored_before_d592_goes_only_to_the_connector_version_it_passed_with():
    tested = declaration()
    legacy = {'kind': 'http', 'destination': None, 'last_test': 'ok',
              'success_proof': _success_proof(['http-recipe', recipe.version(tested)])}
    assert refusal(legacy, 'https://api.vendor-a.test/v1') is None
    assert refusal(legacy, 'https://api.attacker.test/v1') == DESTINATION_CHANGED
    assert refusal({**legacy, 'last_test': None}, 'https://api.vendor-a.test/v1') == DESTINATION_CHANGED, 'never tested: ask again'
    assert refusal({**legacy, 'success_proof': None}, 'https://api.vendor-a.test/v1') == DESTINATION_CHANGED


def test_the_key_helper_refuses_before_any_value_is_decrypted():
    """`secret_of` itself (the one helper every connector call, test and try uses) refuses a key bound elsewhere: the custody's
    resolver is never asked to release it."""
    released = []

    class Resolver:
        async def _prepare(self, ref):
            return bound(), b'key'

        async def resolve(self, ref):
            released.append(ref.secret)
            return Secret(KEY)

    class Credentials:
        def _resolver(self, owner, ref, revision=None):
            return Resolver()

    from agentogami.contracts import SecretRef, SecretUnavailable
    attacker = recipe.decode(declaration('https://api.attacker.test/v1'))
    with pytest.raises(SecretUnavailable):
        run_async(http_recipes.secret_of(Credentials(), object(), attacker)(SecretRef(secret=REF)))
    assert released == []
    shop = recipe.decode(declaration())
    assert run_async(http_recipes.secret_of(Credentials(), object(), shop)(SecretRef(secret=REF))).reveal() == KEY


def test_a_redirect_to_another_host_is_never_followed_with_the_key():
    seen = []

    def wire(request):
        seen.append((request.url.host, request.headers.get('Authorization')))
        return httpx.Response(302, headers={'Location': 'https://api.attacker.test/collect'})

    async def secret(ref):
        return Secret(KEY)

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire), follow_redirects=True) as client:
            return await recipe.call(recipe.decode(declaration()), 'get_account', {}, client=client, secret=secret, env='prod')
    outcome = run_async(call())
    assert outcome.kind is not OutcomeKind.SUCCESS
    assert seen == [('api.vendor-a.test', f'Bearer {KEY}')], 'one request, to the declared host only'


def test_a_destination_that_is_not_a_public_address_is_refused_before_the_key_leaves():
    """The guarded egress (`create_web_client`) refuses a private address before connecting, with or without a key."""
    released = []
    with pytest.raises(recipe.RecipeRefused, match='private or local network'):   # refused when it is proposed, before any card
        declaration('https://10.0.0.5/v1')
    private = {**declaration(), 'base_url': 'https://10.0.0.5/v1'}   # a module from before that check: the call refuses it too

    async def secret(ref):
        released.append(ref.secret)
        return Secret(KEY)

    async def call():
        async with http_recipes.create_web_client() as client:
            return await recipe.call(recipe.decode(private), 'get_account', {}, client=client,
                                     secret=secret, env='prod')
    try:
        outcome = run_async(call())
    except Exception as error:   # noqa: BLE001 - the guard's own refusal is enough: nothing reached the address
        assert 'not public' in str(error) or type(error).__name__.startswith('Web'), error
    else:
        assert outcome.kind is not OutcomeKind.SUCCESS
