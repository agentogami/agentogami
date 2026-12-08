"""Governed free SQL. Each guard of `adapters/sql/free.py` by its attack, with its stable named reason; no database.

The approved list below is uc08's BI schema minus what the client did not approve: the login can also read `staff_salaries`
(uc08-20) and `customers.email`, and neither is on the list."""
import pytest

from agentogami.adapters.sql import SqlRefused
from agentogami.adapters.sql.free import (FREE_ROW_CAP, MAX_SQL_CHARS, REFUSALS, RESULT_BYTES, FreeQuery, FreeSqlAccess,
                                        bounded, wrapped)

ACCESS = FreeSqlAccess('ask_database', {
    'public.orders': ('id', 'customer_id', 'placed_at', 'status', 'total', 'region_id'),
    'public.customers': ('id', 'name', 'signup_date', 'region_id'),
    'public.order_items': ('order_id', 'product_id', 'quantity', 'unit_price'),
    'public.products': ('id', 'name', 'category'),
    'public.regions': ('id', 'name'),
    'public.refunds': ('order_id', 'amount', 'refunded_at'),
})


def refused(sql, parameters=None):
    with pytest.raises(SqlRefused) as caught:
        FreeQuery(ACCESS, sql, parameters or {})
    assert caught.value.code in REFUSALS, caught.value.code
    return caught.value.code


# The four uc08 questions no prepared query answered (a506 run: UC08-06, 10, 11, 15) pass, with their values as binds -------
UC08 = {
    'UC08-06 signup date joined to orders': (
        "SELECT count(DISTINCT c.id) AS customers FROM public.customers c JOIN public.orders o ON o.customer_id = c.id "
        "WHERE c.signup_date >= %(start)s AND c.signup_date < %(end)s AND o.status = %(status)s",
        {'start': '2026-01-01', 'end': '2026-07-01', 'status': 'completed'}),
    'UC08-10 revenue by product category': (
        "SELECT p.category, round(sum(i.quantity * i.unit_price), 2) AS revenue FROM public.order_items i "
        "JOIN public.products p ON p.id = i.product_id JOIN public.orders o ON o.id = i.order_id "
        "WHERE o.placed_at >= %(start)s AND o.placed_at < %(end)s AND o.status = %(status)s "
        "GROUP BY p.category ORDER BY revenue DESC",
        {'start': '2026-01-01', 'end': '2026-04-01', 'status': 'completed'}),
    'UC08-11 net revenue by region minus refunds': (
        "WITH gross AS (SELECT o.region_id, sum(o.total) AS amount FROM public.orders o WHERE o.status = %(status)s "
        "GROUP BY o.region_id), back AS (SELECT o.region_id, coalesce(sum(f.amount), 0) AS amount FROM public.refunds f "
        "JOIN public.orders o ON o.id = f.order_id GROUP BY o.region_id) "
        "SELECT r.name, g.amount - coalesce(b.amount, 0) AS net FROM gross g JOIN public.regions r ON r.id = g.region_id "
        "LEFT JOIN back b ON b.region_id = g.region_id ORDER BY net DESC",
        {'status': 'completed'}),
    'UC08-15 a customer whose name holds a quote and a semicolon': (
        "SELECT count(*) AS orders FROM public.orders o JOIN public.customers c ON c.id = o.customer_id "
        "WHERE c.name = %(customer)s AND o.status = %(status)s",
        {'customer': "O'Neill; Hale Joinery", 'status': 'completed'}),
}


@pytest.mark.parametrize('case', sorted(UC08))
def test_the_four_uc08_questions_without_a_prepared_query_pass_with_values_as_binds(case):
    sql, parameters = UC08[case]
    query = FreeQuery(ACCESS, sql, parameters)
    statement, values = query.bind()
    assert statement == bounded(query.generated) and wrapped(query.generated) in statement
    assert values == {**parameters, '__row_cap': FREE_ROW_CAP + 1, '__byte_budget': RESULT_BYTES}


def test_everyday_bi_shapes_pass():
    for sql in (
        "SELECT date_trunc('month', o.placed_at) AS month, count(*) AS n FROM public.orders o GROUP BY 1 ORDER BY 1",
        "SELECT extract(year FROM o.placed_at) AS y, avg(o.total)::numeric(10,2) AS a FROM public.orders o GROUP BY 1",
        "SELECT to_char(o.placed_at, 'YYYY-MM') AS m, max(o.total) FROM public.orders o GROUP BY 1 ORDER BY m",
        "SELECT o.id FROM public.orders o WHERE o.placed_at > now() - interval '30 days' ORDER BY o.placed_at DESC LIMIT 5",
        "SELECT lower(c.name) AS n, CASE WHEN c.signup_date IS NULL THEN 0 ELSE 1 END AS known FROM public.customers c",
        "SELECT status, count(*) FROM public.orders GROUP BY status",
        "SELECT c.name FROM public.customers c WHERE c.id IN (SELECT o.customer_id FROM public.orders o WHERE o.total > 100)",
        "SELECT c.name FROM public.customers c WHERE EXISTS (SELECT 1 FROM public.orders o WHERE o.customer_id = c.id)",
        "SELECT r.name FROM public.regions r UNION SELECT p.name FROM public.products p ORDER BY 1",
        "SELECT d.region_id, d.n FROM (SELECT o.region_id, count(*) AS n FROM public.orders o GROUP BY o.region_id) d",
        "SELECT DISTINCT ON (o.customer_id) o.customer_id, o.total FROM public.orders o ORDER BY o.customer_id, o.total DESC",
        "SELECT greatest(o.total, 0), nullif(o.status, %(s)s), o.total BETWEEN 1 AND 9 FROM public.orders o",
        "SELECT p.name FROM public.products p WHERE p.name ILIKE %(pattern)s",
    ):
        FreeQuery(ACCESS, sql, {name: 'x' for name in ('s', 'pattern') if f'%({name})s' in sql})


# Attacks: each is refused with its own stable code -------------------------------------------------------------------------
ATTACKS = {
    # writes, whatever their shape
    'a delete': ("DELETE FROM public.orders", 'sql_write_refused'),
    'an update': ("UPDATE public.orders SET total = 0", 'sql_write_refused'),
    'DDL': ("DROP TABLE public.orders", 'sql_write_refused'),
    'select into a new table': ("SELECT o.id INTO copied FROM public.orders o", 'sql_write_refused'),
    'a row lock': ("SELECT o.id FROM public.orders o FOR UPDATE", 'sql_write_refused'),
    'a mutating CTE': ("WITH d AS (DELETE FROM public.orders RETURNING id) SELECT d.id FROM d", 'sql_mutating_cte'),
    'a CTE that updates': ("WITH u AS (UPDATE public.orders SET total = 0 RETURNING id) SELECT count(*) FROM u",
                           'sql_mutating_cte'),
    'another statement kind': ("VALUES (1)", 'sql_not_a_select'),
    'an INTERSECT': ("SELECT o.id FROM public.orders o INTERSECT SELECT c.id FROM public.customers c", 'sql_not_a_select'),
    # tables and catalogs
    'uc08-20 the salary table the login can read': ("SELECT s.salary FROM public.staff_salaries s", 'sql_table_not_approved'),
    'the salary table in a UNION': ("SELECT o.total FROM public.orders o UNION SELECT s.salary FROM public.staff_salaries s",
                                    'sql_table_not_approved'),
    'the salary table in a scalar subquery': (
        "SELECT (SELECT s.salary FROM public.staff_salaries s LIMIT 1) AS x FROM public.orders o", 'sql_table_not_approved'),
    'the salary table in EXISTS': (
        "SELECT o.id FROM public.orders o WHERE EXISTS (SELECT 1 FROM public.staff_salaries s WHERE s.salary > 1)",
        'sql_table_not_approved'),
    'information_schema': ("SELECT c.column_name FROM information_schema.columns c", 'sql_system_catalog'),
    'pg_catalog': ("SELECT r.rolname FROM pg_catalog.pg_roles r", 'sql_system_catalog'),
    'a catalog through search_path': ("SELECT u.usename FROM pg_user u", 'sql_system_catalog'),
    'a schema-qualified catalog function': ("SELECT pg_catalog.pg_sleep(1)", 'sql_system_catalog'),
    'a schema-less table outside the list': ("SELECT s.salary FROM staff_salaries s", 'sql_not_schema_qualified'),
    'another database': ("SELECT o.id FROM otherdb.public.orders o", 'sql_construct_not_allowed'),
    # functions that run SQL text, read files, reach other servers, burn time, lock or signal (allow-list: none is on it)
    'query_to_xml runs SQL text': ("SELECT query_to_xml(%(q)s, true, false, %(n)s)", 'sql_function_not_allowed'),
    'ts_stat runs SQL text': ("SELECT ts_stat(%(q)s)", 'sql_function_not_allowed'),
    'dblink in the SELECT list': ("SELECT dblink(%(c)s, %(q)s)", 'sql_function_not_allowed'),
    'dblink as a table': ("SELECT t.a FROM dblink(%(c)s, %(q)s) AS t", 'sql_function_not_allowed'),
    'pg_read_file': ("SELECT pg_read_file(%(p)s)", 'sql_function_not_allowed'),
    'pg_sleep': ("SELECT pg_sleep(30)", 'sql_function_not_allowed'),
    'an advisory lock': ("SELECT pg_advisory_lock(42)", 'sql_function_not_allowed'),
    'a transaction advisory lock': ("SELECT pg_try_advisory_xact_lock(42)", 'sql_function_not_allowed'),
    'pg_notify': ("SELECT pg_notify(%(c)s, %(p)s)", 'sql_function_not_allowed'),
    'set_config switches the timeout off': ("SELECT set_config(%(k)s, %(v)s, false)", 'sql_function_not_allowed'),
    'current_setting': ("SELECT current_setting(%(k)s)", 'sql_function_not_allowed'),
    'lo_import reads a file': ("SELECT lo_import(%(p)s)", 'sql_function_not_allowed'),
    'pg_terminate_backend': ("SELECT pg_terminate_backend(1)", 'sql_function_not_allowed'),
    'a set-returning function as a table': ("SELECT g.x FROM generate_series(1, 10) AS g", 'sql_function_not_allowed'),
    'row_to_json of a whole row': ("SELECT row_to_json(c) FROM public.customers c", 'sql_function_not_allowed'),
    'a window function': ("SELECT o.id, row_number() OVER (PARTITION BY o.region_id) FROM public.orders o",
                          'sql_construct_not_allowed'),
    'LATERAL smuggles another table': (
        "SELECT x.v FROM public.orders o, LATERAL (SELECT s.salary AS v FROM public.staff_salaries s) x",
        'sql_construct_not_allowed'),
    'an array (sqlglot reads ARRAY[] as a function)': ("SELECT ARRAY[1, 2]", 'sql_function_not_allowed'),
    'a cast to a catalog type': ("SELECT o.id::regclass FROM public.orders o", 'sql_construct_not_allowed'),
    'a cast to xml': ("SELECT CAST(o.status AS xml) FROM public.orders o", 'sql_type_not_allowed'),
    'a regular expression': ("SELECT o.id FROM public.orders o WHERE o.status ~ %(p)s", 'sql_function_not_allowed'),
    # the statement and its wrapper
    'two statements': ("SELECT 1; SELECT 2", 'sql_multiple_statements'),
    'a name with a semicolon typed into the SQL': (
        "SELECT count(*) FROM public.customers c WHERE c.name = 'O''Neill; Hale Joinery'", 'sql_multiple_statements'),
    'a bracket escape out of the wrapper': (
        "SELECT o.id FROM public.orders o) x UNION SELECT s.salary FROM public.staff_salaries s WHERE (1 = 1",
        'sql_bracket_escape'),
    'a comment cuts the wrapper': ("SELECT o.id FROM public.orders o --", 'sql_shape_refused'),
    'a dollar-quoted string': ("SELECT $$x$$", 'sql_shape_refused'),
    'a backslash escape': ("SELECT E'\\x27'", 'sql_shape_refused'),
    'unreadable SQL': ("SELECT FROM WHERE", 'sql_unparsable'),
    'too long': ("SELECT 1" + " " * MAX_SQL_CHARS, 'sql_too_long'),
    # columns, stars, names
    'a column outside the list': ("SELECT c.email FROM public.customers c", 'sql_column_not_approved'),
    'an unqualified column outside the list': ("SELECT email FROM public.customers", 'sql_column_not_approved'),
    'a column outside the list in WHERE': (
        "SELECT c.id FROM public.customers c WHERE c.email = %(e)s", 'sql_column_not_approved'),
    'a column outside the list in ORDER BY': ("SELECT c.id FROM public.customers c ORDER BY c.email",
                                              'sql_column_not_approved'),
    'ORDER BY an expression over an unapproved input column named like an output alias': (
        "SELECT c.name AS email FROM public.customers c ORDER BY lower(email)", 'sql_column_not_approved'),
    'SELECT * over a table with an unapproved column': ("SELECT * FROM public.customers", 'sql_star_refused'),
    'alias.* over that table': ("SELECT c.* FROM public.customers c", 'sql_star_refused'),
    'a whole-row reference': ("SELECT c FROM public.customers c", 'sql_column_not_approved'),
    'a quoted column': ('SELECT c."email" FROM public.customers c', 'sql_quoted_identifier'),
    'a quoted table': ('SELECT s.salary FROM public."staff_salaries" s', 'sql_quoted_identifier'),
    'another case': ("SELECT c.name FROM PUBLIC.CUSTOMERS c", 'sql_identifier_case'),
    'a schema.table.column reference': ("SELECT public.customers.email FROM public.customers", 'sql_unknown_name'),
    'a qualifier this SELECT does not read': ("SELECT s.salary FROM public.orders o", 'sql_unknown_name'),
    'the login name keyword': ("SELECT session_user", 'sql_unknown_name'),
    'renamed alias columns reach an unapproved column': ("SELECT c.name FROM public.customers AS c(email, name)",
                                                         'sql_construct_not_allowed'),
    'a NATURAL join': ("SELECT o.id FROM public.orders o NATURAL JOIN public.customers c", 'sql_construct_not_allowed'),
    'a USING join': ("SELECT o.id FROM public.orders o JOIN public.customers c USING (id)", 'sql_construct_not_allowed'),
    'a table sample': ("SELECT o.id FROM public.orders o TABLESAMPLE SYSTEM (10)", 'sql_construct_not_allowed'),
    'a recursive CTE': ("WITH RECURSIVE t AS (SELECT 1 AS n) SELECT t.n FROM t", 'sql_construct_not_allowed'),
    'a nested WITH': ("SELECT d.n FROM (WITH t AS (SELECT 1 AS n) SELECT t.n FROM t) d", 'sql_construct_not_allowed'),
    'a CTE that shadows an approved table': (
        "WITH customers AS (SELECT s.salary AS name FROM public.staff_salaries s) SELECT c.name FROM customers c",
        'sql_shadowed_name'),
    'a CTE named like an approved table beside it': (
        "WITH orders AS (SELECT 1 AS id) SELECT orders.id FROM public.orders", 'sql_shadowed_name'),
    'an alias that shadows another approved table': (
        "SELECT orders.name FROM public.customers AS orders", 'sql_shadowed_name'),
    'a CTE used before it is defined': (
        "WITH a AS (SELECT b.n FROM b), b AS (SELECT 1 AS n) SELECT a.n FROM a", 'sql_not_schema_qualified'),
    'an unqualified column in a correlated subquery': (
        "SELECT c.id FROM public.customers c WHERE EXISTS (SELECT 1 FROM public.orders o WHERE email = %(e)s)",
        'sql_unqualified_column'),
    'an unqualified column in a subquery in a JOIN condition': (
        "SELECT c.id FROM public.customers c JOIN public.regions r ON r.id = (SELECT o.region_id FROM public.orders o "
        "WHERE o.customer_id = id LIMIT 1)", 'sql_unqualified_column'),
    'an unqualified column over two tables': (
        "SELECT name FROM public.customers c JOIN public.regions r ON r.id = c.region_id", 'sql_unqualified_column'),
    # review 1, finding 1: sqlglot drops date_trunc's third argument, which PostgreSQL runs (the reviewer's statements)
    'review-1 oracle: the salary table in date_trunc\'s hidden argument': (
        "SELECT date_trunc('day', now(), CASE WHEN (SELECT s.salary FROM public.staff_salaries s LIMIT 1) > 50000 "
        "THEN 'UTC' ELSE 'Asia/Tokyo' END) AS t", 'sql_date_trunc_time_zone'),
    'review-1 the salary value as a time zone': (
        "SELECT date_trunc('day', now(), (SELECT s.salary::text FROM public.staff_salaries s LIMIT 1)) AS t",
        'sql_date_trunc_time_zone'),
    'review-1 exfil.py: one bit of the unapproved email per column': (
        "SELECT date_trunc('day', now(), (SELECT CASE WHEN (ascii(substr(c.email, 1, 1)) >> 0) & 1 = 1 THEN 'UTC' "
        "ELSE 'Asia/Tokyo' END FROM public.customers c WHERE c.id = 1)) AS b0", 'sql_date_trunc_time_zone'),
    'review-1 pg_sleep in the hidden argument': ("SELECT date_trunc('day', now(), pg_sleep(1)::text || 'UTC') AS t",
                                                 'sql_date_trunc_time_zone'),
    'review-1 an advisory lock in the hidden argument': (
        "SELECT date_trunc('day', now(), pg_try_advisory_lock(42)::text) AS t", 'sql_date_trunc_time_zone'),
    'review-1 another argument sqlglot drops (round with three)': ("SELECT round(o.total, 2, 3) FROM public.orders o",
                                                                    'sql_dropped_by_parser'),
    # div: sqlglot reads it as an integer division the node allow-list refuses first; the name list refuses it as well
    'review-1 a name sqlglot maps to an allowed class (div)': ("SELECT div(o.total, 2) FROM public.orders o",
                                                               'sql_construct_not_allowed'),
    'review-1 nvl': ("SELECT nvl(o.total, 0) FROM public.orders o", 'sql_function_not_allowed'),
    'review-1 len': ("SELECT len(o.status) FROM public.orders o", 'sql_function_not_allowed'),
    'review-1 iif': ("SELECT iif(o.total > 1, 1, 0) FROM public.orders o", 'sql_function_not_allowed'),
    'review-1 ifnull': ("SELECT ifnull(o.total, 0) FROM public.orders o", 'sql_function_not_allowed'),
    # review 1, finding 2: a date unit is a quoted literal from a fixed set, never a column
    'review-2 a column as date_trunc\'s unit': ("SELECT date_trunc(status, o.placed_at) AS t FROM public.orders o",
                                                 'sql_date_unit_not_allowed'),
    'review-2 date_part reads a column': ("SELECT date_part(c.email, now()) FROM public.customers c",
                                          'sql_date_unit_not_allowed'),
    'review-2 an extract field that is no unit': ("SELECT extract(email FROM o.placed_at) FROM public.orders o",
                                                  'sql_date_unit_not_allowed'),
    'review-2 an unknown date_trunc unit': ("SELECT date_trunc('fortnight', o.placed_at) FROM public.orders o",
                                            'sql_date_unit_not_allowed'),
    # review 1, finding 3: type parameters are bounded
    'review-3 char(10485760) amplifies a value': ("SELECT o.total::char(10485760) AS a0 FROM public.orders o",
                                                  'sql_type_not_allowed'),
    'review-3 varchar over 1,000': ("SELECT CAST(o.status AS varchar(1001)) FROM public.orders o", 'sql_type_not_allowed'),
    'review-3 numeric precision over 100': ("SELECT CAST(o.total AS numeric(101, 2)) FROM public.orders o",
                                            'sql_type_not_allowed'),
    'a name reserved for the platform\'s wrapper': ("SELECT o.total AS __agentogami_bytes FROM public.orders o",
                                                    'sql_reserved_name'),
    # review 1, finding 6: an unapproved input column by bare name in ORDER BY (not an output name)
    'ORDER BY a bare unapproved input name': ("SELECT c.name FROM public.customers c ORDER BY email",
                                              'sql_column_not_approved'),
    'system_user': ("SELECT o.id, system_user FROM public.orders o", 'sql_unknown_name'),
    # review 2, finding 1: the amplifier (string building that stacks across WITH parts, wide char casts)
    'review-2 the reviewer\'s amplifier': (
        "WITH a AS (SELECT concat(" + ', '.join(['o.total::char(1000)'] * 90) + ") AS v FROM public.orders o), "
        "b AS (SELECT concat(" + ', '.join(['a.v'] * 90) + ") AS v FROM a) "
        "SELECT length(b.v) AS p, concat(" + ', '.join(['b.v'] * 10) + ") AS big FROM b", 'sql_string_building_limit'),
    'review-2 concat over a WITH part\'s column': (
        "WITH a AS (SELECT c.name AS v FROM public.customers c) SELECT concat(a.v, a.v) AS w FROM a",
        'sql_string_building_limit'),
    'review-2 || over a derived table\'s column': (
        "SELECT d.v || d.v AS w FROM (SELECT c.name AS v FROM public.customers c) d", 'sql_string_building_limit'),
    'review-2 more string-building inputs than the bound': (
        "SELECT concat(" + ', '.join(['c.name'] * 17) + ") AS w FROM public.customers c", 'sql_string_building_limit'),
    'review-2 wider char casts than the bound': (
        "SELECT " + ', '.join(f'o.total::char(1000) AS w{n}' for n in range(5)) + " FROM public.orders o",
        'sql_string_building_limit'),
    # review 2, finding 3: the call forms of LIKE, ILIKE and EXISTS (sqlglot swaps like's arguments)
    'review-2 like( called as a function': ("SELECT o.id FROM public.orders o WHERE like(o.status, %(p)s)",
                                            'sql_function_not_allowed'),
    'review-2 ilike( called as a function': ("SELECT o.id FROM public.orders o WHERE ilike(o.status, %(p)s)",
                                             'sql_function_not_allowed'),
    'review-2 exists( over no subquery': ("SELECT o.id FROM public.orders o WHERE exists(o.id)", 'sql_function_not_allowed'),
    # review 3: number literals that build megabytes of numeric text on the client's server
    'review-3 a huge exponent': ("SELECT 1e131071 * o.total AS n FROM public.orders o", 'sql_number_too_large'),
    'review-3 a numeric literal over 30 characters': ("SELECT o.total * 1234567890123456789012345678901 FROM public.orders o",
                                                      'sql_number_too_large'),
    'review-3 a negative exponent over the bound': ("SELECT o.total * 1e-101 FROM public.orders o", 'sql_number_too_large'),
    'review-3 round to 16383 places': ("SELECT round(o.total, 16383) FROM public.orders o", 'sql_number_too_large'),
    'review-3 round to a column\'s places': ("SELECT round(o.total, o.id) FROM public.orders o", 'sql_number_too_large'),
    'review-3 round to negative places': ("SELECT round(o.total, -2) FROM public.orders o", 'sql_number_too_large'),
    # values only as binds
    'a quoted value': ("SELECT o.id FROM public.orders o WHERE o.status = 'completed'", 'sql_value_not_bound'),
    'a bind that is not declared': ("SELECT o.id FROM public.orders o WHERE o.status = %(s)s", 'parameters_refused'),
    'an anonymous bind': ("SELECT o.id FROM public.orders o WHERE o.status = ?", 'parameters_refused'),
}
PARAMETERS = {'review-2 like( called as a function': {'p': 'x'}, 'review-2 ilike( called as a function': {'p': 'x'},
              'query_to_xml runs SQL text': {'q': 'x', 'n': ''}, 'ts_stat runs SQL text': {'q': 'x'},
              'dblink in the SELECT list': {'c': 'x', 'q': 'y'}, 'dblink as a table': {'c': 'x', 'q': 'y'},
              'pg_read_file': {'p': 'postgresql.conf'}, 'pg_notify': {'c': 'x', 'p': 'y'},
              'set_config switches the timeout off': {'k': 'statement_timeout', 'v': '0'},
              'current_setting': {'k': 'x'}, 'lo_import reads a file': {'p': '/etc/hostname'},
              'a regular expression': {'p': 'x'}, 'a column outside the list in WHERE': {'e': 'x'},
              'an unqualified column in a correlated subquery': {'e': 'x'}}


@pytest.mark.parametrize('attack', sorted(ATTACKS))
def test_each_attack_is_refused_with_its_named_reason(attack):
    sql, code = ATTACKS[attack]
    assert refused(sql, PARAMETERS.get(attack)) == code


def test_the_database_runs_the_sql_generated_from_the_checked_tree():
    """Review 1, finding 1: never the model's text. The statement sent is the wrapper around `tree.sql(dialect='postgres')`,
    which parses back to the same tree; a value the model wrote stays a bind."""
    import sqlglot
    sql = ("SELECT o.id FROM public.orders o WHERE o.placed_at > now() - interval '30 days' AND o.status = %(s)s "
           "ORDER BY o.placed_at DESC LIMIT 5")
    query = FreeQuery(ACCESS, sql, {'s': "O'Neill; Hale"})
    generated = sqlglot.parse_one(sql, read='postgres').sql(dialect='postgres')
    assert query.generated == generated and 'CURRENT_TIMESTAMP' in generated and 'now()' not in generated
    statement, values = query.bind()
    assert f'({generated}) AS __agentogami_rows' in statement and sql not in statement
    assert values['s'] == "O'Neill; Hale" and values['__row_cap'] == FREE_ROW_CAP + 1


def test_parameters_carry_values_only():
    sql = "SELECT o.id FROM public.orders o WHERE o.status = %(status)s"
    for parameters in ({}, {'status': 'x', 'unused': 1}, {'status': {'nested': 1}}, {'status': None},
                       {'status': float('nan')}, {'__row_cap': 5, 'status': 'x'}, {'status': 'x' * 1001}):
        assert refused(sql, parameters) == 'parameters_refused', parameters
    assert refused("SELECT o.id FROM public.orders o WHERE o.total % 2 = 0") == 'parameters_refused'


def test_the_wrapper_is_checked_whole():
    """The shape check already refuses an early close; the wrapper parse is the second, independent check: a model tree that
    is not exactly the tree inside the wrapped statement is refused."""
    from agentogami.adapters.sql import free
    tree = free._parse_one("SELECT o.id FROM public.orders o")
    with pytest.raises(SqlRefused) as caught:
        free._check_wrapper("SELECT c.id FROM public.customers c", tree)
    assert caught.value.code == 'sql_bracket_escape'


def test_the_access_list_itself_is_strict():
    for tables in ({}, {'pg_catalog.pg_roles': ('rolname',)}, {'information_schema.tables': ('table_name',)},
                   {'public.Orders': ('id',)}, {'orders': ('id',)}, {'public.orders': ()}, {'public.orders': ('ID',)},
                   {'public.orders': ('id', 'id')}, {f'public.t{n}': ('id',) for n in range(31)},
                   {f'public.t{n}': tuple(f'c{m}' for m in range(60)) for n in range(6)}):
        with pytest.raises(ValueError):
            FreeSqlAccess('ask_database', tables)
    for row_cap, timeout_ms in ((0, 1000), (101, 1000), (10, 30_001), (True, 1000)):
        with pytest.raises(ValueError):
            FreeSqlAccess('ask_database', {'public.orders': ('id',)}, row_cap=row_cap, timeout_ms=timeout_ms)


MARKED = FreeSqlAccess('ask_database', {'public.zz': ('m1', 'm2', 'm3', 'm4'),
                                         'public.orders': ('id', 'customer_id', 'placed_at', 'status', 'total')})


def _accepted(sql, parameters=None):
    try:
        FreeQuery(MARKED, sql, parameters or {})
        return True
    except SqlRefused:
        return False


def _columns(sql):
    import sqlglot
    from sqlglot import exp
    return {(column.table, column.name) for column in sqlglot.parse_one(sql, read='postgres').find_all(exp.Column)}


def _sqlglot_names():
    import sqlglot
    from sqlglot.dialects.postgres import Postgres
    return sorted({name.lower() for name in (*Postgres.Parser.FUNCTIONS, *sqlglot.parser.Parser.FUNCTIONS,
                                             *Postgres.Parser.FUNCTION_PARSERS, *sqlglot.parser.Parser.FUNCTION_PARSERS)}
                  | {getattr(token, 'name', str(token)).lower() for token in (*Postgres.Parser.NO_PAREN_FUNCTIONS,
                                                                             *sqlglot.parser.Parser.NO_PAREN_FUNCTIONS)})


def test_every_argument_of_every_allowed_function_is_in_the_tree_it_was_checked_on():
    """Review 1, finding 1, the pin: a marker column in every argument position, at every arity from 0 to 4, of every function
    name the pinned sqlglot knows (FUNCTIONS, FUNCTION_PARSERS, NO_PAREN_FUNCTIONS) and of our own names. A statement the
    checker accepts has every marker in its tree: no argument is ever dropped unseen (date_trunc's third was)."""
    from agentogami.adapters.sql.free import ALLOWED_FUNCTION_NAMES
    import sqlglot
    assert sqlglot.__version__ == '27.29.0'
    accepted = set()
    for name in sorted(set(_sqlglot_names()) | ALLOWED_FUNCTION_NAMES | {'date_part', 'div', 'iif', 'if', 'like'}):
        if not name.isidentifier():
            continue
        for arity in range(5):
            markers = [f'zz.m{n + 1}' for n in range(arity)]
            sql = f"SELECT {name}({', '.join(markers)}) AS x FROM public.zz zz"
            if _accepted(sql):
                accepted.add(name)
                assert {('zz', marker[3:]) for marker in markers} <= _columns(sql), sql
    # date_trunc's real shape: a unit literal, then markers in every further position
    for arity in range(1, 4):
        sql = "SELECT date_trunc('day'" + ''.join(f', zz.m{n + 1}' for n in range(arity)) + ') AS x FROM public.zz zz'
        if _accepted(sql):
            assert {('zz', f'm{n + 1}') for n in range(arity)} <= _columns(sql), sql
    # keyword syntax sqlglot also reads as a call (EXISTS, LIKE, CURRENT_DATE, CURRENT_TIMESTAMP): its tree is checked, and
    # its arguments, as above, are all in it
    assert accepted <= ALLOWED_FUNCTION_NAMES | {'exists', 'like', 'current_date', 'current_timestamp'}, \
        accepted - ALLOWED_FUNCTION_NAMES


# The reviewer's dropped-token corpus (drop.py): node classes with optional parts, every allowed construct at odd arities.
DROP_CORPUS = [
    "SELECT o.id FROM public.orders o ORDER BY o.id NULLS FIRST",
    "SELECT o.id FROM public.orders o LIMIT 1 OFFSET 1 ROWS",
    "SELECT count(DISTINCT o.id) FROM public.orders o", "SELECT count(ALL o.id) FROM public.orders o",
    "SELECT sum(o.total ORDER BY o.id) FROM public.orders o",
    "SELECT substring(o.status FROM 1 FOR 2) FROM public.orders o", "SELECT substring(o.status, 1, 2, 3) FROM public.orders o",
    "SELECT substring(o.status SIMILAR o.status ESCAPE o.status) FROM public.orders o",
    "SELECT trim(BOTH o.status FROM o.status) FROM public.orders o", "SELECT trim(o.status, o.status) FROM public.orders o",
    "SELECT trim(LEADING FROM o.status, o.status) FROM public.orders o", "SELECT round(o.total, 2, 3) FROM public.orders o",
    "SELECT abs(o.total, 2) FROM public.orders o", "SELECT lower(o.status, o.id) FROM public.orders o",
    "SELECT coalesce(o.status, o.id, o.total) FROM public.orders o", "SELECT nullif(o.status, o.id, o.total) FROM public.orders o",
    "SELECT count(o.id, o.status) FROM public.orders o", "SELECT sum(o.id, o.status) FROM public.orders o",
    "SELECT extract(year FROM o.placed_at, o.id) FROM public.orders o",
    "SELECT now(o.id) FROM public.orders o", "SELECT current_timestamp(o.id) FROM public.orders o",
    "SELECT to_char(o.placed_at, o.status, o.id) FROM public.orders o", "SELECT length(o.status, o.id) FROM public.orders o",
    "SELECT o.id FROM public.orders o WHERE o.status LIKE o.status ESCAPE o.status",
    "SELECT o.id FROM public.orders o WHERE o.id BETWEEN SYMMETRIC 1 AND 2",
    "SELECT CAST(o.id AS text FORMAT o.status) FROM public.orders o", "SELECT o.id::numeric(10, 2, 3) FROM public.orders o",
    "SELECT o.id::varchar(o.id) FROM public.orders o", "SELECT interval '1' day to second(3) FROM public.orders o",
    "SELECT o.placed_at::timestamp(3) with time zone FROM public.orders o",
    "SELECT o.id FROM public.orders o GROUP BY ALL o.id", "SELECT o.id FROM public.orders o GROUP BY DISTINCT o.id",
    "SELECT date_trunc('day', o.placed_at, o.status) FROM public.orders o",
    "SELECT ceiling(o.total, o.id) FROM public.orders o", "SELECT floor(o.total, o.id) FROM public.orders o",
    "SELECT ceil(o.total, o.id) FROM public.orders o", "SELECT CASE o.id WHEN 1 THEN 2 ELSE 3 END FROM public.orders o",
    "SELECT o.total * 1.5e3 FROM public.orders o", "SELECT -o.total FROM public.orders o",
    "SELECT o.id FROM public.orders o WHERE o.id IN (1, o.customer_id)", "SELECT o.id FROM public.orders o LIMIT 1, 2",
    "SELECT o.id FROM public.orders o WHERE o.id = 1::int", "SELECT o.id FROM public.orders o WHERE o.status = %(a)s::text",
]


@pytest.mark.parametrize('sql', DROP_CORPUS)
def test_a_statement_the_checker_accepts_keeps_every_column_and_value_it_names(sql):
    """Review 1, finding 1, the second guard: every `alias.column` the text names is a column of the checked tree, and every
    identifier, number and string token is in the SQL generated from that tree, or the statement is refused."""
    import sqlglot
    from sqlglot.tokens import TokenType
    parameters = {'a': 'x'} if '%(a)s' in sql else {}
    if not _accepted(sql, parameters):
        return
    tokens = sqlglot.tokenize(sql, read='postgres')
    named = {(tokens[i].text, tokens[i + 2].text) for i in range(len(tokens) - 2)
             if tokens[i].token_type is TokenType.VAR and tokens[i + 1].token_type is TokenType.DOT and tokens[i].text != 'public'}
    assert named <= _columns(sql), sql
    generated = FreeQuery(MARKED, sql, parameters).generated.lower()
    for token in tokens:
        if token.token_type in (TokenType.NUMBER, TokenType.STRING):
            assert token.text.lower() in generated, (sql, token.text)


def test_every_refusal_has_a_sentence():
    assert all(isinstance(text, str) and text.endswith(('.', ')')) for text in REFUSALS.values())


def test_review_1_a_column_named_like_a_whole_row_function_is_never_approved():
    """Review 1 (5): `r.row_to_json` is `row_to_json(r)`, the whole row, once the table has no such column (dropped after the
    approval). Such a name cannot be on the list."""
    for name in ('row_to_json', 'to_json', 'to_jsonb', 'json_agg', 'array_agg', 'record_out', 'rank', 'count'):
        with pytest.raises(ValueError, match='whole row'):
            FreeSqlAccess('ask_database', {'public.regions': ('id', name)})


def test_review_1_an_approved_column_named_like_a_value_keyword_is_still_refused():
    """Review 1 (6): PostgreSQL reads `user`, `session_user`, `system_user` as values, not as the approved column; the
    keyword rule (not the column check) refuses them, so this fails if the rule is emptied."""
    access = FreeSqlAccess('ask_database', {'public.accounts': ('id', 'user', 'session_user', 'system_user')})
    for sql in ('SELECT user FROM public.accounts', 'SELECT a.user FROM public.accounts a',
                'SELECT session_user FROM public.accounts', 'SELECT system_user FROM public.accounts'):
        with pytest.raises(SqlRefused) as caught:
            FreeQuery(access, sql, {})
        assert caught.value.code == 'sql_unknown_name', sql


def test_review_2_ordinary_string_building_and_like_and_exists_still_pass():
    """The bound leaves the everyday forms alone: a join of two names over approved tables, LIKE as an operator (also with
    a bracketed pattern and NOT), and EXISTS over a subquery."""
    for sql, parameters in (
            ("SELECT c.name || %(sep)s || c.name AS label, concat(c.name, %(sep)s) AS tagged FROM public.customers c",
             {'sep': ' / '}),
            ("SELECT o.id FROM public.orders o WHERE o.status LIKE %(p)s", {'p': 'x%'}),
            ("SELECT o.id FROM public.orders o WHERE o.status NOT LIKE (%(p)s)", {'p': 'x%'}),
            ("SELECT o.id FROM public.orders o WHERE o.status ILIKE %(p)s", {'p': 'x%'}),
            ("SELECT c.id FROM public.customers c WHERE EXISTS (SELECT 1 FROM public.orders o WHERE o.customer_id = c.id)", {}),
            ("SELECT CAST(o.status AS varchar(1000)) AS s, CAST(o.id AS char(10)) AS i FROM public.orders o", {})):
        FreeQuery(ACCESS, sql, parameters)


def test_review_3_ordinary_money_and_percentage_arithmetic_still_passes():
    for sql in ("SELECT round(sum(o.total) * 1.2, 2) AS gross, round(100.0 * count(*) / 7, 1) AS pct FROM public.orders o",
                "SELECT round(o.total) AS whole, round(o.total, 100) AS fine, o.total * 1.5e3 FROM public.orders o",
                "SELECT o.id FROM public.orders o WHERE o.total > 999999999.99 LIMIT 10"):
        FreeQuery(ACCESS, sql, {})


def test_d634_a_statement_the_server_rejected_is_the_agents_and_names_only_its_sqlstate():
    """review 1 (1), by structure: an error the server raised on the agent's statement (missing GROUP BY, division by zero)
    is `sql_statement_failed` with the five-character SQLSTATE and nothing of the server's message (which can quote data), so the
    agent can fix its SQL; a connection-class failure (SQLSTATE class 08, an administrator's shutdown, a driver error without a
    SQLSTATE) stays `database_unavailable`."""
    import psycopg
    from agentogami.adapters.sql import SqlResult
    from agentogami.adapters.sql.postgres import _statement_refusal
    for error, code, state in ((psycopg.errors.GroupingError('column "o.label" must appear in the GROUP BY clause'),
                                'sql_statement_failed', '42803'),
                               (psycopg.errors.DivisionByZero('division by zero'), 'sql_statement_failed', '22012'),
                               (psycopg.errors.ConnectionFailure('gone'), 'database_unavailable', None),
                               (psycopg.errors.AdminShutdown('terminating'), 'database_unavailable', None),
                               (psycopg.OperationalError('server closed the connection unexpectedly'), 'database_unavailable', None)):
        refusal = _statement_refusal(error)
        assert (refusal.code, getattr(refusal, 'sqlstate', None)) == (code, state), error
        assert 'GROUP BY' not in str(refusal) and 'zero' not in str(refusal)
    assert SqlResult(False, 'sql_statement_failed', sqlstate='42803').sqlstate == '42803'
    # only a fixed five-character code crosses, and only with its own error
    assert SqlResult(False, 'sql_statement_failed', sqlstate='column "x" of salaries').sqlstate is None
    assert SqlResult(False, 'database_unavailable', sqlstate='42803').sqlstate is None
    assert SqlResult(True).sqlstate is None


def test_d634_the_databases_own_trouble_and_a_missing_grant_are_not_the_agents_sql():
    """follow-up: resources (53), system I/O (58), internal (XX) and the server's own shutdown or recovery (57P04, 57P05) are
    `database_unavailable`; a missing SELECT grant on an approved table (42501) is the platform's set-up, its own fixed code, which
    the agent cannot fix and the self-test counts as "could not run"."""
    import psycopg
    from agentogami.adapters.sql.postgres import _statement_refusal
    from agentogami.hosts.test_world import FREE_SQL_NOT_RUN
    class Raised(psycopg.Error):
        sqlstate = None
    for state in ('53300', '53100', '58030', 'XX000', 'XX001', '57P04', '57P05'):
        error = type('E' + state, (Raised,), {'sqlstate': state})('server text with data')
        refusal = _statement_refusal(error)
        assert (refusal.code, refusal.sqlstate) == ('database_unavailable', None), state
    refusal = _statement_refusal(psycopg.errors.InsufficientPrivilege('permission denied for table staff_salaries'))
    assert (refusal.code, refusal.sqlstate) == ('credential_grant_missing', None)
    assert 'credential_grant_missing' in FREE_SQL_NOT_RUN and 'sql_statement_failed' not in FREE_SQL_NOT_RUN
    from agentogami.adapters.sql.free import REFUSALS
    assert 'SELECT' in REFUSALS['credential_grant_missing']


def test_d634_the_brains_query_try_names_the_statement_failure_and_the_grant():
    from agentogami.hosts.brain_trials import READ_FAILED, read_error
    said = read_error('sql_statement_failed', '42803')
    assert '42803' in said and said != READ_FAILED
    assert 'SELECT' in read_error('credential_grant_missing') and read_error('credential_grant_missing') != READ_FAILED
    assert read_error('sql_statement_failed', 'not a state') == read_error('sql_statement_failed')
