"""W7a (B1-02, (1), (2)): a connector the brain drafts from OpenAPI or curl becomes read tools of the HTTP kit.

The declaration is data in a content-addressed module (the kept-query pattern, adapters/sql/kept.py); its tools send the
client's key host-side, and neither the key nor the token reaches a result, an error or the model's arguments."""
from __future__ import annotations

import json

import httpx
import pytest

from agentogami.adapters.http import recipe, spec_import
from agentogami.contracts import ApprovalNever, EffectClass, OutcomeKind, Secret
from agentogami.testing.db import run_async

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
KEY = 'synthetic-api-key-w7a-not-a-live-secret'

OPENAPI = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'},
    'servers': [{'url': 'https://api.example.com/v1'}],
    'components': {'securitySchemes': {'bearer': {'type': 'http', 'scheme': 'bearer'}}},
    'security': [{'bearer': []}],
    'paths': {
        '/account': {'get': {'operationId': 'getAccount', 'summary': 'The account the key belongs to'}},
        '/orders/{orderId}': {'get': {'operationId': 'getOrder', 'summary': 'One order by its number',
            'parameters': [{'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}},
                           {'name': 'expand', 'in': 'query', 'schema': {'type': 'string'}}]}},
        '/orders': {'post': {'operationId': 'createOrder', 'requestBody': {'content': {'application/json': {
            'schema': {'type': 'object', 'properties': {'sku': {'type': 'string'}}}}}}}},
    },
}


def _declaration(**changes):
    draft = spec_import.from_openapi(json.dumps(OPENAPI))
    return recipe.declaration_of(draft, name='shop_api', owner=OWNER, **{'probe': 'get_account', **changes})


def test_an_openapi_draft_becomes_read_tools_that_send_the_key_host_side(caplog):
    declaration = _declaration()
    module = recipe.module_name(declaration)
    assert module.startswith('agentogami_conn_') and len(module) == len('agentogami_conn_') + 64
    assert recipe.refs_of(declaration) == ('shop_api_token',)
    tools = {tool.spec.name: tool for tool in recipe.read_source(module, recipe.source_of(declaration))}
    # a write is a tool of a recipe only when it is named (WR1): by default only the reads are staged
    assert set(tools) == {'get_account', 'get_order'}
    order = tools['get_order']
    assert order.spec.effect is EffectClass.READ and isinstance(order.spec.approval, ApprovalNever)
    assert order.spec.untrusted and order.spec.scopes == frozenset({'tools.read'})
    assert 'One order by its number' in order.fn.__doc__ and order.spec.timeout_s == recipe.TOOL_TIMEOUT_S
    schema = order.spec.input_model.model_json_schema()
    assert set(schema['properties']) == {'order_id', 'expand'} and schema['required'] == ['order_id']
    assert not any(word in json.dumps(schema) for word in ('token', 'secret', 'Authorization', 'api.example.com'))

    seen = []

    def wire(request):
        seen.append(request)
        return httpx.Response(200, json={'id': 42, 'echo': request.headers['Authorization']})

    async def secret(ref):
        assert ref.secret == 'shop_api_token'
        return Secret(KEY)

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return await recipe.call(recipe.decode(declaration), 'get_order', {'order_id': 42, 'expand': None},
                                     client=client, secret=secret, env='prod')

    outcome = run_async(call())
    [request] = seen
    assert request.method == 'GET' and str(request.url) == 'https://api.example.com/v1/orders/42'
    assert request.headers['Authorization'] == 'Bearer ' + KEY
    assert outcome.kind is OutcomeKind.SUCCESS and outcome.model_result['status'] == 200
    assert outcome.model_result['body']['id'] == 42
    assert KEY not in json.dumps(outcome.model_dump(mode='json')) + caplog.text


def test_a_changed_or_renamed_source_is_refused_before_anything_runs():
    declaration = _declaration()
    module, source = recipe.module_name(declaration), recipe.source_of(declaration)
    other = recipe.module_name(_declaration(probe=None))
    with pytest.raises(ValueError):
        recipe.read_source(module, source.replace('api.example.com', 'evil.example.com'))
    with pytest.raises(ValueError):
        recipe.read_source(other, source)
    with pytest.raises(ValueError):
        recipe.read_source(module, source + "\n__import__('os').system('true')\n")


@pytest.mark.parametrize('case', ['probe-needs-arguments', 'unknown-operation', 'write-with-a-form-body', 'two-keys'])
def test_a_draft_the_kit_cannot_send_honestly_is_refused_with_a_plain_reason(case):
    if case == 'probe-needs-arguments':
        call = lambda: _declaration(probe='get_order')
    elif case == 'unknown-operation':
        call = lambda: _declaration(operations=('get_invoice',))
    elif case == 'write-with-a-form-body':
        # WR1: a named write is a write tool (tests/adapters/test_http_recipe_write_tools.py); one whose body is not a JSON
        # object cannot be sent honestly
        document = json.loads(json.dumps(OPENAPI))
        document['paths']['/orders']['post']['requestBody'] = {'content': {'application/x-www-form-urlencoded': {
            'schema': {'type': 'object', 'properties': {'sku': {'type': 'string'}}}}}}
        draft = spec_import.from_openapi(json.dumps(document))
        call = lambda: recipe.declaration_of(draft, name='shop_api', owner=OWNER, probe='get_account',
                                             operations=('get_account', 'create_order'))
    else:
        draft = spec_import.from_curl("curl -H 'X-Api-Key: plantedOne' -H 'X-Shop-Token: plantedTwo' https://api.example.com/v1/me")
        call = lambda: recipe.declaration_of(draft, name='shop_api', owner=OWNER, probe=None)
    with pytest.raises(recipe.RecipeRefused) as refused:
        call()
    assert str(refused.value) and 'planted' not in str(refused.value)


def test_oauth2_client_credentials_is_drafted_from_openapi_and_from_the_brains_choice():
    document = json.loads(json.dumps(OPENAPI))
    document['components']['securitySchemes'] = {'oauth': {'type': 'oauth2', 'flows': {'clientCredentials': {
        'tokenUrl': 'https://login.example.com/oauth/token', 'scopes': {'orders.read': 'read orders'}}}}}
    document['security'] = [{'oauth': ['orders.read']}]
    drafted = recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='shop_api', owner=OWNER,
                                    probe='get_account')
    assert drafted['auth'] == {'kind': 'oauth2_client_credentials', 'token_url': 'https://login.example.com/oauth/token',
                               'client_id': 'shop_api_client_id', 'client_secret': 'shop_api_client_secret',
                               'scope': 'orders.read'}
    chosen = _declaration(auth={'kind': 'oauth2_client_credentials', 'token_url': 'https://login.example.com/token'})
    assert chosen['auth']['client_id'] == 'shop_api_client_id' and chosen['auth']['scope'] is None
    assert recipe.refs_of(chosen) == ('shop_api_client_id', 'shop_api_client_secret')
    assert recipe.hosts_of(chosen) == {'shop_api_client_id': 'login.example.com', 'shop_api_client_secret': 'login.example.com'}


def test_the_probe_is_one_get_with_the_stored_key_and_passes_only_on_2xx():
    declaration = _declaration()
    answers = [httpx.Response(200, json={'name': 'Shop'}), httpx.Response(401, json={'error': KEY})]
    seen = []

    def wire(request):
        seen.append(request)
        return answers.pop(0)

    async def secret(ref):
        return Secret(KEY)

    async def probe():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return [await recipe.probe(recipe.decode(declaration), client=client, secret=secret, env='prod')
                    for _ in range(2)]

    passed, failed = run_async(probe())
    assert [request.method + ' ' + str(request.url) for request in seen] == ['GET https://api.example.com/v1/account'] * 2
    assert passed == {'ok': True, 'error': None}
    assert failed == {'ok': False, 'error': 'key_refused'} and KEY not in json.dumps(failed)


def test_the_key_test_says_token_refused_when_the_oauth2_provider_refuses_the_token():
    """W7a review (4): the client's values resolved but the provider gave no token: not the same as a missing key."""
    declaration = _declaration(auth={'kind': 'oauth2_client_credentials', 'token_url': 'https://login.example.com/token'})
    sent = []

    def wire(request):
        sent.append(request.url.host)
        return httpx.Response(401, json={'error': 'invalid_client'})

    async def secret(ref):
        return Secret('value-of-' + ref.secret)

    async def probe():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return await recipe.probe(recipe.decode(declaration), client=client, secret=secret, env='prod')

    assert run_async(probe()) == {'ok': False, 'error': 'token_refused'} and sent == ['login.example.com']
