"""05.55 canonical 0034: delivered-chat feedback and its per-agent switch; additive, atomic, forward-only, scoped.

The tables are written by nothing yet (the feedback host and its custodian follow the migration's review); this test
pins what the database itself refuses, so those writers cannot store a row the design forbids.
"""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, Table, event, insert, text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async


def _row(feedback, *, client='c1', tenant='t1', run='run-1', subject='widget-user:42', rating='down', giver_kind='end_user', **more):
    return dict(client_id=client, tenant_id=tenant, feedback_id=feedback, run_id=run, spec_hash='a' * 64,
                subject_id=subject, giver_kind=giver_kind, rating=rating, **more)


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_feedback_migration_is_additive_atomic_and_enforces_the_review_set_rules(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0034')
    assert scripts.get_heads() == ['0072'] and revision.down_revision == '0033'
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_quality']

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        def post_ddl_failure(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith('CREATE TABLE') and 'feedback_settings' in statement:
                connection.exec_driver_sql('SELECT 1/0')  # a real database error after the DDL, inside its transaction

        async def exists(conn, name):
            return (await conn.execute(text('SELECT to_regclass(:n)'), {'n': f'{physical}.{name}'})).scalar_one() is not None

        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0033')
            async with engine.begin() as conn:
                assert not await exists(conn, 'feedback') and not await exists(conn, 'feedback_settings')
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
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0033'
                    assert not await exists(conn, 'feedback'), 'a failed revision rolls back both tables and the stamp'
                    assert not await exists(conn, 'feedback_settings')
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)  # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0072'
                assert (await conn.execute(text(f'SELECT * FROM {physical}.workspaces ORDER BY workspace_id'))).all() == before
                assert (await conn.execute(text(f'SELECT count(*) FROM {physical}.feedback'))).scalar_one() == 0
                feedback = await conn.run_sync(lambda sync: Table('feedback', MetaData(), schema=physical, autoload_with=sync))
                settings = await conn.run_sync(lambda sync: Table('feedback_settings', MetaData(), schema=physical, autoload_with=sync))

            async def accepts(table, row):
                async with engine.begin() as conn:
                    await conn.execute(insert(table).values(**row))

            async def refuses(table, row):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(insert(table).values(**row))
                except IntegrityError:
                    return True
                return False

            async with engine.connect() as conn:
                names = {row[0] for row in (await conn.execute(text(
                    "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(:t) AND contype = 'f'"),
                    {'t': f'{physical}.feedback'})).all()}
            assert names == {'fk_feedback_workspace'}, 'every constraint is named (0001 house rule)'
            origin = dict(workspace_id='w1', workspace_owner_subject_id='u1')
            await accepts(feedback, _row('fb-1'))  # a delivered chat: no workspace
            await accepts(feedback, _row('fb-2', run='run-2', rating='flag', giver_kind='staff', subject='u9', **origin))
            await accepts(feedback, _row('fb-up', run='run-3', rating='up'))
            # The database refuses what the design forbids.
            assert await refuses(feedback, _row('fb-x', run='run-9', rating='meh')), 'rating is up, down or flag'
            assert await refuses(feedback, _row('fb-x', run='run-9', giver_kind='robot'))
            assert await refuses(feedback, _row('fb-x', run='run-9', state='archived'))
            assert await refuses(feedback, _row('fb-x', run='run-9', comment='x' * 2001)), 'a comment is at most 2000 characters'
            await accepts(feedback, _row('fb-long', run='run-long', comment='x' * 2000))
            assert await refuses(feedback, _row('fb-x', run='run-9', revision=-1))
            assert await refuses(feedback, _row('fb-dup', run='run-1')), 'one giver has one rating per run'
            await accepts(feedback, _row('fb-other-giver', run='run-1', subject='widget-user:43'))
            await accepts(feedback, _row('fb-other-tenant', tenant='t2'))  # the same run and giver, another tenant
            await accepts(feedback, _row('fb-1', client='c2'))  # and another client
            assert await refuses(feedback, _row('fb-origin', run='run-9', workspace_id='w1')), 'an origin has both halves'
            assert await refuses(feedback, _row('fb-origin', run='run-9', workspace_owner_subject_id='u1'))
            assert await refuses(feedback, _row('fb-orphan', run='run-9', workspace_id='nope', workspace_owner_subject_id='u1')), \
                'a workspace origin needs its root'
            assert await refuses(feedback, _row('fb-drafted', run='run-9', state='drafted')), 'drafted needs a draft'
            assert await refuses(feedback, _row('fb-draft-new', run='run-9', draft_id='d1')), 'a new item has no draft yet'
            await accepts(feedback, _row('fb-drafted', run='run-4', state='drafted', draft_id='d1'))
            assert await refuses(feedback, _row('fb-prom', run='run-9', state='promoted', draft_id='d1')), 'promoted needs its case'
            assert await refuses(feedback, _row('fb-case', run='run-9', state='drafted', draft_id='d1', case_ref='c')), \
                'only a promoted item names a case'
            await accepts(feedback, _row('fb-prom', run='run-5', state='promoted', draft_id='d1', case_ref='case-1'))
            await accepts(feedback, _row('fb-dropped', run='run-6', state='dropped'))
            # The per-agent switch.
            base = dict(client_id='c1', tenant_id='t1', enabled=False, updated_by='u1')
            await accepts(settings, dict(scope_key='deployment', **base))
            await accepts(settings, dict(scope_key='workspace:ws_0123456789ab', **base))
            assert await refuses(settings, dict(scope_key='workspace:evil', **base)), 'a scope is the deployment or a workspace id'
            assert await refuses(settings, dict(scope_key='deployment', **base)), 'one switch per scope'
            assert await refuses(settings, dict(scope_key='x', **{**base, 'enabled': None}))
            # The review set's index serves only the rows that can be in it.
            async with engine.connect() as conn:
                plan = (await conn.execute(text(f"SELECT indexdef FROM pg_indexes WHERE schemaname=:s AND indexname='ix_feedback_review'"),
                                           {'s': physical})).scalar_one()
                assert "rating = ANY (ARRAY['down'::text, 'flag'::text])" in plan
        finally:
            await engine.dispose()

    run_async(scenario())
