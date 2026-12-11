"""canonical 0040: a credential that exists is not dedicated; the columns are additive, defaulted and atomic/retryable."""
from datetime import datetime, timezone

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, Table, event, insert, select, text

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async

NOW = datetime(2026, 10, 20, 1, 40, tzinfo=timezone.utc)


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_t0368_dedicated_column_is_additive_defaults_to_false_and_is_atomic(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0040')
    assert scripts.get_heads() == ['0071'] and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_credentials']

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        def post_ddl_failure(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith('ALTER TABLE') and 'ADD COLUMN dedicated' in statement:
                connection.exec_driver_sql('SELECT 1/0')   # a real error after the additive DDL, in its transaction
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, revision.down_revision)
            async with engine.begin() as conn:
                legacy = await conn.run_sync(lambda sync: Table('sealed', MetaData(), schema=physical, autoload_with=sync))
                await conn.execute(insert(legacy).values(client_id='legacy', tenant_id='legacy', ref='prior', owner_subject_id='u1',
                    revision=3, kind='postgresql', key_id='v1', nonce=b'n' * 12, ciphertext=b'synthetic-existing-sealed-bytes',
                    destination={'host': 'db.test', 'port': 5432, 'database': 'd', 'schema': 'public', 'driver': 'postgresql'},
                    created_by='u1', created_at=NOW, probe_generation=1, last_test='ok', last_tested_at=NOW))
                before = dict((await conn.execute(select(legacy))).mappings().one())
            if fail:
                event.listen(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                try:
                    with pytest.raises(Exception, match='division by zero'):
                        await migrate.upgrade(engine)
                finally:
                    event.remove(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                async with engine.connect() as conn:
                    columns = (await conn.execute(text("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=:s AND table_name='sealed'"), {'s': physical})).scalars().all()
                    assert 'dedicated' not in columns and 'dedicated_mark' not in columns, 'a failed revision rolls back its columns and its stamp'
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == revision.down_revision
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0071'
                current = await conn.run_sync(lambda sync: Table('sealed', MetaData(), schema=physical, autoload_with=sync))
                assert not current.c.dedicated.nullable and str(current.c.dedicated.type) == 'BOOLEAN'
                assert not current.c.dedicated_mark.nullable and str(current.c.dedicated_mark.type) == 'INTEGER'
                after = dict((await conn.execute(select(current))).mappings().one())
                assert after.pop('dedicated') is False, 'no stored credential becomes dedicated by a migration'
                assert after.pop('dedicated_mark') == 0
                assert after == before, 'every existing sealed byte and test field is preserved'
            async with engine.begin() as conn:   # an older binary's insert (without the column) takes the default
                await conn.execute(text(f'INSERT INTO "{physical}".sealed (client_id, tenant_id, ref, owner_subject_id, revision, kind, '
                    "key_id, nonce, ciphertext, created_by, created_at) VALUES ('c', 't', 'old-writer', 'u1', 0, 'http', 'v1', "
                    "'\\x6e6e6e6e6e6e6e6e6e6e6e6e', '\\x00', 'u1', now())"))
                assert (await conn.execute(text(f'SELECT dedicated, dedicated_mark FROM "{physical}".sealed WHERE ref = \'old-writer\''))).one() == (False, 0)
        finally:
            await engine.dispose()
    run_async(scenario())
