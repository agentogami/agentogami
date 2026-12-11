"""05.56 canonical 0036: legacy credentials stay as they were, the invite table enforces its rules; DDL is atomic/retryable."""
from datetime import datetime, timedelta, timezone

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, Table, event, insert, select, text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async

NOW = datetime(2026, 10, 17, 12, 0, tzinfo=timezone.utc)


def _invite(**changes):
    return {'client_id': 'c1', 'tenant_id': 't1', 'invite_id': 'a' * 32, 'ref': 'shop-key', 'owner_subject_id': 'u1',
            'kind': 'http', 'need': {'service': 'Shop'}, 'key_id': 'v1', 'created_at': NOW,
            'expires_at': NOW + timedelta(hours=24), **changes}


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_t0556_invite_migration_is_additive_atomic_and_enforces_its_rules(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0036')
    assert scripts.get_heads() == ['0067'] and revision.down_revision == '0035'
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_credentials']

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        def post_ddl_failure(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith('CREATE INDEX') and 'ix_credentials_invites_ref' in statement:
                # A real database error after the additive DDL, in its transaction; no shipped revision is planted.
                connection.exec_driver_sql('SELECT 1/0')
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0035')
            async with engine.begin() as conn:
                legacy = await conn.run_sync(lambda sync: Table('sealed', MetaData(), schema=physical, autoload_with=sync))
                await conn.execute(insert(legacy).values(client_id='legacy', tenant_id='legacy', ref='prior', owner_subject_id='u1',
                    revision=0, kind='http', key_id='v1', nonce=b'n' * 12, ciphertext=b'synthetic-existing-sealed-bytes',
                    destination=None, created_by='u1', created_at=NOW, probe_generation=0))
                before = dict((await conn.execute(select(legacy))).mappings().one())
            if fail:
                event.listen(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                try:
                    with pytest.raises(Exception, match='division by zero'):
                        await migrate.upgrade(engine)
                finally:
                    event.remove(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                async with engine.connect() as conn:
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0035'
                    tables = (await conn.execute(text('SELECT table_name FROM information_schema.tables WHERE table_schema=:s'),
                                                 {'s': physical})).scalars().all()
                    columns = (await conn.execute(text("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=:s AND table_name='sealed'"), {'s': physical})).scalars().all()
                    assert 'invites' not in tables and 'entered_by' not in columns, 'a failed revision rolls back all of it'
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)  # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0067'
                current = await conn.run_sync(lambda sync: Table('sealed', MetaData(), schema=physical, autoload_with=sync))
                for name in ('entered_by', 'entered_at'):
                    assert current.c[name].nullable and current.c[name].server_default is None
                after = dict((await conn.execute(select(current))).mappings().one())
                assert after.pop('entered_by') is None and after.pop('entered_at') is None, 'no backfill: older writers did not record it'
                assert after.pop('dedicated') is False, '0040: a credential that exists is not dedicated'
                assert after.pop('dedicated_mark') == 0
                assert after == before, 'every existing sealed byte is preserved'
            invites = None
            async with engine.begin() as conn:
                invites = await conn.run_sync(lambda sync: Table('invites', MetaData(), schema=physical, autoload_with=sync))
                await conn.execute(insert(invites).values(**_invite()))
                assert (await conn.execute(select(invites.c.language))).scalar_one() == 'en'
            for bad in ({'invite_id': 'not-hex'}, {'kind': 'ftp'}, {'language': 'de'}, {'label': 'x' * 81},
                        {'invite_id': 'b' * 32, 'expires_at': NOW}, {'invite_id': 'c' * 32, 'used_at': NOW, 'revoked_at': NOW},
                        {'need': None}, {'ref': None}):
                with pytest.raises(IntegrityError):
                    async with engine.begin() as conn:
                        await conn.execute(insert(invites).values(**_invite(**bad)))
            with pytest.raises(IntegrityError):  # the primary key is the scope and the id
                async with engine.begin() as conn:
                    await conn.execute(insert(invites).values(**_invite()))
            async with engine.begin() as conn:  # the same id in another tenant is another row
                await conn.execute(insert(invites).values(**_invite(tenant_id='t2')))
        finally:
            await engine.dispose()
    run_async(scenario())
