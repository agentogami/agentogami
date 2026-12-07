"""D6 / F1: a query the DESIGNER writes can never close the adapter's wrapper, comment out the tenant predicate or the row cap, or
smuggle a second statement. The adapter builds `SELECT * FROM (<sql>) AS rows WHERE <tenant> = ... LIMIT ...` around the text, so
the text must be one expression with balanced quotes and parentheses and no comment marker; and the model never chooses to go
without the tenant filter (only the client's own mark on a dedicated database allows it)."""
import pytest
from pydantic import ValidationError

from agentogami.adapters.sql import NamedQuery, sql_shape_problem
from brain.named_query_tools import NamedQueryArgs
from agentogami.hosts.brain_named_queries import QueryRefused, named_query_of

GOOD = 'SELECT tenant_id, total FROM orders WHERE total > %(floor)s ORDER BY total'
ARGS = {'credential': 'orders', 'name': 'order_totals', 'sql': GOOD, 'parameters': {'floor': 'int'},
        'tenant_column': 'tenant_id', 'row_cap': 2, 'timeout_ms': 2000}

HOSTILE = {
    'closes the wrapper and comments out the tenant filter': 'SELECT tenant_id, a FROM t) AS q0 --',
    'a line comment on balanced text (it would swallow the wrapper)': 'SELECT tenant_id, a FROM (SELECT 1) q --',
    'the same with a block comment': 'SELECT tenant_id, a FROM t) AS q0 /*',
    'a block comment pair': 'SELECT tenant_id, a FROM t /* x */',
    'a hash comment': 'SELECT tenant_id, a FROM t #',
    'a union after closing the wrapper': 'SELECT tenant_id, a FROM t) UNION ALL (SELECT tenant_id, a FROM t',
    'an unclosed parenthesis': 'SELECT tenant_id, (a FROM t',
    'an unbalanced quote': "SELECT tenant_id, 'a FROM t",
    'an unbalanced identifier quote': 'SELECT tenant_id, "a FROM t',
    'a backslash string trick': "SELECT tenant_id, 'a\\' FROM t",
    'a second statement': 'SELECT tenant_id FROM t; DELETE FROM t',
    'dollar quoting': 'SELECT tenant_id, $$x$$ FROM t',
    'a NUL byte': 'SELECT tenant_id FROM t\x00',
    'a comment hidden after a string': "SELECT tenant_id, 'x' FROM t -- ' ",
}


@pytest.mark.parametrize('why,sql', list(HOSTILE.items()), ids=list(HOSTILE))
def test_hostile_sql_is_refused_by_the_host_and_by_the_adapters_own_constructor(why, sql):
    assert sql_shape_problem(sql) is not None, why
    with pytest.raises(ValueError):
        NamedQuery('q', sql, {}, True, 'tenant_id', 100, 1000)              # defence in depth, below the host
    with pytest.raises(QueryRefused):
        named_query_of({**ARGS, 'sql': sql, 'parameters': {}})


def test_an_honest_query_still_passes_and_keeps_its_filter_and_cap_after_the_wrapper():
    query = named_query_of(ARGS)
    statement, bound = query.bind({'floor': 0}, 'tenant-a')
    assert statement.startswith('SELECT * FROM (') and statement.rstrip().endswith('LIMIT %(__row_cap)s')
    assert '"tenant_id" = %(__tenant_id)s' in statement and bound['__tenant_id'] == 'tenant-a'
    # parentheses and quotes that are balanced, including inside a string, are fine
    ok = "SELECT tenant_id, (total + 1) AS t FROM orders WHERE status = 'a)b' AND total > %(floor)s"
    assert sql_shape_problem(ok) is None and named_query_of({**ARGS, 'sql': ok}).sql == ok


def test_the_model_can_never_choose_a_query_without_the_tenant_filter():
    assert named_query_of(ARGS).tenant_scoped is True
    with pytest.raises(ValidationError):
        NamedQueryArgs.model_validate({**ARGS, 'tenant_scoped': False})      # no such argument
    with pytest.raises(ValidationError):
        NamedQueryArgs.model_validate({**ARGS, 'dedicated': True})           # Nor can it say the database is the client's own
    # Leaving the column out is a valid argument, but the HOST accepts it only for a connection the client marked
    # (tests/hosts/test_dedicated_connection.py); everywhere else the query is refused, in words the designer can act on
    without = {k: v for k, v in ARGS.items() if k != 'tenant_column'}
    assert NamedQueryArgs.model_validate(without).tenant_column is None
    for missing in (without, {**ARGS, 'tenant_column': None}):
        with pytest.raises(QueryRefused, match='not marked as belonging only to this client'):
            named_query_of(missing)


# --- P96: every refusal names its own reason; a field the designer leaves out takes its default ------------------------------

# reference golden G2, runs 4 and 6 (artifacts/brain-activity.json, the inputs as the designer sent them). The schema prefix and the
# LIMIT 20 were never the cause: the first call has no timeout_ms, and the host read args['timeout_ms'] and reported the KeyError
# as "invalid declaration".
G2_CREDIT = {'credential': 'acme_pg_readonly', 'name': 'my_credit_history',
             'sql': 'SELECT created_at, bucket, delta, reason, generation_id FROM acme.credit_ledger WHERE user_id = %(user_id)s '
                    'ORDER BY created_at DESC LIMIT 20',
             'parameters': {'user_id': 'str'}, 'visitor_parameter': 'user_id', 'row_cap': 20}
G2_CREDIT_CUSTOMER = {'credential': 'acme_pg_readonly', 'name': 'my_credit_history',
                      'sql': 'SELECT created_at, bucket, delta, reason, generation_id FROM acme.credit_ledger '
                             'WHERE user_id = %(customer_id)s ORDER BY created_at DESC',
                      'parameters': {'customer_id': 'str'}, 'visitor_parameter': 'customer_id', 'row_cap': 20}
G2_GENERATIONS = {'credential': 'acme_pg_readonly', 'name': 'my_recent_generations',
                  'sql': 'SELECT id, created_at, kind, model, status, credits_charged, error_kind FROM acme.generations '
                         'WHERE user_id = %(user_id)s ORDER BY created_at DESC LIMIT 20',
                  'parameters': {'user_id': 'str'}, 'visitor_parameter': 'user_id', 'row_cap': 20}

SQL = 'SELECT tenant_id, total FROM orders WHERE total > %(floor)s'
DECLARED = {'credential': 'acme_pg_readonly', 'name': 'order_totals', 'sql': SQL, 'parameters': {'floor': 'int'},
            'tenant_column': 'tenant_id', 'row_cap': 5, 'timeout_ms': 1000}


def _without(key, source=DECLARED):
    return {k: v for k, v in source.items() if k != key}


@pytest.mark.parametrize('args', [G2_CREDIT, G2_CREDIT_CUSTOMER, G2_GENERATIONS],
                         ids=['credit history', 'credit history bound by customer_id', 'recent generations'])
def test_the_g2_declarations_the_designer_proposed_are_accepted_on_a_dedicated_connection(args):
    query = named_query_of(args, dedicated=True)
    assert query.sql == args['sql'] and query.visitor == args['visitor_parameter'] and query.tenant_scoped is False
    assert query.timeout_ms == 5000, 'a timeout the designer leaves out takes the host default'


def test_optional_fields_left_out_take_the_same_defaults_as_the_model_arguments():
    from agentogami.hosts.brain_named_queries import DEFAULT_ROW_CAP, DEFAULT_TIMEOUT_MS
    bare = {'credential': 'orders', 'name': 'order_totals', 'sql': 'SELECT tenant_id, total FROM orders', 'tenant_column': 'tenant_id'}
    query = named_query_of(bare)
    assert (query.row_cap, query.timeout_ms, dict(query.parameters)) == (DEFAULT_ROW_CAP, DEFAULT_TIMEOUT_MS, {})
    assert NamedQueryArgs.model_fields['row_cap'].default == DEFAULT_ROW_CAP
    assert NamedQueryArgs.model_fields['timeout_ms'].default == DEFAULT_TIMEOUT_MS


def test_a_schema_qualified_table_in_the_connections_own_schema_is_kept_as_written():
    sql = 'SELECT tenant_id, total FROM acme.orders WHERE total > %(floor)s'
    assert named_query_of({**DECLARED, 'sql': sql}).sql == sql


ORDER_LIMIT_20 = SQL + ' ORDER BY total LIMIT 20'
OWN_DATABASE = _without('tenant_column')   # a dedicated connection: no tenant column
REFUSALS = [
    ('a shared connection with no tenant column', _without('tenant_column'), False,
     'not marked as belonging only to this client'),
    ('no sql', _without('sql'), True, 'the declaration has no sql'),
    ('parameters that are a list', {**DECLARED, 'parameters': ['floor']}, False, 'parameters must be an object of name to type'),
    ('a parameter type the platform does not know', {**DECLARED, 'parameters': {'floor': 'integer'}}, False,
     "parameter 'floor' must have the type str, int, float or bool"),
    ('a bind the parameters do not declare', {**DECLARED, 'parameters': {}}, False,
     '%(floor)s is in the SQL but not declared in parameters'),
    ('a declared parameter the SQL does not use', {**DECLARED, 'sql': 'SELECT tenant_id, total FROM orders'}, False,
     "parameter 'floor' is declared but the SQL does not use %(floor)s"),
    ('a visitor parameter that is not declared', {**DECLARED, 'visitor_parameter': 'customer'}, False,
     'the signed visitor binds one declared str or int parameter'),
    ('a query name with a dash', {**DECLARED, 'name': 'order-totals'}, False, 'the query name is letters, digits and underscores'),
    ('a row cap of zero', {**DECLARED, 'row_cap': 0}, False, 'row_cap must be a whole number of at least 1'),
    ('a second statement', {**DECLARED, 'sql': SQL + '; DELETE FROM orders'}, False, "the query may not contain ';'"),
    ('a line comment', {**DECLARED, 'sql': SQL + ' -- x'}, False, "the query may not contain '--'"),
    ('an unclosed parenthesis', {**DECLARED, 'sql': 'SELECT tenant_id, (total FROM orders WHERE total > %(floor)s'}, False,
     'the query has an unclosed parenthesis'),
    ('not a SELECT', {**DECLARED, 'sql': 'DELETE FROM orders WHERE total > %(floor)s'}, False,
     'the query must start with SELECT or WITH'),
    ('a LIMIT above row_cap on a dedicated connection', {**OWN_DATABASE, 'sql': ORDER_LIMIT_20, 'row_cap': 10}, True,
     'LIMIT 20 is above row_cap 10'),
    ('a LIMIT on a query with a tenant column', {**DECLARED, 'sql': SQL + ' ORDER BY total LIMIT 2'}, False,
     'LIMIT is not allowed on a query with a tenant column'),
    ('a LIMIT that is a bind, not a number', {**OWN_DATABASE, 'sql': SQL + ' LIMIT %(floor)s'}, True,
     'LIMIT must be followed by a whole number of at most 5'),
]


@pytest.mark.parametrize('why,args,dedicated,reason', REFUSALS, ids=[row[0] for row in REFUSALS])
def test_every_refusal_names_its_own_reason_in_one_line(why, args, dedicated, reason):
    with pytest.raises(QueryRefused) as refused:
        named_query_of(args, dedicated=dedicated)
    message = str(refused.value)
    assert reason in message, (why, message)
    assert '\n' not in message and 'invalid declaration' not in message, why
    if 'sql' in args:
        assert args['sql'] not in message, 'a refusal names the offending token, never the whole SQL'
