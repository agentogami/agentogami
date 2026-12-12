"""04.99 canonical0029: private immutable candidates; atomic, forward-only, scoped by the workspace root."""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import event, insert, select, text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async


def _candidate(workspace, candidate, *, client='c1', parent=None, op=None, key=None):
    return dict(client_id=client, tenant_id='t1', candidate_id=candidate, workspace_id=workspace,
        parent_id=parent, op_id=op or 'op-' + candidate, idempotency_key=key or 'key-' + candidate,
        payload={'spec': candidate}, sha256='a' * 64)


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_candidate_canonical_migration_is_additive_atomic_and_scoped_by_workspace_root(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_heads() == ['0072'], 'canonical journal tables must follow the request-key digest contract'
    revision = scripts.get_revision('0029')
    assert revision.down_revision == '0028' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_quality']
        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)
        def post_ddl_failure(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith('CREATE TABLE') and 'candidates' in statement:
                # Real database error after the actual DDL, inside its transaction.
                connection.exec_driver_sql('SELECT 1/0')
        async def table_exists(conn):
            return (await conn.execute(text('SELECT to_regclass(:name)'), {'name': physical + '.candidates'})).scalar_one() is not None
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0028')
            async with engine.begin() as conn:
                assert not await table_exists(conn)
                for workspace in ('w1', 'w2'):
                    await conn.execute(text(f'INSERT INTO {physical}.workspaces (client_id,tenant_id,workspace_id,'
                        "owner_subject_id,revision,state) VALUES ('c1','t1',:w,'u1',0,'active')"), {'w': workspace})
                before = (await conn.execute(text(f'SELECT * FROM {physical}.workspaces ORDER BY workspace_id'))).all()
            if fail:
                event.listen(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                try:
                    with pytest.raises(Exception, match='division by zero'):
                        await migrate.upgrade(engine)
                finally:
                    event.remove(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                async with engine.connect() as conn:
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0028'
                    assert not await table_exists(conn), 'failed revision must roll back its table and stamp'
                    assert (await conn.execute(text(f'SELECT * FROM {physical}.workspaces ORDER BY workspace_id'))).all() == before
            await migrate.upgrade(engine, contract=True)  # through the 0030 contract step to head
            await migrate.upgrade(engine, contract=True)  # same canonical head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0072'
                assert await table_exists(conn)
                assert (await conn.execute(text(f'SELECT * FROM {physical}.workspaces ORDER BY workspace_id'))).all() == before
                columns = dict((await conn.execute(text('SELECT column_name, is_nullable FROM information_schema.columns '
                    "WHERE table_schema=:s AND table_name='candidates'"), {'s': physical})).all())
                assert columns == {'client_id': 'NO', 'tenant_id': 'NO', 'candidate_id': 'NO', 'workspace_id': 'NO',
                    'parent_id': 'YES', 'op_id': 'NO', 'idempotency_key': 'NO', 'payload': 'NO', 'sha256': 'NO'}
            candidates = None
            from sqlalchemy import MetaData, Table
            async with engine.connect() as conn:
                candidates = await conn.run_sync(lambda sync: Table('candidates', MetaData(), schema=physical, autoload_with=sync))
            async def refuses(row):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(insert(candidates).values(**row))
                except IntegrityError:
                    return True
                return False
            async with engine.begin() as conn:
                await conn.execute(insert(candidates).values(**_candidate('w1', 'root')))
                await conn.execute(insert(candidates).values(**_candidate('w1', 'child', parent='root')))
            assert await refuses(_candidate('missing-workspace', 'orphan')), 'candidate needs an existing workspace root'
            assert await refuses(_candidate('w1', 'dup-op', op='op-root')), 'op id is unique per client and tenant'
            assert await refuses(_candidate('w1', 'dup-key', key='key-root')), 'idempotency key is unique per client and tenant'
            assert await refuses(_candidate('w2', 'cross', parent='root')), 'parent must be in the same workspace'
            assert await refuses(_candidate('w1', 'missing-parent', parent='nope'))
            async with engine.begin() as conn:  # a different client is an independent scope
                await conn.execute(text(f'INSERT INTO {physical}.workspaces (client_id,tenant_id,workspace_id,'
                    "owner_subject_id,revision,state) VALUES ('c2','t1','w1','u1',0,'active')"))
                await conn.execute(insert(candidates).values(**_candidate('w1', 'root', client='c2')))
        finally:
            await engine.dispose()
    run_async(scenario())
