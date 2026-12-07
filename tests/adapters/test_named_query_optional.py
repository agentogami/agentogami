"""Optional parameters of a named query (a filter the caller may leave out), by their attacks.

An optional parameter is typed and bound like any other, and may also be NULL or left out; the SQL must use it only in the
standard form `(%(p)s IS NULL OR <column> = %(p)s)`, so leaving it out drops that one filter and nothing else. A required
parameter is still required, types are still checked, the visitor binding and the tenant predicate are never optional."""
import pytest

from agentogami.adapters.sql import NamedQuery, PostgresDriver, SqlBinding, SqlDestination
from agentogami.adapters.sql.kept import _candidate, _query_source, _source_read, decode
from agentogami.adapters.sql.tools import query_version
from agentogami.contracts import SecretRef
from agentogami.testing.db import run_async
from test_sql_connector import FixedSecrets, allowed, principal, sql_database  # noqa: F401

SQL = ('SELECT p.id, p.colour FROM shop.products p '
       'WHERE (%(colour)s IS NULL OR p.colour = %(colour)s) AND p.price <= %(max_price)s')


def query(sql=SQL, optional=frozenset({'colour'}), **more):
    return NamedQuery('find_products', sql, {'colour': str, 'max_price': int}, False, None, 10, 1000,
                      optional=optional, **more)


def test_an_optional_filter_may_be_left_out_or_null_and_nothing_else_changes():
    found = query()
    statement, values = found.bind({'max_price': 5}, 't')
    assert values['colour'] is None and values['max_price'] == 5 and statement.count('%(colour)s') == 2
    assert found.bind({'colour': None, 'max_price': 5}, 't')[1]['colour'] is None
    assert found.bind({'colour': 'red', 'max_price': 5}, 't')[1]['colour'] == 'red'


@pytest.mark.parametrize('arguments', [
    {'colour': 'red'},                         # the REQUIRED max_price is missing
    {'colour': 'red', 'max_price': None},      # a required parameter is never NULL
    {'colour': 3, 'max_price': 5},             # an optional parameter keeps its type
    {'colour': True, 'max_price': 5},
    {'max_price': '5'},
    {'max_price': 5, 'size': 'L'},             # nothing undeclared
])
def test_an_optional_parameter_never_relaxes_a_required_one_or_a_type(arguments):
    with pytest.raises(ValueError):
        query().bind(arguments, 't')


@pytest.mark.parametrize('sql, optional, why', [
    ('SELECT p.id FROM shop.products p WHERE p.colour = %(colour)s AND p.price <= %(max_price)s', {'colour'}, 'IS NULL OR'),
    ('SELECT p.id FROM shop.products p WHERE (%(colour)s IS NULL) AND p.price <= %(max_price)s', {'colour'}, 'IS NULL OR'),
    ('SELECT p.id FROM shop.products p WHERE (%(colour)s IS NULL OR p.colour = %(colour)s) AND p.price <= %(max_price)s '
     'AND p.name = %(colour)s', {'colour'}, 'IS NULL OR'),
    (SQL, {'size'}, 'not a declared parameter'),
])
def test_an_optional_parameter_is_used_only_in_the_standard_null_or_form(sql, optional, why):
    with pytest.raises(ValueError, match=why):
        query(sql=sql, optional=frozenset(optional))


def test_the_signed_visitor_and_a_tenant_filter_are_never_optional():
    with pytest.raises(ValueError, match='visitor'):
        NamedQuery('mine', 'SELECT o.id FROM shop.orders o WHERE (%(customer)s IS NULL OR o.customer_id = %(customer)s)',
                   {'customer': int}, False, None, 10, 1000, visitor='customer', optional=frozenset({'customer'}))
    tenant = NamedQuery('t', 'SELECT tenant_id, colour FROM shop.products WHERE (%(colour)s IS NULL OR colour = %(colour)s)',
                        {'colour': str}, True, 'tenant_id', 10, 1000, optional=frozenset({'colour'}))
    statement, values = tenant.bind({}, 'tenant-a')
    assert values['__tenant_id'] == 'tenant-a' and statement.endswith('"tenant_id" = %(__tenant_id)s LIMIT %(__row_cap)s')


def test_a_query_without_optional_parameters_keeps_its_declaration_and_version():
    binding = SqlBinding('c', 't', 's', SecretRef(secret='db'), '1', SqlDestination('db.example.com', 5432, 'shop', 'shop'))
    plain = NamedQuery('find_products', 'SELECT p.id FROM shop.products p WHERE p.price <= %(max_price)s', {'max_price': int},
                       False, None, 10, 1000)
    candidate = _candidate(binding, plain)
    assert 'optional' not in candidate['declaration']['query']
    assert candidate['version'] == query_version(binding, plain)
    with_optional = _candidate(binding, query())
    assert with_optional['declaration']['query']['optional'] == ['colour']
    assert decode(with_optional['declaration'])[1] == query()
    tool = _source_read('agentogami_kept_' + with_optional['version'], _query_source(with_optional))
    schema = tool.spec.input_model.model_json_schema()
    assert schema['required'] == ['max_price'] and 'colour' in schema['properties']
    tool.spec.input_model.model_validate({'max_price': 5})
    tool.spec.input_model.model_validate({'max_price': 5, 'colour': None})
    with pytest.raises(Exception):
        tool.spec.input_model.model_validate({'colour': 'red'})


@pytest.mark.postgres
def test_on_postgresql_a_left_out_filter_reads_every_row_of_the_tenant_and_never_another_tenants(sql_database):
    from agentogami.adapters.sql import SqlHelper
    schema = sql_database.binding.destination.schema
    found = NamedQuery('labels', f'SELECT tenant_id, total, label FROM {schema}.orders '
                       'WHERE (%(label)s IS NULL OR label = %(label)s) AND total >= %(minimum)s ORDER BY total',
                       {'label': str, 'minimum': int}, True, 'tenant_id', 10, 2000, optional=frozenset({'label'}))
    helper = SqlHelper(binding=sql_database.binding, secrets=FixedSecrets(sql_database.credential),
                       driver=PostgresDriver(dev=True), authorize_metadata=allowed, authorize_rows=allowed, queries=(found,))
    every = run_async(helper.read(principal(), 'labels', {'minimum': 0}))
    assert every.ok, every.error
    assert [row['label'] for row in every.rows] == ['one', 'two', 'three'], 'the tenant filter still holds'
    one = run_async(helper.read(principal(), 'labels', {'label': 'two', 'minimum': 0}))
    assert [row['label'] for row in one.rows] == ['two']
    assert run_async(helper.read(principal(), 'labels', {'label': 'two'})).error == 'parameters_refused'
