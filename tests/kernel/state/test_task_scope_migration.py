"""04.59 union: nullable task scope follows immutable credentials/knowledge history."""
from pathlib import Path
import shutil

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True])
def test_task_scope_expansion_is_atomic_after_reviewed_knowledge(fresh_schema, tmp_path, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    # The canonical tip advances; the complete history stays linear.
    revisions = sorted(scripts.walk_revisions(), key=lambda r: r.revision)
    assert [r.revision for r in revisions] == [f'{n:04d}' for n in range(1, len(revisions) + 1)]
    assert [r.down_revision for r in revisions] == [None, *(r.revision for r in revisions[:-1])]
    assert scripts.get_heads() == [revisions[-1].revision]
    assert all(not r.branch_labels and not r.dependencies for r in revisions)
    revision = scripts.get_revision('0019')
    assert revision.down_revision == '0018'
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')
    copied = tmp_path / 'migrations'
    shutil.copytree(Path(migrate.__file__).with_name('migrations'), copied,
        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    with next((copied / 'versions').glob('0019_*.py')).open('a', encoding='utf-8', newline='') as target:
        target.write("\n    op.execute('SELECT 1/0')\n")

    async def scenario():
        engine = fresh_schema.engine()
        def upgrade(connection, version, location=None):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            if location is not None:
                config.set_main_option('script_location', str(location))
            command.upgrade(config, version)
        try:
            async with engine.connect() as connection:
                await connection.run_sync(upgrade, '0018')
            async with engine.connect() as connection:
                if fail:
                    with pytest.raises(Exception, match='division by zero'):
                        await connection.run_sync(upgrade, '0019', copied)
                else:
                    await connection.run_sync(upgrade, '0019')
            async with engine.connect() as connection:
                assert (await connection.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == (
                    '0018' if fail else '0019')
                schemas = engine.get_execution_options()['schema_translate_map']
                columns = (await connection.execute(text('SELECT column_name FROM information_schema.columns '
                    "WHERE table_schema=:schema AND table_name='tasks'"), {'schema': schemas['cap_tasks']})).scalars().all()
                assert ('execution_scope_operation' in columns) is not fail
                for logical in ('cap_credentials', 'cap_knowledge'):
                    assert (await connection.execute(text('SELECT count(*) FROM information_schema.tables '
                        'WHERE table_schema=:schema'), {'schema': schemas[logical]})).scalar_one() > 0
        finally:
            await engine.dispose()
    run_async(scenario())
