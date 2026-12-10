"""05.26 canonical0028: legacy success stays unproved; DDL is atomic/retryable."""
from datetime import datetime, timezone

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, Table, event, insert, select, text

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_t0526_canonical_success_receipt_preserves_legacy_and_retries_atomic_ddl(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_heads() == ['0066'], 'canonical journal tables must follow the request-key digest contract'
    revision = scripts.get_revision('0028')
    assert revision.down_revision == '0027' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_credentials']
        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)
        def post_ddl_failure(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith('ALTER TABLE') and 'ADD COLUMN success_proof' in statement:
                # Real database error after the actual additive DDL, in its
                # transaction. No shipped revision or product source is planted.
                connection.exec_driver_sql('SELECT 1/0')
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0027')
            async with engine.begin() as conn:
                legacy = await conn.run_sync(lambda sync: Table('sealed', MetaData(),
                    schema=physical, autoload_with=sync))
                await conn.execute(insert(legacy).values(client_id='legacy', tenant_id='legacy',
                    ref='prior-success', owner_subject_id='u1', revision=0, kind='http', key_id='v1',
                    nonce=b'n' * 12, ciphertext=b'synthetic-existing-sealed-bytes', destination=None,
                    created_by='u1', created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    probe_generation=2, last_test='ok', last_tested_at=datetime(2026, 1, 2, tzinfo=timezone.utc)))
                before = dict((await conn.execute(select(legacy))).mappings().one())
            if fail:
                event.listen(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                try:
                    with pytest.raises(Exception, match='division by zero'):
                        await migrate.upgrade(engine)
                finally:
                    event.remove(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                async with engine.connect() as conn:
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0027'
                    columns = (await conn.execute(text('SELECT column_name FROM information_schema.columns '
                        "WHERE table_schema=:schema AND table_name='sealed'"), {'schema': physical})).scalars().all()
                    assert 'success_proof' not in columns, 'failed revision must roll back its column and stamp'
                    assert dict((await conn.execute(select(legacy))).mappings().one()) == before
            await migrate.upgrade(engine, contract=True)  # through the 0030 contract step to head
            await migrate.upgrade(engine, contract=True)  # same canonical head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0065'
                current = await conn.run_sync(lambda sync: Table('sealed', MetaData(), schema=physical, autoload_with=sync))
                column = current.c.success_proof
                assert column.nullable and column.server_default is None and str(column.type) == 'TEXT'
                after = dict((await conn.execute(select(current))).mappings().one())
                assert after.pop('success_proof') is None, 'legacy cached success cannot be backfilled into proof'
                after.pop('entered_by'), after.pop('entered_at')  # 0036 (05.56) adds these two, empty for a legacy row
                assert after.pop('dedicated') is False and after.pop('dedicated_mark') == 0  # 0040, for a legacy row
                assert after == before, 'migration must preserve every existing sealed byte and test field'
        finally:
            await engine.dispose()
    run_async(scenario())
