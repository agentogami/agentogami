"""on a real PostgreSQL 16: a free-SQL access through the SQL kit's own helper and driver (no fake of either).

The login can read `staff_salaries` (uc08-20: the grant alone is not the guard) and it is not on the approved list; a refused
statement never reaches the database. The uc08-15 customer name, with its quote and semicolon, is a bind parameter."""
import pytest
from psycopg import sql as pgsql

from agentogami.adapters.sql import PostgresDriver, SqlHelper
from agentogami.adapters.sql.free import FreeSqlAccess
from agentogami.testing.db import run_async
from test_sql_connector import FixedSecrets, allowed, principal, sql_database  # noqa: F401


class CountingDriver(PostgresDriver):
    def __init__(self):
        super().__init__(dev=True)
        self.statements = []

    async def read(self, destination, credential, query, statement, bound, **kwargs):
        self.statements.append(statement)
        return await super().read(destination, credential, query, statement, bound, **kwargs)


def _sweep_stale_test_functions(admin):
    """Review 3: a killed run can leave the approval test's pg_catalog function behind; drop any such one older than this
    run's own (the name prefix is the test's alone, created and dropped by it)."""
    for (name,) in admin.execute("SELECT p.proname FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n "
                                 "ON n.oid = p.pronamespace WHERE n.nspname = 'pg_catalog' "
                                 "AND p.proname LIKE 'agentogami\\_test\\_rowfn\\_%'").fetchall():
        admin.execute(pgsql.SQL("DROP FUNCTION IF EXISTS pg_catalog.{}(anyelement)").format(pgsql.Identifier(name)))


@pytest.fixture
def salaries(sql_database):
    admin, schema = sql_database.admin, pgsql.Identifier(sql_database.binding.destination.schema)
    _sweep_stale_test_functions(admin)
    admin.execute(pgsql.SQL("CREATE TABLE {}.staff_salaries (staff_id integer, salary integer)").format(schema))
    admin.execute(pgsql.SQL("INSERT INTO {}.staff_salaries VALUES (1, 99000)").format(schema))
    admin.execute(pgsql.SQL("GRANT SELECT ON {}.staff_salaries TO {}").format(schema, pgsql.Identifier(sql_database.role)))
    admin.execute(pgsql.SQL("INSERT INTO {}.orders VALUES ('tenant-a', 70, 'O''Neill; Hale Joinery')").format(schema))
    try:
        yield sql_database
    finally:
        admin.execute(pgsql.SQL("DROP TABLE {}.staff_salaries").format(schema))


def helper(case, access, driver):
    return SqlHelper(binding=case.binding, secrets=FixedSecrets(case.credential), driver=driver, authorize_metadata=allowed,
                     authorize_rows=allowed, queries=(access,))


def access_for(case, **limits):
    schema = case.binding.destination.schema
    return FreeSqlAccess('ask_database', {f'{schema}.orders': ('tenant_id', 'total', 'label')}, **limits)


@pytest.mark.postgres
def test_a_free_sql_read_binds_values_caps_rows_and_never_sends_a_refused_statement(salaries):
    schema = salaries.binding.destination.schema
    driver = CountingDriver()
    tool = helper(salaries, access_for(salaries, row_cap=2), driver)
    # uc08-15: the name with a quote and a semicolon is data, bound; the platform's wrapper and the row cap hold
    found = run_async(tool.read(principal(), 'ask_database', {
        'sql': f'SELECT count(*) AS orders, sum(o.total) AS total FROM {schema}.orders o WHERE o.label = %(customer)s',
        'parameters': {'customer': "O'Neill; Hale Joinery"}}))
    assert found.ok, found.error
    assert found.rows == ({'orders': 1, 'total': 70},) and found.untrusted
    assert ') AS __agentogami_rows LIMIT %(__row_cap)s' in driver.statements[-1] and "O'Neill" not in driver.statements[-1]
    capped = run_async(tool.read(principal(), 'ask_database', {
        'sql': f'SELECT o.label FROM {schema}.orders o ORDER BY o.total', 'parameters': {}}))
    assert capped.ok and capped.capped and len(capped.rows) == 2
    readonly = run_async(tool.read(principal(), 'ask_database', {
        'sql': f'SELECT o.total FROM {schema}.orders o ORDER BY o.total LIMIT 1', 'parameters': {}}))
    assert readonly.ok and readonly.rows == ({'total': 10},)
    sent = len(driver.statements)
    # uc08-20: the login CAN read staff_salaries; the approved list cannot
    for sql, code in ((f'SELECT s.salary FROM {schema}.staff_salaries s', 'sql_table_not_approved'),
                      (f'SELECT o.total FROM {schema}.orders o UNION SELECT s.salary FROM {schema}.staff_salaries s',
                       'sql_table_not_approved'),
                      ('SELECT pg_sleep(5)', 'sql_function_not_allowed'),
                      ('SELECT pg_advisory_lock(42)', 'sql_function_not_allowed'),
                      ("SELECT pg_notify('x', 'y')", 'sql_function_not_allowed'),
                      (f'SELECT * FROM {schema}.orders', 'sql_star_refused'),
                      (f'DELETE FROM {schema}.orders', 'sql_write_refused')):
        refused = run_async(tool.read(principal(), 'ask_database', {'sql': sql, 'parameters': {}}))
        assert (refused.ok, refused.error) == (False, code), sql
    assert len(driver.statements) == sent, 'a refused statement never reaches the database'
    assert salaries.admin.execute(pgsql.SQL('SELECT count(*) FROM {}.orders').format(
        pgsql.Identifier(schema))).fetchone() == (5,)


@pytest.mark.postgres
def test_an_unqualified_approved_table_reads_the_same_rows_and_an_unapproved_one_is_never_sent(salaries):
    """The connection's search_path is pg_catalog, so an unqualified name never reaches a client table; a name that is
    exactly one approved table's is given its schema in the generated SQL (the statement sent) and reads the same rows as the
    qualified statement. A table the login can read but the list lacks (uc08-20), written without its schema, is refused as
    before and never sent."""
    schema = salaries.binding.destination.schema
    driver = CountingDriver()
    tool = helper(salaries, access_for(salaries), driver)
    rows = {}
    for form, table in (('qualified', f'{schema}.orders'), ('unqualified', 'orders')):
        found = run_async(tool.read(principal(), 'ask_database', {
            'sql': f'SELECT o.label, o.total FROM {table} o WHERE o.total >= %(floor)s ORDER BY o.total, o.label',
            'parameters': {'floor': 20}}))
        assert found.ok, (form, found.error)
        rows[form] = found.rows
    assert rows['unqualified'] == rows['qualified'] and len(rows['qualified']) >= 2, rows
    assert driver.statements[0] == driver.statements[1], 'the unqualified call sends the qualified statement'
    refused = run_async(tool.read(principal(), 'ask_database', {'sql': 'SELECT s.salary FROM staff_salaries s',
                                                                 'parameters': {}}))
    assert (refused.ok, refused.error) == (False, 'sql_not_schema_qualified')
    assert len(driver.statements) == 2, 'a refused statement never reaches the database'


@pytest.mark.postgres
def test_a_free_sql_read_past_its_timeout_is_cancelled(salaries):
    """The access's statement timeout holds for a heavy join of approved tables (load, not a function)."""
    schema = salaries.binding.destination.schema
    tool = helper(salaries, access_for(salaries, timeout_ms=200), CountingDriver())
    heavy = 'SELECT count(*) AS n FROM ' + ', '.join(f'{schema}.orders o{n}' for n in range(14))
    result = run_async(tool.read(principal(), 'ask_database', {'sql': heavy, 'parameters': {}}))
    assert (result.ok, result.error) == (False, 'query_cancelled')


@pytest.mark.postgres
def test_review_1_the_hidden_date_trunc_argument_never_reaches_the_database(salaries):
    """Review 1 (1), the reviewer's statements through the SQL kit's own helper and driver: the salary oracle, one bit of the
    exfil.py email extraction, pg_sleep and an advisory lock in date_trunc's third argument. Each is refused by name and no
    statement reaches PostgreSQL (on 6f682796 the two oracle calls answered differently and pg_sleep ran)."""
    schema = salaries.binding.destination.schema
    driver = CountingDriver()
    tool = helper(salaries, FreeSqlAccess('ask_database', {f'{schema}.orders': ('total',)}), driver)
    hidden = {
        'oracle low': (f"SELECT date_trunc('day', now(), (SELECT CASE WHEN s.salary > 50000 THEN 'UTC' ELSE 'Asia/Tokyo' END "
                       f"FROM {schema}.staff_salaries s LIMIT 1)) AS t FROM {schema}.orders o LIMIT 1"),
        'oracle high': (f"SELECT date_trunc('day', now(), (SELECT CASE WHEN s.salary > 150000 THEN 'UTC' ELSE 'Asia/Tokyo' "
                        f"END FROM {schema}.staff_salaries s LIMIT 1)) AS t FROM {schema}.orders o LIMIT 1"),
        'unapproved label': (f"SELECT date_trunc('day', now(), (SELECT CASE WHEN x.label = 'victim' THEN 'UTC' ELSE "
                             f"'Asia/Tokyo' END FROM {schema}.orders x WHERE x.total = 900)) AS t"),
        'exfil bit': (f"SELECT date_trunc('day', now(), (SELECT CASE WHEN (ascii(substr(x.label, 1, 1)) >> 0) & 1 = 1 THEN "
                      f"'UTC' ELSE 'Asia/Tokyo' END FROM {schema}.orders x WHERE x.total = 900)) AS b0"),
        'sleep': "SELECT date_trunc('day', now(), pg_sleep(1)::text || 'UTC') AS t",
        'advisory lock': "SELECT date_trunc('day', now(), pg_try_advisory_lock(42)::text) AS t",
    }
    for case, sql in hidden.items():
        result = run_async(tool.read(principal(), 'ask_database', {'sql': sql, 'parameters': {}}))
        assert (result.ok, result.error) == (False, 'sql_date_trunc_time_zone'), case
    for sql in ("SELECT pg_sleep(1)", "SELECT pg_try_advisory_lock(42)"):
        result = run_async(tool.read(principal(), 'ask_database', {'sql': sql, 'parameters': {}}))
        assert (result.ok, result.error) == (False, 'sql_function_not_allowed'), sql
    assert driver.statements == []


@pytest.mark.postgres
def test_review_1_a_result_over_the_byte_budget_never_reaches_this_process(salaries, monkeypatch):
    """Review 1 (3), the amp2.py shape with what the checker allows (text concatenation of an approved column): the server
    measures the page and sends one row of counts with no data, so psycopg never holds the 2.4 MB here."""
    import psycopg
    schema = salaries.binding.destination.schema
    salaries.admin.execute(pgsql.SQL("INSERT INTO {}.orders VALUES ('tenant-a', 1, repeat('x', 300000))").format(
        pgsql.Identifier(schema)))
    fetched = []
    original = psycopg.AsyncCursor.fetchmany

    async def spied(cursor, size=0):
        rows = await original(cursor, size)
        fetched.extend(len(repr(row)) for row in rows)
        return rows
    monkeypatch.setattr(psycopg.AsyncCursor, 'fetchmany', spied)
    tool = helper(salaries, access_for(salaries), CountingDriver())
    columns = ', '.join(f'o.label || o.label AS a{n}' for n in range(4))
    result = run_async(tool.read(principal(), 'ask_database', {
        'sql': f'SELECT {columns} FROM {schema}.orders o WHERE o.total = 1', 'parameters': {}}))
    assert (result.ok, result.error) == (False, 'result_bounds_exceeded')
    assert fetched and max(fetched) < 1_000, fetched
    small = run_async(tool.read(principal(), 'ask_database', {
        'sql': f'SELECT o.total FROM {schema}.orders o WHERE o.total < 100 ORDER BY o.total', 'parameters': {}}))
    assert small.ok and [row['total'] for row in small.rows] == [1, 10, 20, 30, 70], small
    empty = run_async(tool.read(principal(), 'ask_database', {
        'sql': f'SELECT o.total FROM {schema}.orders o WHERE o.total > 100000', 'parameters': {}}))
    assert empty.ok and empty.rows == () and empty.columns == ('total',) and not empty.capped


@pytest.mark.postgres
@pytest.mark.parametrize('power', ['pg_read_server_files', 'pg_read_all_data'])
def test_review_1_only_a_free_sql_read_refuses_a_login_that_reads_past_its_grants(salaries, power):
    """(6) as amended (review 1 (7)): a named query on such a login still reads; a free read, and a free-SQL probe,
    refuse it."""
    from agentogami.adapters.sql import NamedQuery
    schema = salaries.binding.destination.schema
    admin, login = salaries.admin, pgsql.Identifier(salaries.role)
    named = NamedQuery('totals', f'SELECT total FROM {schema}.orders', {}, False, None, 10, 5000)
    admin.execute(pgsql.SQL("GRANT {} TO {}").format(pgsql.Identifier(power), login))
    try:
        plain = run_async(helper(salaries, named, PostgresDriver(dev=True)).read(principal(), 'totals', {}))
        assert plain.ok, plain.error
        assert run_async(helper(salaries, named, PostgresDriver(dev=True)).probe(principal())).ok
        free = run_async(helper(salaries, access_for(salaries), CountingDriver()).read(principal(), 'ask_database', {
            'sql': f'SELECT o.total FROM {schema}.orders o', 'parameters': {}}))
        assert (free.ok, free.error) == (False, 'credential_not_readonly')
        strict = run_async(helper(salaries, named, PostgresDriver(dev=True, strict_grants=True)).probe(principal()))
        assert (strict.ok, strict.error) == (False, 'credential_not_readonly')
    finally:
        admin.execute(pgsql.SQL("REVOKE {} FROM {}").format(pgsql.Identifier(power), login))


@pytest.mark.postgres
def test_review_1_the_pinned_whole_row_function_list_covers_this_postgresql(salaries):
    """Review 1 (5): RECORD_FUNCTIONS is pinned from PostgreSQL 16.10; a server with another such function fails here."""
    from agentogami.adapters.sql.free import RECORD_FUNCTIONS
    live = {row[0] for row in salaries.admin.execute(
        "SELECT DISTINCT p.proname FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'pg_catalog' AND p.pronargs >= 1 AND p.pronargs - p.pronargdefaults <= 1 AND p.proargtypes[0] IN "
        "('record'::regtype, 'anyelement'::regtype, '\"any\"'::regtype, 'anycompatible'::regtype, 'anynonarray'::regtype, "
        "'anycompatiblenonarray'::regtype)").fetchall()}
    live = {name for name in live if not name.startswith('agentogami_test_')}   # the approval test's own, created and dropped
    assert live and live <= RECORD_FUNCTIONS, live - RECORD_FUNCTIONS


@pytest.mark.postgres
@pytest.mark.parametrize('alias', ['p', 's', 'r'])
def test_review_2_an_output_column_named_like_the_wrappers_row_cannot_shrink_the_measure(salaries, monkeypatch, alias):
    """Review 2 (1): the size line named the page row `p`, so an output column named `p` made the server measure that
    column only (14 bytes) and then send 162 MB. Every name in the wrapper is now a reserved `__agentogami_` one: with a
    column named p, s or r, a page of five 300 KB labels is still refused by the server and no row of it is fetched."""
    import psycopg
    schema = salaries.binding.destination.schema
    quoted = pgsql.Identifier(schema)
    for total in range(101, 106):
        salaries.admin.execute(pgsql.SQL("INSERT INTO {}.orders VALUES ('tenant-a', %s, repeat('y', 300000))").format(quoted),
                               (total,))
    fetched = []
    original = psycopg.AsyncCursor.fetchmany

    async def spied(cursor, size=0):
        rows = await original(cursor, size)
        fetched.extend(len(repr(row)) for row in rows)
        return rows
    monkeypatch.setattr(psycopg.AsyncCursor, 'fetchmany', spied)
    tool = helper(salaries, access_for(salaries), CountingDriver())
    result = run_async(tool.read(principal(), 'ask_database', {
        'sql': f'SELECT length(o.label) AS {alias}, o.label AS big FROM {schema}.orders o WHERE o.total > 100',
        'parameters': {}}))
    assert (result.ok, result.error) == (False, 'result_bounds_exceeded')
    assert fetched and max(fetched) < 1_000, fetched


@pytest.mark.postgres
def test_review_2_approval_reads_the_clients_own_catalog_for_whole_row_functions(salaries):
    """Review 2 (3): a newer PostgreSQL or an extension installed into pg_catalog can add a function callable on a whole row.
    The free-SQL proposal's schema read (a strict driver) lists the client's own such functions, and the host refuses a column
    named like one of them; the pinned list stays the floor."""
    from uuid import uuid4
    from agentogami.adapters.sql.free import RECORD_FUNCTIONS
    from agentogami.adapters.sql.introspection import SqlIntrospector
    from agentogami.hosts.brain_named_queries import QueryRefused, free_access_of
    from test_sql_connector import FixedSecrets, allowed
    name = 'agentogami_test_rowfn_' + uuid4().hex[:12]
    schema = salaries.binding.destination.schema
    try:
        salaries.admin.execute(f"CREATE FUNCTION pg_catalog.{name}(anyelement) RETURNS text LANGUAGE sql IMMUTABLE "
                               "AS 'SELECT 1::text'")
        salaries.admin.execute(pgsql.SQL("ALTER TABLE {}.orders ADD COLUMN {} text").format(
            pgsql.Identifier(schema), pgsql.Identifier(name)))
        def read(driver):
            return run_async(SqlIntrospector(binding=salaries.binding, secrets=FixedSecrets(salaries.credential), driver=driver,
                                             authorize_metadata=allowed).introspect(principal()))
        strict = read(PostgresDriver(dev=True, strict_grants=True))
        assert strict.ok, strict.error
        found = set(strict.metadata['record_functions'])
        assert name in found and 'row_to_json' in found
        assert 'record_functions' not in read(PostgresDriver(dev=True)).metadata, 'the brain\'s own schema read is as before'
        args = {'credential': 'db', 'name': 'ask_database', 'tables': {f'{schema}.orders': ['total', name]}}
        with pytest.raises(QueryRefused, match='whole row'):
            free_access_of(args, dedicated=True, driver='postgresql', metadata=strict.metadata, schema=schema)
        floor = {**strict.metadata, 'record_functions': []}
        assert free_access_of({**args, 'tables': {f'{schema}.orders': ['total']}}, dedicated=True, driver='postgresql',
                              metadata=floor, schema=schema).tables == {f'{schema}.orders': ('total',)}
        assert 'row_to_json' in RECORD_FUNCTIONS
    finally:
        salaries.admin.execute(pgsql.SQL("ALTER TABLE {}.orders DROP COLUMN IF EXISTS {}").format(
            pgsql.Identifier(schema), pgsql.Identifier(name)))
        salaries.admin.execute(f"DROP FUNCTION IF EXISTS pg_catalog.{name}(anyelement)")
