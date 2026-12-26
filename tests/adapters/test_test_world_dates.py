"""The self-test's database runs the ordinary date and time SQL of a saved query. A sum per month was refused as SQL it could not run, so
no question about it was ever tested. The list stays an allow-list of functions that only compute: every other call is refused."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentogami.adapters.sql import NamedQuery, SqlRefused
from agentogami.testing.db import run_async
from world_support import world_sql

WORLD = 'quality_' + '0' * 32
NOW = datetime.now(timezone.utc)
PLACED = {1: '2024-01-15T10:00:00+00:00', 2: '2024-01-20T10:00:00+00:00', 3: '2024-02-01T00:30:00+00:00',
          4: (NOW - timedelta(days=2)).isoformat()}
TOTALS = {1: 100, 2: 50, 3: 70, 4: 5}

BY_MONTH = """SELECT TO_CHAR(DATE_TRUNC('month', o.placed_at AT TIME ZONE 'UTC'), 'YYYY-MM') AS month, TRIM(o.currency) AS currency,
SUM(o.total) AS revenue FROM shop.orders o WHERE o.placed_at >= DATE_TRUNC('year', CAST(%(start)s AS timestamptz))
AND o.placed_at < DATE_TRUNC('year', CAST(%(start)s AS timestamptz)) + INTERVAL '1 year'
GROUP BY DATE_TRUNC('month', o.placed_at AT TIME ZONE 'UTC'), TRIM(o.currency) ORDER BY 1"""


def fixture():
    kinds = {'id': 'integer', 'placed_at': 'timestamp with time zone', 'day': 'date', 'currency': 'text', 'total': 'integer'}
    rows = [{'id': n, 'placed_at': at, 'day': at[:10], 'currency': 'EUR ', 'total': TOTALS[n]} for n, at in PLACED.items()]
    return {'schema': {'engine': 'postgresql', 'schemas': [{'name': 'shop', 'tables': [{'name': 'orders', 'columns': [
        {'name': key, 'type': kind, 'nullable': False} for key, kind in kinds.items()], 'primary_keys': ['id'], 'foreign_keys': [],
        'row_count': 4}]}]}, 'sample_rows': {}, 'synthetic_rows': {'orders': rows}, 'row_cap': 200}


def one(expression):
    return f'SELECT {expression} AS v FROM shop.orders o WHERE o.id = 3'


def ids(condition):
    return f'SELECT o.id AS v FROM shop.orders o WHERE {condition} ORDER BY o.id'


ANSWERS = [   # (the SQL, its arguments, the values it returns)
    (BY_MONTH, {'start': '2024-06-01'}, [('2024-01', 'EUR', 150), ('2024-02', 'EUR', 70)]),
    (BY_MONTH, {'start': '1999-06-01'}, []),   # a month with no rows is an answer, not a failure
    (one("date_trunc('month', o.placed_at, 'America/New_York') = '2024-01-01 05:00+00'"), {}, [(True,)]),   # its time zone is kept
    (one("to_char(o.placed_at AT TIME ZONE 'UTC', 'FMMonth YYYY, HH24:MI')"), {}, [('February 2024, 00:30',)]),
    (one("to_char(o.total, 'FM999.00')"), {}, [('70.00',)]),
    (one('CAST(EXTRACT(month FROM o.day) AS integer)'), {}, [(2,)]),
    (one("CAST(date_part('isodow', o.day) AS integer)"), {}, [(4,)]),
    (one("o.day = to_date('2024-02', 'YYYY-MM') AND o.day = make_date(2024, 2, 1) AND o.day = date '2024-02-01'"), {}, [(True,)]),
    (one("date(o.placed_at AT TIME ZONE 'UTC')"), {}, [('2024-02-01',)]),
    (one("to_timestamp('2024-02', 'YYYY-MM') < now() AND to_timestamp(0) < now()"), {}, [(True,)]),
    (one("CAST(EXTRACT(day FROM age(date '2024-02-05', o.day)) AS integer)"), {}, [(4,)]),
    (one("nullif(greatest(floor(1.5), ceil(1.5)), least(3, 4))"), {}, [('2',)]),
    (ids("o.placed_at >= now() - interval '30 days'"), {}, [(4,)]),
    (ids("o.placed_at >= now() - make_interval(days => %(days)s)"), {'days': 30}, [(4,)]),
    (ids("o.day >= current_date - %(days)s * interval '1' day"), {'days': 30}, [(4,)]),
    (ids("o.day BETWEEN current_date - 30 AND current_date"), {}, [(4,)]),
    ("SELECT count(*) FILTER (WHERE o.day < current_date - 30) AS v FROM shop.orders o", {}, [(3,)]),
]


@pytest.mark.postgres
def test_the_ordinary_date_queries_run_and_give_the_right_rows(pg_schema):
    adapter = world_sql()

    async def scenario():
        engine, name = pg_schema.engine(), 'quality_' + uuid4().hex
        world, found = adapter.ScratchPostgres(engine), []
        try:
            async with world.locked(name) as conn:
                await world.create(conn, name, adapter.validate_database(fixture()))
            for sql, arguments, _ in ANSWERS:
                query = NamedQuery('sales', sql, {key: type(value) for key, value in arguments.items()}, False, None, 10, 5000)
                try:
                    result = await world.read(name, query, arguments, 't1', source_schema='shop', tables={'orders'})
                    found.append([tuple(str(value) if type(value).__name__ in ('Decimal', 'date') else value for value in row.values())
                                  for row in result.rows])
                except SqlRefused as refused:
                    found.append((refused.code, refused.sqlstate))
        finally:
            async with world.locked(name) as conn:
                await world.drop(conn, name)
            await engine.dispose()
        return found
    found = run_async(scenario())
    assert [(sql, rows) for (sql, _, _), rows in zip(ANSWERS, found)] == [(sql, rows) for sql, _, rows in ANSWERS]


@pytest.mark.parametrize('expression', [
    'pg_sleep(1)', "pg_read_file('/etc/passwd')", "current_setting('data_directory')", "set_config('a.b', 'c', false)",
    "dblink('host=10.0.0.9', 'SELECT 1')", "lo_import('/etc/passwd')", "query_to_xml('SELECT 1', true, true, '')", 'version()',
    'clock_timestamp()', 'random()', 'txid_current()', 'pg_backend_pid()', 'generate_series(1, 9)', 'inet_server_addr()',
    "pg_catalog.date_trunc('month', o.placed_at)", "shop.to_char(o.placed_at, 'YYYY')", '"shop"."now"()', '"date_trunc"(\'month\', o.day)',
    "CAST(pg_read_file('/etc/passwd') AS date)", "CAST('pg_authid' AS regclass)", 'CAST(o.id AS shop.secret)', 'age(o.xmin)',
    "date_trunc('month', pg_sleep(1))", "extract(year FROM pg_sleep(1))", "pg_sleep(1) AT TIME ZONE 'UTC'",
    "to_char(o.placed_at, current_setting('x'))", 'make_interval(days => pg_backend_pid())', "to_char(o.day, repeat('Month', 1000000))",
    "to_char(o.day, o.currency)", "nullif(pg_sleep(1), 1)", 'current_user', "repeat('x', 1000000)",
])
def test_a_function_outside_the_list_is_refused_wherever_it_stands(expression):
    for sql in (one(expression), f'SELECT o.id FROM shop.orders o ORDER BY {expression}', f'SELECT o.id FROM shop.orders o WHERE {expression} IS NULL',
                f'WITH w AS (SELECT {expression} AS v FROM shop.orders o) SELECT v FROM w'):
        with pytest.raises(world_sql().WorldQueryRefused) as refused:
            world_sql().world_query(sql, source_schema='shop', tables={'orders'}, world_schema=WORLD)
        assert refused.value.code == 'read_not_supported', sql


@pytest.mark.parametrize('source', ["generate_series(date '2024-01-01', date '2024-02-01', interval '1 day') d", "dblink('x', 'SELECT 1') d",
                                    'pg_catalog.pg_authid d', 'date_trunc(\'month\', now()) d'])
def test_no_function_and_no_catalog_table_stands_in_a_from(source):
    with pytest.raises(world_sql().WorldQueryRefused):
        world_sql().world_query(f'SELECT 1 AS v FROM {source}', source_schema='shop', tables={'orders'}, world_schema=WORLD)


@pytest.mark.postgres
def test_every_listed_function_only_computes_whatever_its_arguments(pg_schema):
    """PostgreSQL's own word for each overload of a listed name: never volatile, never a set, never with another's rights, and part of the
    server itself (the read's search_path is pg_catalog, so no other schema's function of that name is ever reached)."""
    names = sorted(world_sql().WORLD_FUNCTIONS)

    async def scenario():
        engine = pg_schema.engine()
        try:
            async with engine.connect() as conn:
                return (await conn.execute(text(
                    "SELECT p.proname, p.provolatile::text, p.proretset, p.prosecdef, p.prokind::text FROM pg_catalog.pg_proc p "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'pg_catalog' AND p.proname = ANY(:names)"),
                    {'names': names})).all()
        finally:
            await engine.dispose()
    rows = run_async(scenario())
    assert {row[0] for row in rows} == set(names)
    assert [row for row in rows if row[1] not in 'is' or row[2] or row[3] or row[4] != 'f'] == []
