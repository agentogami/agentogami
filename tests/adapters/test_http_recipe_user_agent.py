"""Shop firewalls block a request with no name or the HTTP library's: every connector recipe request (a read, the key
probe, a write) carries one fixed product User-Agent. The recipe's own declared header (the documented `headers` field,
which a curl line's `-A` fills) may replace it; the model, through an argument that fills a header, may not."""
from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from agentogami import __version__
from agentogami.adapters.http import recipe, spec_import
from agentogami.contracts import OutcomeKind

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
OPENAPI = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'paths': {'/account': {'get': {'operationId': 'getAccount'}},
              '/orders/{orderId}': {'get': {'operationId': 'getOrder', 'parameters': [
                  {'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]}}},
}
PRODUCT = f'Agentogami/{__version__} (+https://agentogami.com)'


def _declaration(edit=None):
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api', owner=OWNER,
                                        probe='get_account')
    if edit is not None:
        edit(declaration)
    return declaration


def _send(declaration, name='get_order', args=None):
    sent = []

    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={'ok': True})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False) as client:
            return await recipe.call(recipe.decode(declaration), name, {'order_id': 42} if args is None else args,
                                     client=client, secret=None, env='prod')
    assert asyncio.run(go()).kind is OutcomeKind.SUCCESS
    [request] = sent
    return request


def test_a_connector_read_carries_the_fixed_product_user_agent():
    request = _send(_declaration())
    assert request.headers.get_list('user-agent') == [PRODUCT]
    assert re.fullmatch(r'Agentogami/\d+\.\d+\.\d+ \(\+https://agentogami\.com\)', PRODUCT)


def test_the_key_probe_carries_it_too():
    sent = []

    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False) as client:
            return await recipe.probe(recipe.decode(_declaration()), client=client, secret=None, env='prod')
    assert asyncio.run(go()) == {'ok': True, 'error': None}
    assert [request.headers.get_list('user-agent') for request in sent] == [[PRODUCT]]


@pytest.mark.parametrize('name', ['User-Agent', 'user-agent'])
def test_the_recipes_own_declared_user_agent_replaces_it_once(name):
    request = _send(_declaration(lambda declaration: declaration['headers'].update({name: 'ShopBridge/2'})))
    assert request.headers.get_list('user-agent') == ['ShopBridge/2']


def test_an_argument_that_fills_a_user_agent_header_is_ignored():
    def edit(declaration):
        order = next(tool for tool in declaration['tools'] if tool['name'] == 'get_order')
        order['params'].append({'name': 'agent', 'required': False, 'type': 'string'})
        order['headers'] = {'User-Agent': '{agent}'}
    declaration = _declaration(edit)
    request = _send(declaration, args={'order_id': 42, 'agent': 'curl/8 sqlmap'})
    assert request.headers.get_list('user-agent') == [PRODUCT]
