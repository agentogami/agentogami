"""A saved database query that looks one record up by the identifier its owner has: the same kind of read as a connector's lookup by
one identifier, with the same limits. The query names the parameter the visitor gives and the result column it must equal; the
platform shows a row only when exactly one comes back and that column is the value. Attack-asserting: a neighbour's number, a prefix, a
wildcard, a blank, two rows, another account's visitor, guessing, SQL that would echo or search with the value, free SQL, and a
query without the mark."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from agentogami.adapters.sql import NamedQuery, SqlResult
from agentogami.adapters.sql.kept import _candidate, _query_source, _source_read, decode
from agentogami.adapters.sql.tools import named_read, query_version
from agentogami.contracts import Deny, PolicySpec
from tests.hosts.test_kept_query_visitor import BINDING, _old_version
from tests.hosts.test_public_reads import visitor as _visitor

SQL = 'SELECT tenant_id, number, status FROM orders WHERE lower(number) = lower(%(number)s)'
BY_NUMBER = {'param': 'number', 'field': 'number'}
ORDERS = [{'tenant_id': 'acme', 'number': 'SO-1001', 'status': 'shipped'}, {'tenant_id': 'acme', 'number': 'SO-1002', 'status': 'packed'}]


def order(sql=SQL, parameters=None, lookup=BY_NUMBER, **more):
    return NamedQuery('find_order', sql, parameters or {'number': str}, True, 'tenant_id', 20, 1000, lookup=lookup, **more)


def visitor(name='widget-visitor:1', *, client='c1', tenant='acme'):
    return _visitor(name, client=client, tenant=tenant)


def look(rows, given='SO-1001', who=None, *, limits=None, query=None, asked=None, capped=False):
    """One call as the host runs it: `rows` is what the database answers."""
    from agentogami.hosts.http_recipes import LookupLimits
    from agentogami.hosts.kept_query_reads import lookup_read
    asked = [] if asked is None else asked

    async def read(arguments):
        asked.append(arguments)
        return SqlResult(True, rows=tuple(rows), columns=('tenant_id', 'number', 'status'), capped=capped)
    query = query or order()
    return asyncio.run(lookup_read(limits or LookupLimits(), BINDING, query, who or visitor(), {'number': given}, read))


# ---- the declaration ---------------------------------------------------------------------------------------------------

def test_the_lookup_is_part_of_the_approved_declaration_and_a_query_without_it_is_unchanged():
    plain, marked = order(lookup=None), order()
    assert query_version(BINDING, plain) == _old_version(BINDING, plain), 'every earlier approved query keeps its version'
    assert query_version(BINDING, marked) != query_version(BINDING, plain), 'the mark is an approval input'
    assert 'lookup' not in _candidate(BINDING, plain)['declaration']['query']
    candidate = _candidate(BINDING, marked)
    assert candidate['declaration']['query']['lookup'] == BY_NUMBER
    module, source = 'agentogami_kept_' + candidate['version'], _query_source(candidate)
    assert _source_read(module, source).fn._agentogami_kept_query[1] == marked == decode(candidate['declaration'])[1]
    widened = json.loads(json.dumps(candidate['declaration']))
    del widened['query']['lookup']
    widened['query']['public'] = True
    with pytest.raises(ValueError, match='changed'):
        _source_read(module, _query_source({**candidate, 'declaration': widened}))


@pytest.mark.parametrize('lookup', [{'param': 'number'}, {'param': 'other', 'field': 'number'}, {'param': 'number', 'field': 'id'},
                                    {'param': 'number', 'field': 'number', 'single': True}, {'param': 'number', 'field': ''},
                                    {'param': 'number', 'field': '*'}, ['number', 'number'], 'number', {}])
def test_a_lookup_names_one_parameter_and_one_column_the_query_returns(lookup):
    with pytest.raises(ValueError, match='lookup'):
        order(lookup=lookup)
    raw = json.loads(json.dumps(_candidate(BINDING, order())['declaration']))
    raw['query']['lookup'] = lookup
    with pytest.raises(ValueError):
        decode(raw)   # the grammar the build and the export read


@pytest.mark.parametrize('sql, parameters', [
    ('SELECT tenant_id, number FROM orders WHERE number LIKE %(number)s', {'number': str}),
    ('SELECT tenant_id, number FROM orders WHERE number ILIKE %(number)s', {'number': str}),
    ('SELECT tenant_id, number FROM orders WHERE number > %(number)s', {'number': str}),
    # an echo: the value itself as the column would match every record
    ('SELECT tenant_id, %(number)s AS number, status FROM orders WHERE number = %(number)s', {'number': str}),
    ('WITH o AS (SELECT tenant_id, status, %(number)s AS number FROM orders) SELECT tenant_id, number, status FROM o', {'number': str}),
    # one of two records with the same number would be shown as the only one
    ('SELECT tenant_id, number FROM orders WHERE number = %(number)s LIMIT 1', {'number': str}),
    ('SELECT tenant_id, number FROM orders WHERE number = %(number)s FETCH FIRST 1 ROW ONLY', {'number': str}),
    ('SELECT tenant_id, number FROM orders WHERE number = %(number)s', {'number': float}),
])
def test_attack_sql_that_searches_echoes_or_hides_a_second_record_is_no_lookup(sql, parameters):
    with pytest.raises(ValueError, match='lookup'):
        order(sql, parameters)


@pytest.mark.parametrize('sql', [
    'SELECT o.tenant_id, o.number, (SELECT s.status FROM shipments s WHERE s.order_id = o.id ORDER BY s.at DESC LIMIT 1) AS last_status '
    'FROM orders o WHERE o.number = %(number)s',
    'SELECT o.tenant_id, o.number, c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE trim(upper(o.number)) = trim(upper(%(number)s))',
    'WITH mine AS (SELECT * FROM orders WHERE number = CAST(%(number)s AS text)) SELECT * FROM mine'])
def test_ordinary_ways_to_write_a_lookup_are_accepted(sql):
    assert dict(order(sql).lookup) == BY_NUMBER


def test_the_identifier_is_always_given_and_a_query_is_of_one_kind():
    with pytest.raises(ValueError):
        order('SELECT tenant_id, number FROM orders WHERE (%(number)s IS NULL OR number = %(number)s)', optional={'number'})
    for other in ({'public': True}, {'visitor': 'who'}):
        with pytest.raises(ValueError, match='one'):
            order('SELECT tenant_id, number FROM orders WHERE number = %(number)s AND owner = %(who)s',
                  {'number': str, 'who': str}, **other)


def test_a_second_value_is_one_more_condition_of_the_same_query():
    both = order('SELECT tenant_id, number, status FROM orders WHERE number = %(number)s AND email = %(email)s',
                 {'number': str, 'email': str})
    assert set(named_read(BINDING, both, None).spec.input_model.model_fields) == {'number', 'email'}


def test_the_brain_proposes_it_and_free_sql_can_never_be_one():
    from agentogami.hosts.brain_named_queries import QueryRefused, free_access_of, named_query_of
    from brain.named_query_tools import NamedQueryArgs
    args = NamedQueryArgs.model_validate({'credential': 'shop_db', 'name': 'find_order', 'sql': SQL, 'parameters': {'number': 'str'},
                                          'tenant_column': 'tenant_id', 'lookup': BY_NUMBER}).model_dump()
    assert dict(named_query_of(args).lookup) == BY_NUMBER
    with pytest.raises(QueryRefused, match='lookup'):
        named_query_of({**args, 'lookup': {'param': 'number', 'field': 'total'}})
    with pytest.raises(QueryRefused, match='free SQL'):
        free_access_of({'name': 'ask', 'tables': {'public.orders': ['id']}, 'lookup': BY_NUMBER}, dedicated=True, driver='postgresql',
                       metadata=None, schema='public')


# ---- who may call it ---------------------------------------------------------------------------------------------------

def test_a_visitor_reaches_the_lookup_and_never_the_same_query_without_the_mark():
    from agentogami.hosts.kept_query_reads import team_query_refusal
    from agentogami.hosts.client_export import visitor_scopes
    from agentogami.kernel.policy.scopes import scopes_for
    from tests.hosts.test_golive_visitor import OWNER, SCOPES, _call, shop_spec
    from tests.hosts.test_golive_visitor import _visitor as person
    marked, plain = named_read(BINDING, order(), None).spec, named_read(BINDING, order(lookup=None), None).spec
    record = {'name': 'find_order', 'declaration': _candidate(BINDING, order())['declaration']}
    granted = visitor_scopes(shop_spec(), OWNER, SCOPES, (record,))
    assert 'visitor.read' in granted and 'tools.read' not in granted
    held = person(scopes_for(granted, (), PolicySpec()))
    assert not isinstance(_call(held, marked, PolicySpec()), Deny)
    assert isinstance(_call(held, plain, PolicySpec()), Deny)
    whole = json.loads(json.dumps(record))
    whole['declaration']['query'].update(tenant_scoped=False, tenant_column=None)
    assert team_query_refusal(decode(whole['declaration'])[1], held.principal) is None, 'a whole database query may go to customers as a lookup'
    del whole['declaration']['query']['lookup']
    assert team_query_refusal(decode(whole['declaration'])[1], held.principal) == 'team_query_visitor_refused'


# ---- one record for that value -------------------------------------------------------------------------------------------

def test_the_visitor_gets_his_one_row_and_the_database_is_asked_by_the_trimmed_value():
    asked = []
    found = look([ORDERS[0]], ' so-1001 ', asked=asked)
    assert found.ok and found.rows == (ORDERS[0],) and asked == [{'number': 'so-1001'}]
    numbers = order('SELECT tenant_id, id, status FROM orders WHERE id = %(number)s', {'number': int}, {'param': 'number', 'field': 'id'})
    assert look([{'tenant_id': 'acme', 'id': 7, 'status': 'shipped'}], 7, query=numbers).ok


@pytest.mark.parametrize('rows, given, capped', [
    ([], 'SO-1001', False), ([ORDERS[1]], 'SO-1001', False), ([ORDERS[0]], 'SO-100', False), ([ORDERS[0]], 'SO-1001%', False),
    ([ORDERS[0]], '%', False), ([ORDERS[0], ORDERS[0]], 'SO-1001', False), (ORDERS, 'SO-1001', False), ([ORDERS[0]], 'SO-1001', True),
    ([{**ORDERS[0], 'number': None}], 'SO-1001', False), ([{'tenant_id': 'acme'}], 'SO-1001', False)])
def test_no_row_two_rows_and_a_row_of_another_number_are_the_same_not_found(rows, given, capped):
    nothing, answer = look([], given), look(rows, given, capped=capped)
    assert answer == nothing and answer.error == 'not_found' and answer.rows == ()


@pytest.mark.parametrize('given', ['', '   ', '\t\n'])
def test_a_blank_value_never_reaches_the_database(given):
    asked = []
    assert look(ORDERS, given, asked=asked).error == 'not_found' and asked == []


def test_the_tool_itself_drops_a_row_that_is_not_the_record_whatever_host_reads_it():
    """The self-test world and a try run the same tool with a reader of their own: the check is the tool's, not only the host's."""
    async def reads_everything(action, declaration):
        return SqlResult(True, rows=tuple(ORDERS), columns=('number',))
    tool = named_read(BINDING, order(), reads_everything)
    outcome = asyncio.run(tool.fn(SimpleNamespace(prepared=SimpleNamespace(args={'number': 'SO-1001'})), None))
    assert outcome.kind.value != 'success' and outcome.model_result['error'] == 'not_found' and 'SO-1' not in str(outcome.model_result)
    assert 'never' in outcome.model_result['message'] and 'number' in tool.fn.__doc__


@pytest.mark.parametrize('who', [visitor(tenant='other'), visitor(client='c2'), visitor('widget-user:7', tenant='other')])
def test_another_accounts_visitor_is_refused_before_the_database_and_the_refusal_is_logged(who, caplog):
    asked = []
    assert look([ORDERS[0]], who=who, asked=asked).error == 'scope_refused' and asked == []
    assert 'another account' in caplog.text and 'SO-1001' not in caplog.text


# ---- guessing ------------------------------------------------------------------------------------------------------------

def test_guesses_that_miss_and_guesses_that_hit_both_meet_the_connector_lookups_limits():
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_VISITOR, LOOKUP_IDENTIFIERS_PER_VISITOR, LookupLimits
    limits, asked = LookupLimits(), []
    for turn in range(LOOKUP_FAILURES_PER_VISITOR):
        assert look([], f'SO-{turn}', limits=limits, asked=asked).error == 'not_found'
    assert look([ORDERS[0]], limits=limits, asked=asked).error == 'lookup_limited' and len(asked) == LOOKUP_FAILURES_PER_VISITOR
    assert list(limits.refusals) == [('c1', 'widget-visitor:1', 'find_order')], 'the refusal is recorded'
    lucky = visitor('widget-visitor:2')
    for turn in range(LOOKUP_IDENTIFIERS_PER_VISITOR):
        assert look([{'number': f'SO-{turn}'}], f'SO-{turn}', lucky, limits=limits).ok
    assert look([{'number': 'SO-99'}], 'SO-99', lucky, limits=limits).error == 'identifiers_limited'
    staff = visitor('u1')
    for turn in range(20):
        assert look([], f'SO-{turn}', staff, limits=limits).error == 'not_found'
    assert look([ORDERS[0]], who=staff, limits=limits).ok, 'the team is never stopped by it'


def test_the_api_and_the_database_share_one_count_of_a_visitors_misses():
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_VISITOR, LookupLimits
    from tests.hosts.test_identifier_lookup import find
    from tests.hosts.test_public_reads import host
    import httpx
    limits = LookupLimits()
    served = host(lambda request: httpx.Response(404, json={}), [], limits=limits)
    for turn in range(LOOKUP_FAILURES_PER_VISITOR):
        find(served, f'SO-{turn}', visitor(tenant='t1'))
    from dataclasses import replace
    from agentogami.hosts.kept_query_reads import lookup_read

    async def read(arguments):
        raise AssertionError('the database was asked')
    answer = asyncio.run(lookup_read(limits, replace(BINDING, tenant_id='t1'), order(), visitor(tenant='t1'), {'number': 'SO-1'}, read))
    assert answer.error == 'lookup_limited'
