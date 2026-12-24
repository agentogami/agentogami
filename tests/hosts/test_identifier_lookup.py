"""A verified lookup by ONE identifier its owner has (an order number), the default for one person's records; two factors stay
available and work as before. Attack-asserting: the lookup is no list and no search (empty, blank, wildcard, partial value, an API
that answers with a neighbour or with every record), a miss never says a nearby record exists, and a visitor who walks through
identifiers meets a limit that is recorded, whether his guesses miss or hit."""
import json

import httpx
import pytest

from agentogami import connector_recipes
from agentogami.adapters.http import recipe, spec_import
from tests.hosts.test_public_reads import OWNER, copy, host, tool, visitor
from tests.hosts.test_public_reads import call as _call

ORDERS = [{'number': 'SO-1001', 'status': 'shipped', 'email': 'cara@example.com'},
          {'number': 'SO-1002', 'status': 'packed', 'email': 'dana@example.com'},
          {'number': 'SO-10', 'status': 'returned', 'email': 'eli@example.com'}]


def document(*, where='path', match=False):
    number = {'name': 'number', 'in': where, 'required': True, 'schema': {'type': 'string'}, 'x-agentogami-lookup': 'number'}
    email = {'name': 'email', 'in': 'query', 'required': True, 'schema': {'type': 'string'}, 'x-agentogami-match': 'email'}
    path = '/orders/{number}' if where == 'path' else '/orders'
    return {'openapi': '3.0.3', 'info': {'title': 'Corner Shop'}, 'servers': [{'url': 'https://api.example.com/v1'}],
            'paths': {'/health': {'get': {'operationId': 'getHealth'}},
                      path: {'get': {'operationId': 'findOrder', 'summary': 'One order',
                                     'parameters': [number, email] if match else [number]}}}}


def declaration(**options):
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(document(**options))), name='shop', owner=OWNER,
                                 probe='get_health')


def find(served, number, who=None, declared=None):
    return _call(served, 'find_order', {'number': number}, who or visitor(), declared or declaration(where='query'))


def everything(request):
    """A careless API: whatever is asked, it answers with every order."""
    return httpx.Response(200, json={'orders': ORDERS})


# ---- the declaration ---------------------------------------------------------------------------------------------------

def test_one_identifier_is_a_lookup_of_its_own_form_and_two_factors_are_unchanged():
    one, two = tool(declaration(), 'find_order'), tool(declaration(match=True), 'find_order')
    assert one['lookup'] == {'param': 'number', 'field': 'number', 'single': True}
    assert one['path'] == '/orders/{number}', 'the identifier is what the API is asked by'
    assert two['lookup'] == {'param': 'email', 'field': 'email'}, 'a second factor in the document always wins'
    spec = {item.spec.name: item for item in connector_recipes.http_recipe(declaration())}['find_order']
    assert spec.spec.scopes == frozenset({'visitor.read'})
    assert 'number' in spec.fn.__doc__ and 'not_found' in spec.fn.__doc__


@pytest.mark.parametrize('change', ['write', 'optional', 'float', 'never_sent', 'field', 'false', 'list_field', 'extra'])
def test_a_one_identifier_lookup_the_grammar_cannot_keep_is_refused(change):
    declared = copy(declaration(where='query'))
    order = tool(declared, 'find_order')
    if change == 'write':
        order['method'] = 'POST'
    elif change == 'optional':
        order['params'][0]['required'] = False
    elif change == 'float':
        order['params'][0]['type'] = 'number'
    elif change == 'never_sent':
        order['query'] = {}
    elif change == 'field':
        order['lookup']['field'] = 'number..x'
    elif change == 'false':
        order['lookup']['single'] = False
    elif change == 'list_field':
        order['lookup']['field'] = ['number']
    else:
        order['lookup']['optional'] = True
    with pytest.raises(ValueError):
        connector_recipes.check(declared)


# ---- one record for exactly that value -----------------------------------------------------------------------------------

@pytest.mark.parametrize('answer', [ORDERS[0], [ORDERS[0]], ORDERS, {'orders': ORDERS, 'last': 'dana'}, {'data': {'items': ORDERS}}])
def test_the_visitor_gets_the_one_record_of_that_number_whatever_else_the_api_answers(answer):
    field = {'orders': 'orders.number', 'data': 'data.items.number'}.get(next(iter(answer)) if isinstance(answer, dict) else '', 'number')
    declared = copy(declaration(where='query'))
    tool(declared, 'find_order')['lookup']['field'] = field
    outcome = find(host(lambda request: httpx.Response(200, json=answer), []), ' so-1001 ', declared=declared)
    body = outcome.model_result['body']
    while set(body) & {'orders', 'data', 'items'}:   # the envelope stays, cut to the one record
        [body] = body.values()
        body = body[0] if isinstance(body, list) and len(body) == 1 else body
    assert body == ORDERS[0]
    said = json.dumps(outcome.model_result)
    assert 'SO-1002' not in said and 'dana' not in said


@pytest.mark.parametrize('given', ['', '   ', '*', '%', 'SO-', 'SO-100', 'SO-1001,SO-1002', 'SO-10%', '.*', "' OR '1'='1"])
def test_an_empty_partial_or_wildcard_value_finds_nothing_even_when_the_api_answers_with_every_record(given):
    declared = copy(declaration(where='query'))
    tool(declared, 'find_order')['lookup']['field'] = 'orders.number'
    outcome = find(host(everything, []), given, declared=declared)
    assert outcome.kind.value != 'success' and outcome.model_result['error'] == 'not_found'
    assert 'SO-1' not in json.dumps(outcome.model_result) and 'example.com' not in json.dumps(outcome.model_result)


@pytest.mark.parametrize('given', ['', '  ', '\t\n'])
def test_a_blank_value_never_reaches_the_api(given):
    sent = []
    assert find(host(everything, sent), given).model_result['error'] == 'not_found' and sent == []


def test_a_miss_reads_the_same_whether_the_api_knows_nothing_or_answers_with_a_neighbour():
    nothing = find(host(lambda request: httpx.Response(404, json={'error': 'closest match SO-1001'}), []), 'SO-1000')
    neighbour = find(host(lambda request: httpx.Response(200, json=ORDERS[0]), []), 'SO-1000')
    empty = find(host(lambda request: httpx.Response(200, json=[]), []), 'SO-1000')
    assert nothing.model_result == neighbour.model_result == empty.model_result
    assert 'SO-1001' not in json.dumps(nothing.model_result) and 'both' not in nothing.model_result['message']


def test_two_records_with_the_same_number_are_nobodys():
    twice = [ORDERS[0], {**ORDERS[1], 'number': 'SO-1001'}]
    assert find(host(lambda request: httpx.Response(200, json=twice), []), 'SO-1001').model_result['error'] == 'not_found'


def test_a_visitor_of_another_account_finds_nothing_nothing_is_sent_and_the_refusal_is_logged(caplog):
    sent = []
    outcome = find(host(everything, sent), 'SO-1001', visitor(tenant='t2'))
    assert outcome.model_result['error'] == 'connector_unavailable' and sent == []
    assert 'not of the account the connector belongs to' in caplog.text and 'SO-1001' not in caplog.text


@pytest.mark.parametrize('answer, field, shown', [
    ({'order': ORDERS[0], 'recent_orders': ORDERS[1:]}, 'order.number', {'order': ORDERS[0]}),
    ({'data': {'order': ORDERS[0], 'neighbours': ORDERS[1:]}, 'last_customer': 'dana'}, 'data.order.number', {'data': {'order': ORDERS[0]}}),
    ({'data': [{'order': ORDERS[0], 'next': ORDERS[1]}]}, 'data.order.number', {'data': [{'order': ORDERS[0]}]})])
def test_what_the_api_puts_beside_the_record_is_never_shown_at_any_level(answer, field, shown):
    """An envelope that carries other people's records beside the asked one: the visitor gets the way to his record and no more."""
    declared = copy(declaration(where='query'))
    tool(declared, 'find_order')['lookup']['field'] = field
    outcome = find(host(lambda request: httpx.Response(200, json=answer), []), 'SO-1001', declared=declared)
    assert outcome.model_result['body'] == shown and 'dana' not in json.dumps(outcome.model_result)
    tool(declared, 'find_order')['keep'] = [field.rsplit('.', 1)[0] + '.status', 'recent_orders.email', 'data.neighbours.email', 'data.next.email']
    kept = find(host(lambda request: httpx.Response(200, json=answer), []), 'SO-1001', declared=declared).model_result['body']
    assert 'shipped' in json.dumps(kept) and '@' not in json.dumps(kept), 'keep cuts inside the record, and names nothing beside it'


# ---- guessing ------------------------------------------------------------------------------------------------------------

def by_number(request):
    return httpx.Response(200, json=[{'number': request.url.params['number'], 'status': 'shipped'}])


def test_a_visitor_whose_guesses_miss_is_stopped_and_the_refusal_is_recorded():
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_VISITOR
    sent = []
    served = host(lambda request: httpx.Response(404, json={}), sent)
    for turn in range(LOOKUP_FAILURES_PER_VISITOR):
        assert find(served, f'SO-{turn}').model_result['error'] == 'not_found'
    refused = find(served, 'SO-9').model_result
    assert refused['error'] == 'lookup_limited' and 'try again later' in refused['message']
    assert 'sign' not in refused['message'], 'a public chat page has no sign-in, and signing in would not lift the limit'
    assert len(sent) == LOOKUP_FAILURES_PER_VISITOR and list(served.lookup_refusals) == [('c1', 'widget-visitor:1', 'find_order')]


def test_a_visitor_whose_guesses_hit_is_stopped_too_so_running_numbers_are_no_list(caplog):
    """Order numbers often run in sequence: every guess is somebody's order, so counting the misses alone would never stop him."""
    from agentogami.hosts.http_recipes import LOOKUP_IDENTIFIERS_PER_VISITOR
    now, sent = [0.0], []
    served = host(by_number, sent, clock=lambda: now[0])
    for turn in range(LOOKUP_IDENTIFIERS_PER_VISITOR):
        for _ in range(3):   # asking again about the same order is what a customer does: it counts once
            assert find(served, f'SO-{turn}').kind.value == 'success'
    before = len(sent)
    assert find(served, 'SO-99').model_result['error'] == 'lookup_limited'
    assert len(sent) == before and list(served.lookup_refusals) == [('c1', 'widget-visitor:1', 'find_order')]
    assert 'verified lookup refused by its limit' in caplog.text and 'SO-99' not in caplog.text
    assert find(served, ' so-0 ').kind.value == 'success', 'his own order is still answered'
    assert find(served, 'SO-99', visitor('widget-visitor:2')).kind.value == 'success', 'another visitor is not stopped by him'
    now[0] = 3601.0
    assert find(served, 'SO-99').kind.value == 'success'


def test_staff_look_up_as_many_orders_as_their_work_needs():
    served = host(by_number, [])
    from agentogami.hosts.delivery_widget import member_subject
    for who in (visitor('u1'), visitor('widget-user:' + member_subject('c1', 't1', 'u1'))):
        for turn in range(20):
            assert find(served, f'SO-{turn}', who).kind.value == 'success'


def _missing(request):
    number = request.url.params['number']
    return httpx.Response(200, json=[{'number': number, 'status': 'shipped'}]) if number.startswith('REAL') else httpx.Response(404, json={})


def test_the_team_and_an_api_key_are_never_stopped_by_misses_their_own_or_the_visitors():
    """A stranger's wrong guesses must not lock the client's own people out, nor may a typing mistake of theirs."""
    from agentogami.hosts.delivery_widget import member_subject
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_AGENT
    served = host(_missing, [])
    team = (visitor('u1'), visitor('key:erp'), visitor('widget-user:' + member_subject('c1', 't1', 'u1')))
    for who in team:
        for turn in range(5):
            assert find(served, f'SO-{turn}', who).model_result['error'] == 'not_found'
        assert find(served, 'REAL-1', who).kind.value == 'success', 'three misses of a member do not stop him'
    assert find(served, 'REAL-1').kind.value == 'success', 'and the team\'s misses are not the visitors\''
    for turn in range(LOOKUP_FAILURES_PER_AGENT):
        find(served, f'SO-{turn}', visitor(f'widget-visitor:g{turn}'))
    assert find(served, 'REAL-1', visitor('widget-visitor:new')).model_result['error'] == 'lookup_limited'
    for who in team:
        assert find(served, 'REAL-1', who).kind.value == 'success', 'a guesser on the website does not stop the team'


def test_guesses_at_one_lookup_do_not_close_another_one():
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_AGENT
    served = host(_missing, [])
    for turn in range(LOOKUP_FAILURES_PER_AGENT):
        find(served, f'SO-{turn}', visitor(f'widget-visitor:g{turn}'))
    other_connector = {**declaration(where='query'), 'name': 'bookings'}
    other_tool = copy(declaration(where='query'))
    tool(other_tool, 'find_order')['name'] = 'find_return'
    assert find(served, 'REAL-1', visitor('widget-visitor:new')).model_result['error'] == 'lookup_limited'
    assert find(served, 'REAL-1', visitor('widget-visitor:new'), other_connector).kind.value == 'success'
    assert _call(served, 'find_return', {'number': 'REAL-1'}, visitor('widget-visitor:new'), other_tool).kind.value == 'success'


def _side_by_side(served, tries):
    """`tries` [(number, who)] sent at once, each past the wire's own wait."""
    import asyncio
    found = recipe.decode(declaration(where='query'))

    async def run():
        return await asyncio.gather(*(served.call(found, 'find_order', {'number': number}, principal=who) for number, who in tries))
    return [outcome.model_result.get('error') for outcome in asyncio.run(run())]


def test_wrong_tries_sent_side_by_side_meet_the_same_limits_as_one_after_another():
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_AGENT, LOOKUP_FAILURES_PER_VISITOR
    sent = []
    errors = _side_by_side(host(_missing, sent, slow=True), [(f'SO-{turn}', visitor()) for turn in range(15)])
    assert errors.count('not_found') == len(sent) == LOOKUP_FAILURES_PER_VISITOR and errors.count('lookup_limited') == 12
    sent = []
    errors = _side_by_side(host(_missing, sent, slow=True), [(f'SO-{turn}', visitor(f'widget-visitor:{turn}')) for turn in range(60)])
    assert errors.count('not_found') == len(sent) == LOOKUP_FAILURES_PER_AGENT, 'fresh sessions side by side share one limit too'


def test_right_questions_sent_side_by_side_are_all_answered_and_hold_no_place():
    served = host(_missing, [], slow=True)
    assert _side_by_side(served, [(f'REAL-{turn}', visitor()) for turn in range(6)]) == [None] * 6
    assert _side_by_side(served, [('SO-1', visitor()), ('SO-2', visitor()), ('REAL-7', visitor())]) == ['not_found', 'not_found', None]


def test_an_api_that_is_down_is_not_a_wrong_try():
    served = host(lambda request: httpx.Response(503, json={}), [])
    for turn in range(6):
        assert find(served, 'SO-1').model_result['error'] == 'lookup_unavailable'


# ---- marked by the caller, for a connector with no document ----------------------------------------------------------------

def from_curl(line="curl 'https://api.example.com/v1/orders?number=SO-7'", **marks):
    return recipe.declaration_of(spec_import.from_curl(line), name='shop', owner=OWNER, **marks)


def test_a_connector_from_a_curl_line_can_be_a_lookup_and_only_the_visitors_record_comes_back():
    declared = from_curl(lookup={'get_v1_orders': {'param': 'number', 'field': 'orders.number'}}, keep={'get_v1_orders': ['orders.status']})
    marked = tool(declared, 'get_v1_orders')
    assert marked['lookup'] == {'param': 'number', 'field': 'orders.number', 'single': True} and marked['params'][0]['required'] is True
    outcome = _call(host(everything, []), 'get_v1_orders', {'number': 'SO-1001'}, visitor(), declared)
    assert outcome.model_result['body'] == {'orders': [{'status': 'shipped'}]}
    assert _call(host(everything, []), 'get_v1_orders', {'number': 'SO-100'}, visitor(), declared).model_result['error'] == 'not_found'
    path = from_curl('curl https://api.example.com/v1/orders/1001', lookup={'get_v1_orders_1001': {'param': 'order_id', 'field': 'number'}})
    assert connector_recipes.visitor_reads(path)['lookup'] == ['get_v1_orders_1001']


@pytest.mark.parametrize('lookup, more, words', [
    ({'nothing': {'param': 'number', 'field': 'number'}}, {}, 'nothing'),
    ({'get_v1_orders': {'param': 'email', 'field': 'number'}}, {}, 'number'),
    ({'get_v1_orders': {'param': 'number', 'field': 'orders..number'}}, {}, 'field'),
    ({'get_v1_orders': {'param': 'number', 'field': '*'}}, {}, 'field'),
    ({'get_v1_orders': {'param': 'number'}}, {}, 'field'), ({'get_v1_orders': 'number'}, {}, 'field'),
    ({'get_v1_orders': {'param': 'number', 'field': 'number', 'single': False}}, {}, 'field'),
    ({'get_v1_orders': {'param': 'number', 'field': 'number'}}, {'public': ['get_v1_orders']}, 'one kind')])
def test_staging_refuses_a_lookup_it_cannot_keep_in_plain_words(lookup, more, words):
    with pytest.raises(recipe.RecipeRefused, match=words):
        from_curl(lookup=lookup, **more)


def test_a_write_and_a_read_with_a_second_factor_cannot_be_marked_one_identifier():
    with pytest.raises(recipe.RecipeRefused, match='changes data'):
        from_curl("curl -X POST 'https://api.example.com/v1/orders?number=SO-7'", operations=['post_v1_orders'],
                  lookup={'post_v1_orders': {'param': 'number', 'field': 'number'}})
    with pytest.raises(recipe.RecipeRefused, match='second factor'):
        recipe.declaration_of(spec_import.from_openapi(json.dumps(document(match=True))), name='shop', owner=OWNER,
                              lookup={'find_order': {'param': 'number', 'field': 'number'}})


def test_the_staging_tool_and_the_folder_carry_the_lookup_for_a_web_api_only():
    from brain.agent_folder import PLUGIN_KEYS, PLUGIN_SHAPE, QUERY_KEYS
    from brain.connector_drafts import ConnectorArgs
    marks = {'get_v1_orders': {'param': 'number', 'field': 'number'}}
    assert ConnectorArgs.model_validate({'name': 'shop', 'source': 'curl', 'text': 'curl', 'lookup': marks}).lookup == marks
    with pytest.raises(ValueError, match='web API'):
        ConnectorArgs.model_validate({'name': 'shop', 'source': 'mcp', 'text': 'https://m.example.com', 'lookup': marks})
    assert 'lookup' in PLUGIN_KEYS and 'lookup' in QUERY_KEYS and 'lookup:' in PLUGIN_SHAPE
