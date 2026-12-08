"""The governed free-SQL tool states its contract in its own definition, and its two commonest refusals say what to change.

Live uc08 (2026-11-26): in the designer's first try of a draft, 6 of 17 results of the agent's free-SQL tool were refusals,
`sql_value_not_bound` (a value written into the SQL) and `sql_not_schema_qualified` (a table without its schema); the model learnt
both rules from the errors. A model reading only the tool definition must be able to write a correct first call; a refusal says,
in one sentence, the corrected form of the caller's own statement where the platform can derive it; an unqualified table that is
unambiguous among the approved tables is qualified by the platform (the generated SQL, which is what runs, is checked again).
Every guard keeps its attack test in test_sql_free.py and test_sql_free_native.py. No database, no model, no network."""
import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from agentogami.adapters.sql import SqlBinding, SqlDestination, SqlRefused, SqlResult
from agentogami.adapters.sql.free import FreeQuery, FreeSqlAccess
from agentogami.adapters.sql.kept import kept_read
from agentogami.adapters.sql.tools import free_read
from agentogami.contracts import SecretRef
from agentogami.kernel.dispatch.native import sdk_tool

ACCESS = FreeSqlAccess('ask_database', {
    'public.orders': ('id', 'customer_id', 'placed_at', 'status', 'total'),
    'public.customers': ('id', 'name', 'region'),
}, row_cap=50)
BINDING = SqlBinding('c', 't', 's', SecretRef(secret='db'), '0', SqlDestination('db.example.com', 5432, 'bi', 'public'))


def _declaration(access):
    return {'binding': {'client_id': 'c', 'tenant_id': 't', 'subject_id': 's', 'credential': 'db', 'credential_version': '0',
                        'destination': {'host': 'db.example.com', 'port': 5432, 'database': 'bi', 'schema': 'public'},
                        'ssh': None},
            'query': {'name': access.name, 'tables': {key: list(columns) for key, columns in access.tables.items()},
                      'tenant_scoped': False, 'tenant_column': None, 'row_cap': access.row_cap,
                      'timeout_ms': access.timeout_ms}}


def _definition():
    """The tool definition the delivered agent's model is offered: the kept module's tool, through dispatch's SDK tool."""
    return sdk_tool(kept_read(_declaration(ACCESS))).tool_def


def _flat(text):
    return ' '.join(text.split())


def test_the_offered_tool_definition_states_the_contract_and_its_example_is_a_correct_call():
    definition = _definition()
    text = _flat(definition.description)
    # values go in parameters and the SQL names them, never quoted in the SQL
    assert 'put it in `parameters`' in text and '%(name)s' in text and 'never quote' in text.lower(), text
    # names are schema-qualified, as listed, and the approved list is there
    assert 'schema.table' in text and 'public.orders(id, customer_id, placed_at, status, total)' in text, text
    # what a result looks like, the row cap, and what a refusal carries
    assert '"columns"' in text and '"rows"' in text and '"capped"' in text and 'at most 50 rows' in text, text
    assert 'hint' in text, text
    # one example of a correct call, which the platform's own checker accepts on a list holding its table and columns
    found = re.search(r'Example: (\{.*?\}\})', text)
    assert found is not None, text
    example = json.loads(found.group(1))
    assert set(example) == {'sql', 'parameters'} and example['parameters'], example
    assert "'" not in example['sql'] and '%(' in example['sql'], example
    FreeQuery(ACCESS, example['sql'], example['parameters'])
    # the argument schema says the same in its own field descriptions, and carries no platform-internal note
    schema = definition.parameters_json_schema
    sql, parameters = schema['properties']['sql'], schema['properties']['parameters']
    assert '%(name)s' in sql['description'] and 'schema.table' in sql['description'], sql
    assert 'values' in parameters['description'].lower(), parameters
    assert 'internal-decision-note' not in json.dumps(schema) and 'free.py' not in json.dumps(schema), schema


def _call(args, access=ACCESS):
    """The tool's return to the model for one call the checker refuses (the custody read answers with the checker's code, as
    the SQL kit's helper does)."""
    async def read(action, declaration):
        try:
            access.bind(dict(action.prepared.args), 't')
        except SqlRefused as error:
            return SqlResult(False, error.code)
        raise AssertionError('the statement should have been refused')
    tool = free_read(BINDING, access, read)
    return asyncio.run(tool.fn(SimpleNamespace(prepared=SimpleNamespace(args=args)), None)).model_result


def test_a_value_written_into_the_sql_is_refused_and_the_hint_names_the_parameter_to_move_it_into():
    value = _call({'sql': "SELECT count(*) AS n FROM public.orders o WHERE o.status = 'shipped'", 'parameters': {}})
    assert value['ok'] is False and value['error'] == 'sql_value_not_bound', value
    assert value['hint'] == ("Write %(status)s in place of 'shipped' in the SQL and add \"status\": \"shipped\" to "
                             'parameters.'), value
    # two values, one parameter name already taken by the call: each move named, no name reused
    two = _call({'sql': "SELECT o.id FROM public.orders o JOIN public.customers c ON c.id = o.customer_id "
                        "WHERE o.status = 'shipped' AND c.region = 'north' AND o.total > %(status)s",
                 'parameters': {'status': 10}})
    assert two['error'] == 'sql_value_not_bound', two
    assert two['hint'] == ("Write %(status_2)s in place of 'shipped' and %(region)s in place of 'north' in the SQL and add "
                           '"status_2": "shipped", "region": "north" to parameters.'), two
    # a value with a quote inside: the parameter holds it as the database would read it
    quoted = _call({'sql': "SELECT count(*) AS n FROM public.customers c WHERE c.name = 'O''Neill'", 'parameters': {}})
    assert quoted['hint'] == ("Write %(name)s in place of 'O''Neill' in the SQL and add \"name\": \"O'Neill\" to "
                              'parameters.'), quoted
    # a value that is not compared with a column gets a neutral name
    bare = _call({'sql': "SELECT o.id FROM public.orders o WHERE lower(o.status) = lower('Shipped')", 'parameters': {}})
    assert bare['hint'].startswith("Write %(value)s in place of 'Shipped'"), bare


def test_an_unqualified_table_the_platform_cannot_resolve_is_refused_as_today_and_the_hint_says_why():
    two_schemas = FreeSqlAccess('ask_database', {'public.orders': ('id', 'total'), 'sales.orders': ('id', 'total')})
    ambiguous = _call({'sql': 'SELECT count(*) AS n FROM orders o', 'parameters': {}}, two_schemas)
    assert ambiguous['error'] == 'sql_not_schema_qualified', ambiguous
    assert ambiguous['hint'] == 'orders is in more than one approved schema: write public.orders or sales.orders.', ambiguous
    unknown = _call({'sql': 'SELECT s.salary FROM staff_salaries s', 'parameters': {}})
    assert unknown['error'] == 'sql_not_schema_qualified', unknown
    assert unknown['hint'] == 'staff_salaries is not an approved table: read only the tables this tool lists.', unknown
    # a WITH part named before it is defined
    early = _call({'sql': 'WITH a AS (SELECT b.n FROM b), b AS (SELECT 1 AS n) SELECT a.n FROM a', 'parameters': {}})
    assert early['error'] == 'sql_not_schema_qualified', early
    assert early['hint'] == 'b is a WITH part defined later: define it before the part that reads it.', early
    # any other refusal carries no hint
    other = _call({'sql': 'SELECT s.salary FROM public.staff_salaries s', 'parameters': {}})
    assert other['error'] == 'sql_table_not_approved' and 'hint' not in other, other


@pytest.mark.parametrize('unqualified, qualified', [
    ('SELECT count(*) AS n FROM orders o WHERE o.status = %(status)s',
     'SELECT count(*) AS n FROM public.orders o WHERE o.status = %(status)s'),
    ('SELECT orders.status, count(*) AS n FROM orders GROUP BY orders.status',
     'SELECT orders.status, count(*) AS n FROM public.orders GROUP BY orders.status'),
    ('WITH big AS (SELECT o.customer_id FROM orders o WHERE o.total > 100) SELECT c.name FROM customers c '
     'JOIN big b ON b.customer_id = c.id',
     'WITH big AS (SELECT o.customer_id FROM public.orders o WHERE o.total > 100) SELECT c.name FROM public.customers c '
     'JOIN big b ON b.customer_id = c.id'),
])
def test_an_unqualified_table_unambiguous_among_the_approved_tables_runs_as_the_qualified_statement(unqualified, qualified):
    parameters = {'status': 'shipped'} if '%(status)s' in unqualified else {}
    assert FreeQuery(ACCESS, unqualified, parameters).bind() == FreeQuery(ACCESS, qualified, parameters).bind()
