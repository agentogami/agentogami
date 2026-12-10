"""05.58 canonical 0039: a feedback item may come from a live conversation, and says which; additive, forward-only, scoped.

Pins what the database itself guarantees, so the import (`FeedbackService.import_live`) cannot store anything else: the column
is new and nullable (every existing row is untouched and an older binary never writes it), and a stored origin is a JSON object.
"""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, Table, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async


def _row(feedback, *, run='run-1', **more):
    return dict(client_id='c1', tenant_id='t1', feedback_id=feedback, run_id=run, spec_hash='a' * 64, subject_id='u1',
                giver_kind='staff', rating='flag', **more)


@pytest.mark.postgres
def test_feedback_origin_migration_is_additive_and_refuses_a_non_object(fresh_schema):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0039')
    assert scripts.get_heads() == ['0066'] and revision.down_revision == '0038'
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_quality']

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0038')
            async with engine.begin() as conn:
                feedback = await conn.run_sync(lambda sync: Table('feedback', MetaData(), schema=physical, autoload_with=sync))
                assert 'origin' not in feedback.c, 'the column is new'
                await conn.execute(insert(feedback).values(**_row('fb-before')))
                before = (await conn.execute(text(f'SELECT * FROM {physical}.feedback'))).all()
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)  # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0066'
                after = (await conn.execute(text(f'SELECT * FROM {physical}.feedback'))).all()
                assert [row[:-1] for row in after] == [tuple(row) for row in before], 'no existing column or row changed'
                assert after[0][-1] is None, 'an existing item has no origin'
                column = (await conn.execute(text(
                    "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_schema = :s AND table_name = 'feedback' AND column_name = 'origin'"), {'s': physical})).one()
                assert tuple(column) == ('jsonb', 'YES', None)
                feedback = await conn.run_sync(lambda sync: Table('feedback', MetaData(), schema=physical, autoload_with=sync))

            async def accepts(row):
                async with engine.begin() as conn:
                    await conn.execute(insert(feedback).values(**row))

            async def refuses(row):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(insert(feedback).values(**row))
                except IntegrityError:
                    return True
                return False

            await accepts(_row('fb-old-binary', run='run-2'))   # an older binary writes no origin
            await accepts(_row('fb-live', run='live:run-x', origin={'source': 'live', 'session': 'widget:a:b', 'run': 'run-x',
                                                                    'question': 'q', 'answer': 'a'}))
            for name, value in (('array', [1]), ('string', 'x'), ('number', 3), ('true', True)):
                assert await refuses(_row(f'fb-{name}', run=f'run-{name}', origin=value)), f'an origin is an object, not a {name}'
            async with engine.connect() as conn:
                json_null = (await conn.execute(text(f"SELECT 'null'::jsonb IS NULL"))).scalar_one()
                assert json_null is False
                names = {row[0] for row in (await conn.execute(text(
                    "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(:t) AND contype = 'c'"),
                    {'t': f'{physical}.feedback'})).all()}
            assert 'ck_feedback_origin' in names, 'every constraint is named (0001 house rule)'
            async with engine.connect() as conn:
                validated = (await conn.execute(text(
                    "SELECT convalidated FROM pg_constraint WHERE conname = 'ck_feedback_origin' AND conrelid = to_regclass(:t)"),
                    {'t': f'{physical}.feedback'})).scalar_one()
            assert validated is True, 'added NOT VALID, then validated: the constraint ends validated'
        finally:
            await engine.dispose()

    run_async(scenario())
