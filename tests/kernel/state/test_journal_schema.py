"""04.98-J canonical 0031: evaluation journal v2; additive, atomic, forward-only, scoped by the workspace root."""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async

NEW = ('evaluation_attempt_states', 'evaluation_reports')


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_journal_canonical_migration_is_additive_atomic_and_scoped_by_workspace_root(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_heads() == ['0068']
    revision = scripts.get_revision('0031')
    assert revision.down_revision == '0030' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_quality']

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        def post_ddl_failure(connection, cursor, statement, parameters, context, executemany):
            # After the first table's DDL succeeded, the second one fails for real inside the revision's transaction.
            if statement.lstrip().startswith('CREATE TABLE') and 'evaluation_reports' in statement:
                connection.exec_driver_sql('SELECT 1/0')

        async def exists(conn, name):
            return (await conn.execute(text('SELECT to_regclass(:n)'), {'n': physical + '.' + name})).scalar_one() is not None

        async def version(conn):
            return (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0030')
            async with engine.begin() as conn:
                assert await version(conn) == '0030'
                assert not any([await exists(conn, name) for name in NEW])
                await conn.execute(text(f'INSERT INTO {physical}.workspaces (client_id,tenant_id,workspace_id,'
                    "owner_subject_id,revision,state) VALUES ('c1','t1','w1','u1',0,'active')"))
                await conn.execute(text(f'INSERT INTO {physical}.evaluation_jobs (client_id,tenant_id,op_id,workspace_id,'
                    "evaluation_id,idempotency_key,digest,claim,claim_sha256,revision,phase) VALUES "
                    "('c1','t1','op1','w1','ev1','k1','d','{}'::jsonb,'s',0,'admitted')"))
                await conn.execute(text(f'INSERT INTO {physical}.evaluation_attempts (client_id,tenant_id,attempt_id,op_id,'
                    "workspace_id,evaluation_id,job_sha256,job_revision,claim,claim_sha256,session_id,request_key,phase) "
                    "VALUES ('c1','t1','a1','op1','w1','ev1','j',0,'{}'::jsonb,'s','sess1','rk1','pending')"))
                before = {name: (await conn.execute(text(f'SELECT * FROM {physical}.{name} ORDER BY 1,2,3'))).all()
                          for name in ('workspaces', 'evaluation_jobs', 'evaluation_attempts')}
            if fail:
                event.listen(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                try:
                    with pytest.raises(Exception, match='division by zero'):
                        await migrate.upgrade(engine)  # from 0030 the routine path applies the expand 0031
                finally:
                    event.remove(engine.sync_engine, 'after_cursor_execute', post_ddl_failure)
                async with engine.connect() as conn:
                    assert await version(conn) == '0030'
                    assert not any([await exists(conn, name) for name in NEW]), 'failed revision rolls back both tables'
            await migrate.upgrade(engine)
            await migrate.upgrade(engine)  # same canonical head is safe to reopen
            async with engine.connect() as conn:
                assert await version(conn) == '0037'
                assert all([await exists(conn, name) for name in NEW])
                for name, rows in before.items():
                    assert (await conn.execute(text(f'SELECT * FROM {physical}.{name} ORDER BY 1,2,3'))).all() == rows, \
                        'existing rows are neither altered nor backfilled'
                assert not (await conn.execute(text(f'SELECT 1 FROM {physical}.evaluation_attempt_states'))).all()
                assert not (await conn.execute(text(f'SELECT 1 FROM {physical}.evaluation_reports'))).all()

            async def refuses(sql):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(text(sql))
                except IntegrityError:
                    return True
                return False
            state = (f"INSERT INTO {physical}.evaluation_attempt_states (client_id,tenant_id,attempt_id,op_id,workspace_id,"
                     "evaluation_id,case_index,role,retry,phase,run_id) VALUES ('c1','t1',{a},{o},{w},'ev1',0,'case',0,'started',{r})")
            assert await refuses(state.format(a="'a1'", o="'op1'", w="'missing'", r="'r1'")), 'needs the workspace root'
            assert await refuses(state.format(a="'nope'", o="'op1'", w="'w1'", r="'r1'")), 'needs the reservation'
            assert await refuses(state.format(a="'a1'", o="'nojob'", w="'w1'", r="'r1'")), 'needs the job'
            assert await refuses(state.format(a="'a1'", o="'op1'", w="'w1'", r='NULL')), 'started needs a run id'
            async with engine.begin() as conn:
                await conn.execute(text(state.format(a="'a1'", o="'op1'", w="'w1'", r="'r1'")))
            assert await refuses(state.format(a="'a1'", o="'op1'", w="'w1'", r="'r2'")), 'one state per attempt'
            report = (f"INSERT INTO {physical}.evaluation_reports (client_id,tenant_id,op_id,workspace_id,evaluation_id,"
                      "phase,report,report_sha256) VALUES ('c1','t1',{o},{w},'ev1',{p},'{{}}'::jsonb,'x')")
            assert await refuses(report.format(o="'nojob'", w="'w1'", p="'completed'"))
            assert await refuses(report.format(o="'op1'", w="'missing'", p="'completed'"))
            assert await refuses(report.format(o="'op1'", w="'w1'", p="'running'"))
            async with engine.begin() as conn:
                await conn.execute(text(report.format(o="'op1'", w="'w1'", p="'completed'")))
            assert await refuses(report.format(o="'op1'", w="'w1'", p="'incomplete'")), 'one terminal report per job'
        finally:
            await engine.dispose()
    run_async(scenario())
