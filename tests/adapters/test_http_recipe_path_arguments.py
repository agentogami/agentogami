"""A connector read fills its path template (`/orders/{ref}`) from the model's arguments. An empty value (`/orders/` is the
list of all orders), a blank one, `.` or `..` (httpx collapses dot segments, so `/orders/..` is sent to the parent path)
reaches a different endpoint than the one the model named: each is refused before any request, as the tool's own plain
failure, through every route that builds the request. A normal value, a value with a slash and a boolean are unchanged."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from agentogami import connector_recipes
from agentogami.adapters.http import recipe, spec_import
from agentogami.contracts import OutcomeKind, Principal, PrincipalKind
from agentogami.hosts.http_recipes import RecipeTools

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
OPENAPI = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'paths': {'/account': {'get': {'operationId': 'getAccount'}},
              '/orders/{orderRef}': {'get': {'operationId': 'getOrder', 'parameters': [
                  {'name': 'orderRef', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}]}},
              '/flags/{enabled}': {'get': {'operationId': 'getFlag', 'parameters': [
                  {'name': 'enabled', 'in': 'path', 'required': True, 'schema': {'type': 'boolean'}}]}}},
}
BAD = ['', ' ', '   ', '\t', '\n', '.', '..', '../customers/5', 'a/..', 'a/./b', '..\\customers']   # with a dot segment inside too


def _declaration():
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api', owner=OWNER,
                                 operations=('get_account', 'get_order', 'get_flag'), probe='get_account')


def _wire(sent):
    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={'ok': True})
    return httpx.MockTransport(wire)


def _call(name, args, sent):
    async def go():
        async with httpx.AsyncClient(transport=_wire(sent), trust_env=False) as client:
            return await recipe.call(recipe.decode(_declaration()), name, args, client=client, secret=None, env='prod')
    return asyncio.run(go())


@pytest.mark.parametrize('value', BAD)
def test_the_kit_refuses_a_path_value_that_reaches_another_endpoint_and_sends_nothing(value):
    sent = []
    outcome = _call('get_order', {'order_ref': value}, sent)
    assert sent == []
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    result = outcome.model_result
    assert result['error'] == 'arguments_refused' and 'order_ref' in result['message']
    assert 'Nothing was sent' in result['message']


def test_a_missing_path_argument_is_the_same_plain_refusal_and_sends_nothing():
    sent = []
    result = _call('get_order', {}, sent).model_result
    assert sent == [] and result['error'] == 'arguments_refused' and 'order_ref' in result['message']


@pytest.mark.parametrize('value', BAD)
def test_the_model_facing_input_refuses_them_before_a_call_is_made(value):
    [order] = [tool for tool in connector_recipes.http_recipe(_declaration()) if tool.spec.name == 'get_order']
    with pytest.raises(ValidationError) as refused:
        order.spec.input_model.model_validate({'order_ref': value})
    assert 'order_ref' in str(refused.value)


@pytest.mark.parametrize('value', BAD)
def test_the_host_refuses_them_and_nothing_reaches_the_api(value):
    sent = []
    class Authority:
        async def current(self, client_id, tenant_id, subject_id):
            return SimpleNamespace(principal=Principal(client_id=client_id, tenant_id=tenant_id, subject_id=subject_id,
                                                       kind=PrincipalKind.USER, scopes=frozenset()))

    host = RecipeTools(None, authority=Authority(), env='dev', client_factory=lambda **kw: httpx.AsyncClient(
        transport=_wire(sent), trust_env=False), owner=('c1', 't1', 'u1'))
    outcome = asyncio.run(host.call(recipe.decode(_declaration()), 'get_order', {'order_ref': value}))
    assert sent == [] and outcome.model_result['error'] == 'arguments_refused'
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE


@pytest.mark.parametrize('value, path', [('A-42', '/v1/orders/A-42'), ('a/b', '/v1/orders/a%2Fb'),
                                         ('...', '/v1/orders/...'), ('a b', '/v1/orders/a%20b'),
                                         ('%2e%2e', '/v1/orders/%252e%252e')])
def test_a_normal_value_and_a_slash_stay_one_encoded_segment(value, path):
    sent = []
    outcome = _call('get_order', {'order_ref': value}, sent)
    assert outcome.kind is OutcomeKind.SUCCESS
    [request] = sent
    assert request.url.raw_path == path.encode()


def test_a_boolean_path_value_is_still_sent_as_true_or_false():
    sent = []
    assert _call('get_flag', {'enabled': False}, sent).kind is OutcomeKind.SUCCESS
    assert [request.url.raw_path for request in sent] == [b'/v1/flags/false']
    [flag] = [tool for tool in connector_recipes.http_recipe(_declaration()) if tool.spec.name == 'get_flag']
    assert flag.spec.input_model.model_validate({'enabled': True}).enabled is True


# --- the declared path itself: the operation stays under the connector's base address ---------------------------------------

LEAVES = ['https://evil.example/x', '//evil.example/x', '/%2Fevil.example/x', '/..', '/../other', '/a/../../other', '/./a', '/%2e%2e/other', '/.%2E/other',
          '/..%2Fother', '/a%2f..%2f..%2fother', '/%252e%252e/other', '/%252e%252e%252fother', '/..\\other', '/..%5Cother',
          '/{ref}/../other', '/..{ref}', '/{ref}..{ref}']


def _with_path(path):
    declaration = _declaration()
    [tool] = [item for item in declaration['tools'] if item['name'] == 'get_order']
    tool['path'] = path.replace('{ref}', '{order_ref}')
    return declaration


@pytest.mark.parametrize('path', LEAVES)
def test_a_declared_path_that_leaves_the_base_address_is_refused_before_there_is_a_connector(path):
    """An absolute address, a second host and dot segments, also written encoded once or twice or completed by an argument."""
    with pytest.raises(ValueError):
        connector_recipes.check(_with_path(path))
    with pytest.raises(recipe.RecipeRefused):
        recipe.decode(_with_path(path))


@pytest.mark.parametrize('path', ['/orders/{ref}', '/orders/{ref}.json', '/{ref}.{ref}', '/a..b/{ref}', '/.well-known/{ref}', '/v1.0/me',
                                  '/projects/shop%2Fsite/{ref}', '/a%20b/{ref}'])
def test_a_declared_path_with_dots_or_an_encoded_slash_inside_the_base_address_is_kept(path):
    connector_recipes.check(_with_path(path))


def test_the_brain_is_told_which_operation_leaves_the_base_address():
    document = {**OPENAPI, 'paths': {**OPENAPI['paths'], '/%2e%2e/other': {'get': {'operationId': 'getOther'}}}}
    with pytest.raises(recipe.RecipeRefused, match='the path of get_other leaves the base address'):
        recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='shop_api', owner=OWNER, operations=('get_other',))
