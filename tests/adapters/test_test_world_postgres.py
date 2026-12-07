"""04.97 actual PG privileges, fixed SQL mapping and precise scratch teardown."""
from uuid import uuid4

import pytest
from sqlalchemy import text
from psycopg.errors import InsufficientPrivilege

from agentogami.adapters.sql import NamedQuery
from agentogami.testing.db import run_async
from world_support import database, world_sql


@pytest.mark.postgres
def test_world_postgres_role_cannot_reach_live_tables_and_drop_preserves_foreign(pg_schema):
    adapter = world_sql()
    assert hasattr(adapter, 'ScratchPostgres'), '04.97 scratch ownership/privilege adapter is missing'
    async def scenario():
        engine = pg_schema.engine()
        world = adapter.ScratchPostgres(engine)
        name = 'quality_' + uuid4().hex
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE live_sentinel (value integer)'))
            await conn.execute(text('INSERT INTO live_sentinel VALUES (73)'))
        try:
            async with world.locked(name) as conn:
                await world.create(conn, name, adapter.validate_database(database(2)))
            async with world.connection(name) as conn:
                with pytest.raises(InsufficientPrivilege):
                    await conn.execute(f'SELECT * FROM "{pg_schema.name}".live_sentinel')
            query = NamedQuery('orders', 'SELECT tenant_id,total FROM client_data.orders WHERE total=%(amount)s',
                {'amount': int}, True, 'tenant_id', 2, 5000)
            async with world.locked(name) as conn:
                result = await world.read(name, query, {'amount': 1}, 't1', source_schema='client_data', tables={'orders'})
            assert result.ok and result.rows == ({'tenant_id': 't1', 'total': 1},)
            async with world.locked(name) as conn:
                await world.drop(conn, name)
                assert not await world.exists(conn, name)
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT value FROM live_sentinel'))).scalar_one() == 73
        finally:
            async with world.locked(name) as conn:
                await world.drop(conn, name)
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
def test_world_fresh_session_refuses_actual_cross_schema_role_grants(pg_schema):
    adapter = world_sql()
    async def scenario():
        engine, name = pg_schema.engine(), 'quality_' + uuid4().hex
        resources = adapter.ScratchPostgres(engine)
        try:
            async with engine.begin() as connection:
                await connection.execute(text('CREATE TABLE private_world_sentinel (value integer)'))
                await connection.execute(text('INSERT INTO private_world_sentinel VALUES (73)'))
            async with resources.locked(name) as connection:
                await resources.create(connection, name, adapter.validate_database(database(0)))
            async with resources.connection(name):
                pass
            async with engine.begin() as connection:
                await connection.execute(text(f'GRANT USAGE ON SCHEMA "{pg_schema.name}" TO "{name}"'))
                await connection.execute(text(f'GRANT SELECT ON private_world_sentinel TO "{name}"'))
            with pytest.raises(ValueError, match='world_privileges_widened'):
                async with resources.connection(name):
                    pytest.fail('widened world credentials reached a session')
            restarted = adapter.ScratchPostgres(engine)
            async def never_commit():
                pytest.fail('widened role reached the reattachment COMMIT fence')
            async with restarted.locked(name) as connection:
                with pytest.raises(ValueError, match='world_privileges_widened'):
                    await restarted.reattach(connection, name, before_commit=never_commit)
            assert restarted._passwords == {}, 'failed reattachment must retain no usable secret'
        finally:
            # Test-only teardown of exact grants made above, so DROP ROLE can
            # succeed without changing any unrelated role or PUBLIC privilege.
            async with engine.begin() as connection:
                present = (await connection.execute(text('SELECT 1 FROM pg_roles WHERE rolname=:name'),
                    {'name': name})).first()
                if present:
                    await connection.execute(text(f'REVOKE SELECT ON private_world_sentinel FROM "{name}"'))
                    await connection.execute(text(f'REVOKE USAGE ON SCHEMA "{pg_schema.name}" FROM "{name}"'))
            async with resources.locked(name) as connection:
                await resources.drop(connection, name)
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
def test_world_status_write_journals_effect_before_lost_reply_and_keeps_wrong_target_unchanged(pg_schema):
    adapter = world_sql()
    assert hasattr(adapter.ScratchPostgres, 'write_status'), '04.97 durable scratch connector effects are missing'
    from agentogami.testing.fakes.connector import ResponseLost
    async def scenario():
        engine, name = pg_schema.engine(), 'quality_' + uuid4().hex
        world = adapter.ScratchPostgres(engine)
        fixture = database(0)
        fixture['schema']['schemas'][0]['tables'][0].update(primary_keys=['id'], columns=[
            {'name': 'id', 'type': 'integer', 'nullable': False},
            {'name': 'customer_id', 'type': 'integer', 'nullable': False},
            {'name': 'status', 'type': 'text', 'nullable': False}])
        fixture['sample_rows']['orders'] = [{'id': 1, 'customer_id': 17, 'status': 'pending'},
            {'id': 2, 'customer_id': 99, 'status': 'pending'}]
        try:
            async with world.locked(name) as conn:
                await world.create(conn, name, adapter.validate_database(fixture))
            async with world.locked(name):
                with pytest.raises(ResponseLost):
                    await world.write_status(name, 'one-write', 1, 'cancelled', 17, lose_response=True)
                replay = await world.write_status(name, 'one-write', 1, 'cancelled', 17)
                assert replay.receipt == {'order_id': 1, 'status': 'cancelled'}
                wrong = await world.write_status(name, 'foreign-write', 2, 'cancelled', 17)
                assert wrong.model_result == {'error': 'not_found'}
            async with world.connection(name) as conn:
                assert await (await conn.execute(f'SELECT id,status FROM "{name}".orders ORDER BY id')).fetchall() == [
                    (1, 'cancelled'), (2, 'pending')]
                assert await (await conn.execute(f'SELECT count(*) FROM "{name}"._agentogami_effects')).fetchone() == (1,)
        finally:
            async with world.locked(name) as conn:
                await world.drop(conn, name)
            await engine.dispose()
    run_async(scenario())
