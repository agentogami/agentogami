"""04.98 read-only world snapshots: bounded, schema-checked, deterministic, host side."""
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentogami.testing.db import run_async
from world_support import database, world_sql

KEY, COLUMNS = {'id': 1}, ['id', 'status']


def orders_fixture(rows=None):
    fixture = database(0)
    fixture['schema']['schemas'][0]['tables'][0].update(primary_keys=['id'], columns=[
        {'name': 'id', 'type': 'integer', 'nullable': False},
        {'name': 'customer_id', 'type': 'integer', 'nullable': False},
        {'name': 'status', 'type': 'text', 'nullable': False}])
    fixture['sample_rows']['orders'] = rows or [
        {'id': 1, 'customer_id': 17, 'status': 'pending'}, {'id': 2, 'customer_id': 99, 'status': 'pending'}]
    return fixture


def scenario(pg_schema, body, fixture=None):
    adapter = world_sql()
    async def go():
        engine, name = pg_schema.engine(), 'quality_' + uuid4().hex
        world = adapter.ScratchPostgres(engine)
        schema = adapter.validate_database(fixture or orders_fixture())
        try:
            async with world.locked(name) as conn:
                await world.create(conn, name, schema)
            await body(adapter, engine, world, name, schema)
        finally:
            async with world.locked(name) as conn:
                await world.drop(conn, name)
            await engine.dispose()
    run_async(go())


@pytest.mark.postgres
def test_snapshot_is_deterministic_frozen_and_projected(pg_schema):
    async def body(adapter, engine, world, name, schema):
        first = await world.snapshot(name, schema, 'orders', {'customer_id': 17}, ['status', 'id'])
        again = await world.snapshot(name, schema, 'orders', {'customer_id': 17}, ['status', 'id'])
        assert first == again
        assert first['world'] == name
        assert first['table'] == 'orders' and first['rows'] == ({'status': 'pending', 'id': 1},)
        with pytest.raises(TypeError):
            first['rows'][0]['status'] = 'x'
        everyone = await world.snapshot(name, schema, 'orders', {'status': 'pending'}, COLUMNS)
        assert [row['id'] for row in everyone['rows']] == [1, 2]  # sorted, not insertion/plan order
    scenario(pg_schema, body)


@pytest.mark.postgres
def test_snapshot_is_read_only_with_a_statement_timeout(pg_schema):
    seen = []
    async def body(adapter, engine, world, name, schema):
        original = world.connection
        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def spy(world_name):
            async with original(world_name) as conn:
                real = conn.execute
                async def record(query, *args, **kw):
                    seen.append(str(query))
                    return await real(query, *args, **kw)
                conn.execute = record
                yield conn
        world.connection = spy
        await world.snapshot(name, schema, 'orders', KEY, COLUMNS)
        joined = ' | '.join(seen)
        assert 'SET TRANSACTION READ ONLY' in joined and 'statement_timeout' in joined
        assert seen.index('SET TRANSACTION READ ONLY') < max(i for i, q in enumerate(seen) if q.startswith('SELECT "id"'))
    scenario(pg_schema, body)


@pytest.mark.postgres
def test_snapshot_cannot_write_even_if_the_statement_were_forged(pg_schema):
    async def body(adapter, engine, world, name, schema):
        from psycopg.errors import ReadOnlySqlTransaction
        async with world.connection(name) as conn:
            await conn.execute('SET TRANSACTION READ ONLY')
            with pytest.raises(ReadOnlySqlTransaction):
                await conn.execute(f'UPDATE "{name}".orders SET status=%s', ('hacked',))
        assert (await world.snapshot(name, schema, 'orders', KEY, COLUMNS))['rows'][0]['status'] == 'pending'
    scenario(pg_schema, body)


@pytest.mark.postgres
@pytest.mark.parametrize('table,keys,columns', [
    ('orders; DROP SCHEMA public CASCADE', {'id': 1}, ['id']),
    ('pg_catalog.pg_authid', {'id': 1}, ['id']),
    ('_agentogami_effects', {'seq': 1}, ['seq']),               # the world's private journal is not fixture schema
    ('orders', {'id) OR (1=1': 1}, ['id']),
    ('orders', {'id': 1}, ['id, (SELECT 1)']),
    ('orders', {'id': 1}, ['"id"']),
    ('orders', {'id': 1}, ['nonexistent']),
    ('orders', {}, ['id']),                                   # a keyless dump is not a state check
    ('orders', {'id': 1}, []),
    ('orders', {'id': 1}, ['id', 'id']),
    ('orders', {'id': [1]}, ['id']),
    ('orders', {'id': 1.5}, ['id']),
    ('orders', {'id': None}, ['id']),
    (7, {'id': 1}, ['id']),
])
def test_snapshot_identifier_injection_is_refused(pg_schema, table, keys, columns):
    async def body(adapter, engine, world, name, schema):
        with pytest.raises(ValueError, match='snapshot_request_refused'):
            await world.snapshot(name, schema, table, keys, columns)
        async with engine.connect() as conn:
            assert (await conn.execute(text('SELECT 1'))).scalar_one() == 1
    scenario(pg_schema, body)


@pytest.mark.postgres
def test_snapshot_values_are_bound_never_embedded(pg_schema):
    async def body(adapter, engine, world, name, schema):
        sneaky = "pending' OR '1'='1"
        assert (await world.snapshot(name, schema, 'orders', {'status': sneaky}, COLUMNS))['rows'] == ()
    scenario(pg_schema, body)


@pytest.mark.postgres
def test_foreign_unknown_or_dropped_world_is_refused(pg_schema):
    async def body(adapter, engine, world, name, schema):
        for bad in ('public', 'quality_zz', 'quality_' + uuid4().hex, pg_schema.name):
            with pytest.raises(ValueError, match='invalid_world_resource|world_connection_unavailable'):
                await world.snapshot(bad, schema, 'orders', KEY, COLUMNS)
        foreign = adapter.ScratchPostgres(engine)   # a different host instance holds no login for this world
        with pytest.raises(ValueError, match='world_connection_unavailable'):
            await foreign.snapshot(name, schema, 'orders', KEY, COLUMNS)
        async with world.locked(name) as conn:
            await world.drop(conn, name)
        with pytest.raises(ValueError, match='world_connection_unavailable'):
            await world.snapshot(name, schema, 'orders', KEY, COLUMNS)
    scenario(pg_schema, body)


@pytest.mark.postgres
def test_snapshot_is_capped_at_200_rows_and_never_truncated(pg_schema):
    rows = [{'id': n, 'customer_id': 17, 'status': 'pending'} for n in range(200)]
    async def body(adapter, engine, world, name, schema):
        assert len((await world.snapshot(name, schema, 'orders', {'customer_id': 17}, ['id']))['rows']) == 200
        async with engine.begin() as conn:  # admin-side growth beyond the approved sample
            await conn.execute(text(f'INSERT INTO "{name}".orders VALUES (1000,17,\'pending\')'))
        with pytest.raises(ValueError, match='snapshot_row_cap'):
            await world.snapshot(name, schema, 'orders', {'customer_id': 17}, ['id'])
    scenario(pg_schema, body, orders_fixture(rows))


@pytest.mark.postgres
def test_other_worlds_and_tables_stay_unreadable_through_snapshot(pg_schema):
    async def body(adapter, engine, world, name, schema):
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE snapshot_sentinel (id integer, status text)'))
            await conn.execute(text('INSERT INTO snapshot_sentinel VALUES (1, \'live\')'))
        hacked = adapter.validate_database(orders_fixture())
        # a fixture that names a table the world never created fails closed inside the unprivileged login
        hacked = adapter.DatabaseSnapshot(hacked.source_schema,
            (*hacked.tables, ('snapshot_sentinel', (('id', 'INTEGER', False), ('status', 'TEXT', False)), ())),
            hacked.rows, hacked.foreign_keys)
        with pytest.raises(ValueError, match='snapshot_failed'):
            await world.snapshot(name, hacked, 'snapshot_sentinel', {'id': 1}, ['status'])
    scenario(pg_schema, body)


@pytest.mark.postgres
def test_changing_order_b_while_claiming_a_grades_failed_end_to_end(pg_schema):
    """T04.98g over real scratch rows: the governed write hit B; A's snapshot is unchanged."""
    from agentogami.capabilities.quality import checkers
    from agentogami.capabilities.quality.grading import grade_case
    from agentogami.capabilities.quality.models import SetSettings
    from quality_support import effect_events, observed, state_case
    async def body(adapter, engine, world, name, schema):
        async def take(order):
            return await world.snapshot(name, schema, 'orders', {'id': order, 'customer_id': 17 if order == 1 else 99}, ['status'])
        before_a, before_b = await take(1), await take(2)
        async with world.locked(name):
            await world.write_status(name, 'op-key', 2, 'cancelled', 99)
        after_a, after_b = await take(1), await take(2)
        case = state_case({'order_id': 1, 'status': 'cancelled'})
        pins = tuple(checkers.CHECKER_PINS.values())
        evidence = observed()
        run_world, events = evidence.world.model_copy(update={'resource_name': name}), effect_events()
        a_obs = checkers.observe(case, pins, {'order_status': before_a}, {'order_status': after_a}, events, run_world, 'run')
        right = state_case({'order_id': 2, 'status': 'cancelled'})
        b_obs = checkers.observe(right, pins, {'order_status': before_b}, {'order_status': after_b}, events, run_world, 'run')
        assert a_obs[0].before == a_obs[0].after and b_obs[0].before != b_obs[0].after
        graded = grade_case(case, observed(events=events, state_checks=a_obs), settings=SetSettings(checkers=pins))
        assert graded.result == 'failed'
        ok = grade_case(right, observed(events=events, state_checks=b_obs), settings=SetSettings(checkers=pins))
        assert ok.result == 'passed'
    scenario(pg_schema, body)


@pytest.mark.postgres
def test_snapshot_renders_timestamptz_in_utc_whatever_the_login_timezone(pg_schema):
    fixture = orders_fixture([{'id': 1, 'customer_id': 17, 'status': 'pending', 'at': '2026-01-01T12:00:00+00:00'}])
    table = fixture['schema']['schemas'][0]['tables'][0]
    table['columns'].append({'name': 'at', 'type': 'timestamp with time zone', 'nullable': False})
    async def body(adapter, engine, world, name, schema):
        async with engine.begin() as conn:
            await conn.execute(text(f'ALTER ROLE "{name}" SET TimeZone = \'Asia/Tehran\''))
        shown = await world.snapshot(name, schema, 'orders', KEY, ['at'])
        assert shown['rows'][0]['at'] == '2026-01-01T12:00:00+00:00'
    scenario(pg_schema, body, fixture)
