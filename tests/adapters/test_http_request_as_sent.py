"""Item 2.3 / a connector call records the request as it was sent, with no credential in it.

The HTTP kit is the code that adds the credential, so it is the code that leaves it out of the record: the query parameter
that carries a key is masked by name, headers are recorded by name only (the credential's header among them, never its
value), and any echo of a resolved value (a key, a Basic token, an OAuth2 token) in the path, query or body is redacted with
the same values the kit redacts from an answer. The recipe's call puts that record next to the answer in its result, which is
what dispatch stores and the staff's "What the agent did" view reads. The API is an `httpx.MockTransport`."""
from __future__ import annotations

import json

import httpx

from agentogami.adapters.http import recipe, spec_import
from agentogami.adapters.http.connector import DestinationContract, HttpConnector, QueryAuth
from agentogami.adapters.http.sanitize import REDACTED
from agentogami.contracts import OutcomeKind, Secret, SecretRef
from agentogami.testing.db import run_async

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
KEY = 'synthetic-request-record-key-not-live-0668'
OPENAPI = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/orders/{orderId}': {'get': {'operationId': 'getOrder', 'parameters': [
        {'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}},
        {'name': 'expand', 'in': 'query', 'schema': {'type': 'string'}}]}}},
}


async def _secret(ref):
    return Secret(KEY)


def test_a_query_key_is_masked_by_name_and_headers_are_names_only():
    contract = DestinationContract(scheme='https', host='api.example.com', idempotency_header=None,
                                   auth=QueryAuth(ref=SecretRef(secret='shop_key'), parameter='api_key'))

    def wire(request):
        return httpx.Response(401, json={'error': 'expired', 'message': 'key ' + KEY + ' has expired'})

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return await HttpConnector(client, contract, secret=_secret, env='prod').send(
                'POST', '/v1/notes/' + KEY, timeout_s=5, params={'q': 'blue', 'echo': KEY}, headers={'X-Trace': KEY},
                json_body={'text': 'hello', 'copy': KEY})

    result = run_async(call())
    assert result.kind is OutcomeKind.UNCERTAIN and result.status == 401
    sent = result.request
    assert (sent['method'], sent['host'], sent['path']) == ('POST', 'api.example.com', '/v1/notes/' + REDACTED), \
        'a credential in the path (an argument that echoed it) is redacted there too'
    assert dict(sent['query'])['q'] == 'blue' and dict(sent['query'])['api_key'] == REDACTED
    assert 'X-Trace' in sent['headers'] and all(isinstance(name, str) for name in sent['headers'])
    assert sent['body']['text'] == 'hello'
    assert KEY not in json.dumps(sent), 'a credential echoed in the query, a header or the body is never recorded'


def test_a_recipe_call_puts_the_request_as_sent_beside_the_answer():
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api', owner=OWNER,
                                        probe=None)

    def wire(request):
        if request.url.path.endswith('/7'):
            return httpx.Response(401, json={'error': 'unauthorized', 'message': 'bad key ' + request.headers['X-Api-Key']})
        return httpx.Response(200, json={'id': 42, 'echo': request.headers['X-Api-Key']})

    async def call(args):
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return await recipe.call(recipe.decode(declaration), 'get_order', args, client=client, secret=_secret, env='prod')

    found = run_async(call({'order_id': 42, 'expand': 'items'}))
    refused = run_async(call({'order_id': 7}))
    assert found.kind is OutcomeKind.SUCCESS and refused.kind is OutcomeKind.NO_EFFECT_FAILURE
    sent = found.model_result['request']
    assert (sent['method'], sent['host'], sent['path'], sent['query']) == (
        'GET', 'api.example.com', '/v1/orders/42', [['expand', 'items']])
    assert 'X-Api-Key' in sent['headers']
    assert refused.model_result['error'] == 'http_401' and refused.model_result['request']['path'] == '/v1/orders/7'
    assert KEY not in json.dumps([found.model_dump(mode='json'), refused.model_dump(mode='json')])


SIGNED_ID = 'cust-7f3a9c2e'
VISITOR_API = {
    'openapi': '3.0.3', 'info': {'title': 'Bookings API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/bookings': {'get': {'operationId': 'myBookings', 'parameters': [
                  {'name': 'customerId', 'in': 'query', 'required': True, 'schema': {'type': 'string'}, 'x-agentogami-visitor': True},
                  {'name': 'year', 'in': 'query', 'schema': {'type': 'integer'}}]}},
              '/customers/{customerId}/orders': {'get': {'operationId': 'myOrders', 'parameters': [
                  {'name': 'customerId', 'in': 'path', 'required': True, 'schema': {'type': 'string'},
                   'x-agentogami-visitor': True}]}}},
}


def test_a_value_the_host_bound_is_masked_by_name_in_the_request_the_model_reads():
    """review 1, finding 1: a visitor-bound read's argument is filled by the host from the signed widget identity; the
    model never gave it and is not handed it back in the request record (masked by its declared name, in the query or the
    path). What was sent is unchanged. The staff read the same stored result, so they see it masked too."""
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(VISITOR_API)), name='bookings', owner=OWNER,
                                        probe=None)
    sent = []

    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={'bookings': ['b1']})

    async def call(name, args):
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return await recipe.call(recipe.decode(declaration), name, args, client=client, secret=_secret, env='prod')

    query = run_async(call('my_bookings', {'customer_id': SIGNED_ID, 'year': 2026}))
    path = run_async(call('my_orders', {'customer_id': SIGNED_ID}))
    assert [str(request.url) for request in sent] == [
        f'https://api.example.com/v1/bookings?customerId={SIGNED_ID}&year=2026',
        f'https://api.example.com/v1/customers/{SIGNED_ID}/orders'], 'the API gets the signed id'
    assert query.model_result['request']['query'] == [['customerId', REDACTED], ['year', '2026']]
    assert path.model_result['request']['path'] == f'/v1/customers/{REDACTED}/orders'
    assert SIGNED_ID not in json.dumps([query.model_result, path.model_result])
