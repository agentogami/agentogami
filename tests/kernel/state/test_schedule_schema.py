"""04.80: the schedule expansion commits wholly or leaves0013 unchanged."""
from pathlib import Path
import shutil
import tempfile

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True])
def test_schedule_expansion_rolls_back_every_new_table(fresh_schema, fail):
    
    # :test_execution_journal_migration_is_atomic_forward_expansion.
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0016')
    assert len(scripts.get_heads()) == 1
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')
    with tempfile.TemporaryDirectory(prefix='b0480-migration-') as temporary:
        copied = Path(temporary)/'migrations'
        shutil.copytree(Path(migrate.__file__).with_name('migrations'), copied,
            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        if fail:
            with next((copied/'versions').glob('0016_*.py')).open('a', encoding='utf-8', newline='') as target:
                target.write("\n    op.execute('SELECT 1/0')\n")
        async def scenario():
            engine = fresh_schema.engine()
            def upgrade(connection, version, location=None):
                config = migrate.alembic_config()
                config.attributes['connection'] = connection
                if location is not None:
                    config.set_main_option('script_location',str(location))
                command.upgrade(config, version)
            try:
                async with engine.connect() as conn:
                    await conn.run_sync(upgrade, revision.down_revision)
                async with engine.connect() as conn:
                    if fail:
                        with pytest.raises(Exception, match='division by zero'):
                            await conn.run_sync(upgrade,'0016',copied)
                    else:
                        await conn.run_sync(upgrade,'0016')
                async with engine.connect() as conn:
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == (
                        revision.down_revision if fail else '0016')
                    schema = engine.get_execution_options()['schema_translate_map']['cap_trg']
                    found = (await conn.execute(text('SELECT table_name FROM information_schema.tables '
                        'WHERE table_schema=:schema'),{'schema':schema})).scalars().all()
                    assert set(found) == (set() if fail else {'schedules','receipts','occurrences'})
            finally:
                await engine.dispose()
        run_async(scenario())
