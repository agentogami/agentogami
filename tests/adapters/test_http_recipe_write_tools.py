"""WR1 (design sections 8.3, 8.4 and 12.2): a connector's write operations become write tools.

An operation that changes data becomes a tool only when the brain names it. It is `WRITE_UNSAFE` (the client's API may not
honour a key): it sends once, a lost answer is `uncertain` (I7: dispatch records `unknown` and never sends it again), and a
documented client error proves nothing was applied. Each call asks: the tool's own rule is `ApprovalWhen(every_call)` and
its card text says what changes, where and with which values. A self-test sends writes only to a fake of the client's API
built from the declaration. The API here is an `httpx.MockTransport`: nothing leaves the process."""
from __future__ import annotations

import json

import httpx
import pytest

from agentogami.adapters.http import recipe, spec_import
from agentogami.connector_recipes import ASKS_FIRST, CONNECTOR_WRITE_RULE, ConnectorWriteFixture, connector_writes, every_call
from agentogami.contracts import ApprovalNever, ApprovalWhen, EffectClass, OutcomeKind, Secret
from agentogami.testing.db import run_async

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
KEY = 'synthetic-api-key-wr1-not-a-live-secret'
OPENAPI = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {
        '/account': {'get': {'operationId': 'getAccount'}},
        '/orders': {'post': {'operationId': 'createOrder', 'summary': 'Create an order', 'requestBody': {
            'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'required': ['sku'],
                'properties': {'sku': {'type': 'string'}, 'quantity': {'type': 'integer'}}}}}}}},
        '/orders/{orderId}': {'delete': {'operationId': 'cancelOrder', 'summary': 'Cancel an order', 'parameters': [
            {'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]}},
        '/forms': {'post': {'operationId': 'sendForm', 'requestBody': {'content': {
            'application/x-www-form-urlencoded': {'schema': {'type': 'object', 'properties': {'a': {'type': 'string'}}}}}}}},
    },
}


def _declaration(operations=('get_account', 'create_order', 'cancel_order')):
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api', owner=OWNER,
                                 operations=operations, probe='get_account')


async def _secret(ref):
    return Secret(KEY)


def _tools(declaration):
    return {tool.spec.name: tool for tool in recipe.read_source(recipe.module_name(declaration),
                                                                recipe.source_of(declaration))}


def test_a_named_write_is_a_write_tool_that_asks_on_every_call_and_reads_stay_the_default():
    # by default the connector holds only the reads; a write is a tool only when named
    assert {tool['name'] for tool in recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api',
            owner=OWNER, probe='get_account')['tools']} == {'get_account'}
    tools = _tools(_declaration())
    assert connector_writes(tools.values()) == {'create_order', 'cancel_order'}
    read, write = tools['get_account'], tools['create_order']
    assert read.spec.effect is EffectClass.READ and isinstance(read.spec.approval, ApprovalNever) and not read.fixtures
    assert write.spec.effect is EffectClass.WRITE_UNSAFE, 'the API may not honour a key: a lost answer is unknown'
    assert isinstance(write.spec.approval, ApprovalWhen) and write.spec.approval.predicate is every_call
    assert write.spec.approval.predicate(None) is True
    assert write.spec.scopes == frozenset({'connectors.write'}) and write.spec.untrusted
    # the approval is the platform's: an agent told that a call "first asks the client" asked in the chat and called nothing
    assert ASKS_FIRST in write.fn.__doc__ and 'never repeat' in write.fn.__doc__
    assert 'calling it is safe' in ASKS_FIRST and 'the platform asks the right person' in ASKS_FIRST
    [fixture] = write.fixtures
    assert type(fixture) is ConnectorWriteFixture and fixture.spec == write.spec and fixture.callback is write.fn
    args = write.spec.input_model.model_validate({'sku': 'BROWNIE-1', 'quantity': 2})
    assert write.spec.resolve_resource(args, None) == 'http:api.example.com:/v1/orders'
    cancel = tools['cancel_order']
    assert cancel.spec.resolve_resource(cancel.spec.input_model.model_validate({'order_id': 42}), None) == \
        'http:api.example.com:/v1/orders/42'
    card = write.spec.describe(args)
    assert card == ('Create an order in Shop API, with quantity = 2; sku = "BROWNIE-1". '
                    'This changes data in your system. Request: POST /v1/orders.'), card
    assert KEY not in card and CONNECTOR_WRITE_RULE == 'connector.write'


def test_a_write_sends_its_json_body_once_with_the_key_and_a_success_is_its_receipt():
    found = recipe.decode(_declaration())
    seen = []

    def wire(request):
        seen.append(request)
        return httpx.Response(201, json={'id': 7, 'echo': request.headers.get('X-Api-Key')})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return await recipe.call(found, 'create_order', {'sku': 'BROWNIE-1', 'quantity': None},
                                     client=client, secret=_secret, env='prod')
    outcome = run_async(scenario())
    assert outcome.kind is OutcomeKind.SUCCESS and outcome.receipt == {'status': 201}
    [request] = seen
    assert (request.method, str(request.url)) == ('POST', 'https://api.example.com/v1/orders')
    assert json.loads(request.content) == {'sku': 'BROWNIE-1'}, 'an absent optional argument is left out of the body'
    assert request.headers['X-Api-Key'] == KEY and 'Idempotency-Key' not in request.headers
    assert KEY not in json.dumps(outcome.model_result), 'the kit redacts the key from the answer'


@pytest.mark.parametrize('answer, kind', [
    ('lost', OutcomeKind.UNCERTAIN), ('timeout', OutcomeKind.UNCERTAIN), (503, OutcomeKind.UNCERTAIN),
    (302, OutcomeKind.UNCERTAIN), (408, OutcomeKind.UNCERTAIN), (422, OutcomeKind.NO_EFFECT_FAILURE),
    (409, OutcomeKind.NO_EFFECT_FAILURE)])
def test_a_write_whose_answer_does_not_prove_its_outcome_is_uncertain_and_is_sent_exactly_once(answer, kind):
    """I7 and no retry inside the kit; a lost answer, a timeout, a 5xx, a redirect or an undeclared 4xx may have
    been applied, so the write is `uncertain` (dispatch records `unknown`); a documented client error proves no effect."""
    found = recipe.decode(_declaration())
    effects = []

    def wire(request):
        effects.append(request)
        if answer == 'lost':
            raise httpx.ReadError('the answer was lost after the order was made', request=request)
        if answer == 'timeout':
            raise httpx.ReadTimeout('no answer', request=request)
        return httpx.Response(answer, json={'error': 'x'}, headers={'Location': '/elsewhere'} if answer == 302 else {})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            return await recipe.call(found, 'create_order', {'sku': 'BROWNIE-1'}, client=client, secret=_secret,
                                     env='prod')
    outcome = run_async(scenario())
    assert outcome.kind is kind, outcome
    assert len(effects) == 1, 'a write is sent once, never again by the kit'
    if kind is OutcomeKind.UNCERTAIN:
        assert outcome.model_result['error'] == 'outcome_unknown' and 'not sent again' in outcome.model_result['message']


def test_the_fake_of_the_clients_api_answers_only_its_declared_writes_and_reaches_nothing():
    found = recipe.decode(_declaration())
    effects = []

    async def scenario():
        async with httpx.AsyncClient(transport=recipe.fake_transport(found, effects=effects)) as client:
            made = await client.post('https://api.example.com/v1/orders', json={'sku': 'A'})
            cancelled = await client.delete('https://api.example.com/v1/orders/42')
            read = await client.get('https://api.example.com/v1/account')
            other = await client.post('https://api.example.com/v1/refunds', json={})
            return made, cancelled, read, other
    made, cancelled, read, other = run_async(scenario())
    assert made.status_code == 200 and made.json() == {'ok': True, 'fake': True, 'operation': 'create_order',
                                                       'received': {'sku': 'A'}}
    assert cancelled.status_code == 200 and cancelled.json()['operation'] == 'cancel_order'
    assert read.status_code == 404 and other.status_code == 404, 'the fake answers only the declared writes'
    assert [effect[0] for effect in effects] == ['create_order', 'cancel_order']


@pytest.mark.parametrize('case', ['form-body', 'probe-is-a-write', 'key-in-body'])
def test_a_write_the_kit_cannot_send_honestly_is_refused_in_plain_words(case):
    draft = spec_import.from_openapi(json.dumps(OPENAPI))
    if case == 'form-body':
        call = lambda: recipe.declaration_of(draft, name='shop_api', owner=OWNER, operations=('send_form',), probe=None)
    elif case == 'probe-is-a-write':
        call = lambda: recipe.declaration_of(draft, name='shop_api', owner=OWNER,
                                             operations=('get_account', 'cancel_order'), probe='cancel_order')
    else:
        curl = spec_import.from_curl("curl -X POST https://api.example.com/v1/orders -H 'Content-Type: application/json' "
                                     "-d '{\"sku\": \"A\", \"token\": \"plantedSecret123\"}'")
        call = lambda: recipe.declaration_of(curl, name='shop_api', owner=OWNER, operations=('post_v1_orders',), probe=None)
    with pytest.raises(recipe.RecipeRefused) as refused:
        call()
    assert str(refused.value) and 'planted' not in str(refused.value)


def test_a_changed_write_declaration_is_refused_before_anything_runs():
    declaration = _declaration()
    source = recipe.source_of(declaration)
    with pytest.raises(ValueError):
        recipe.read_source(recipe.module_name(declaration), source.replace('"POST"', '"GET"'))
