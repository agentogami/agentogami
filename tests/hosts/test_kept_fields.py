"""`keep`: the fields of an API's answer a read's tool returns. Everything else is dropped where the answer is received, before the
model, the transcript, an event or a log could hold it. Attack-asserting: a dropped field that is nested, in a list, in an error body,
in a text answer or inside an object a path names; a path that tries to escape; a list changed after approval."""
import json
import logging

import httpx
import pytest

from agentogami import connector_recipes
from agentogami.adapters.http import recipe, spec_import
from tests.hosts.test_public_reads import OWNER, call, copy, document, host, tool, visitor

SECRET = '12 Elm Street'
ITEM = {'sku': 'A1', 'in_stock': True, 'price': {'amount': 4, 'currency': 'EUR'}, 'tags': ['new', 'red'],
        'owner': {'name': 'Cara', 'address': SECRET}, 'address': SECRET}


def declaration(keep=None, *, public=('get_stock',), operations=None):
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(document())), name='shop', owner=OWNER, probe='get_health',
                                 public=list(public), operations=operations, **({'keep': keep} if keep else {}))


def stock(answer, keep, *, status=200, **kind):
    kind = kind or {'json': answer}
    served = host(lambda request: httpx.Response(status, **kind), [])
    return call(served, 'get_stock', {'sku': 'A1'}, visitor(), declaration({'get_stock': keep}))


def test_the_list_is_part_of_the_declaration_and_a_read_without_it_is_unchanged():
    cut, plain, wider = declaration({'get_stock': ['sku']}), declaration(), declaration({'get_stock': ['sku', 'address']})
    assert tool(cut, 'get_stock')['keep'] == ['sku'] and all('keep' not in item for item in plain['tools'])
    assert len({recipe.version(item) for item in (cut, plain, wider)}) == 3, 'another list is another version, so a new approval'
    with pytest.raises(ValueError, match='changed'):
        connector_recipes.read_declaration(connector_recipes.module_name(cut), connector_recipes.source_of(wider))


@pytest.mark.parametrize('path', ['', '*', '..', '.', 'a..b', 'a.*', '$', 'a b', 'a/b', 'a[0]', 'x' * 65, '.'.join('abcdefghi'), 7, None])
def test_a_path_that_is_no_plain_field_is_refused_at_staging_and_by_the_grammar(path):
    declared = copy(declaration({'get_stock': ['sku']}))
    tool(declared, 'get_stock')['keep'] = [path]
    with pytest.raises(ValueError):
        connector_recipes.check(declared)
    with pytest.raises(recipe.RecipeRefused):
        declaration({'get_stock': [path]})


@pytest.mark.parametrize('keep', [[], 'sku', ['sku', 'sku'], [f'f{number}' for number in range(41)], None, {'sku': True}])
def test_a_list_that_is_empty_repeated_or_too_long_is_refused(keep):
    declared = copy(declaration())
    tool(declared, 'get_stock')['keep'] = keep
    with pytest.raises(ValueError):
        connector_recipes.check(declared)


def test_a_write_and_an_operation_that_is_not_a_tool_cannot_declare_it():
    declared = copy(declaration(public=(), operations=['get_health', 'set_stock']))
    tool(declared, 'set_stock')['keep'] = ['sku']
    with pytest.raises(ValueError):
        connector_recipes.check(declared)
    with pytest.raises(recipe.RecipeRefused, match='changes data'):
        declaration({'set_stock': ['sku']}, public=(), operations=['get_health', 'set_stock'])
    with pytest.raises(recipe.RecipeRefused, match='nothing'):
        declaration({'nothing': ['sku']})


@pytest.mark.parametrize('answer, keep, body', [
    (ITEM, ['sku', 'in_stock', 'missing'], {'sku': 'A1', 'in_stock': True}),
    (ITEM, ['price.amount', 'price.currency', 'owner.name'], {'price': {'amount': 4, 'currency': 'EUR'}, 'owner': {'name': 'Cara'}}),
    ([ITEM, ITEM, SECRET], ['sku'], [{'sku': 'A1'}, {'sku': 'A1'}]),
    ({'items': [ITEM], 'note': SECRET}, ['items.sku', 'items.owner.name'], {'items': [{'sku': 'A1', 'owner': {'name': 'Cara'}}]}),
    (ITEM, ['tags'], {'tags': ['new', 'red']}),
    (ITEM, ['owner'], {}),                      # an object is never kept whole: its plain fields are named one by one
    ({'owner': [ITEM, SECRET]}, ['owner'], {}),
    (ITEM, ['sku.x', 'address.x'], {}),
    (SECRET, ['sku'], None)])
def test_only_the_named_plain_fields_come_back(answer, keep, body):
    outcome = stock(answer, keep)
    assert outcome.model_result['body'] == body and SECRET not in json.dumps(outcome.model_result)


@pytest.mark.parametrize('kind', [{'json': {'error': {'code': 'x', 'message': SECRET}}}, {'json': {'message': SECRET}}, {'text': SECRET}])
@pytest.mark.parametrize('status', [400, 404, 500])
def test_an_error_answer_never_carries_the_apis_own_words(status, kind, caplog):
    caplog.set_level(logging.DEBUG)
    outcome = stock(None, ['sku'], status=status, **kind)
    assert outcome.model_result['error'] == f'http_{status}' and outcome.model_result['status'] == status
    assert SECRET not in json.dumps(outcome.model_result) and SECRET not in caplog.text


def test_a_text_answer_is_dropped_whole_and_nothing_dropped_reaches_a_log(caplog):
    caplog.set_level(logging.DEBUG)
    assert stock(None, ['sku'], text=f'sku A1, {SECRET}').model_result['body'] is None
    stock(ITEM, ['sku'])
    assert SECRET not in caplog.text


def test_a_lookup_checks_its_factor_on_the_whole_answer_and_then_cuts_it():
    declared = declaration({'find_order': ['status']}, public=())
    order = {'number': 'SO-1', 'status': 'shipped', 'email': 'cara@example.com', 'address': SECRET}
    served = host(lambda request: httpx.Response(200, json=order), [])
    found = call(served, 'find_order', {'number': 'SO-1', 'email': 'cara@example.com'}, visitor(), declared)
    assert found.model_result['body'] == {'status': 'shipped'}, 'the factor is checked, and it need not be kept'
    wrong = call(served, 'find_order', {'number': 'SO-1', 'email': 'dana@example.com'}, visitor(), declared)
    assert wrong.model_result['error'] == 'not_found' and 'shipped' not in json.dumps(wrong.model_result)


def test_a_lookup_by_one_identifier_inside_an_envelope_keeps_the_named_fields_of_its_one_record():
    declared = copy(declaration({'get_stock': ['orders.status']}, public=()))
    item = tool(declared, 'get_stock')
    item['lookup'] = {'param': 'sku', 'field': 'orders.number', 'single': True}
    orders = [{'number': 'A1', 'status': 'shipped', 'address': SECRET}, {'number': 'A2', 'status': 'packed', 'address': SECRET}]
    served = host(lambda request: httpx.Response(200, json={'orders': orders}), [])
    outcome = call(served, 'get_stock', {'sku': 'A1'}, visitor(), declared)
    assert outcome.model_result['body'] == {'orders': [{'status': 'shipped'}]}
