"""04.54: exact reserved journal migration, forward-only and atomic on failure."""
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
def test_pr_phase_migration_preserves_predecessor_on_failed_expansion(fresh_schema, fail):
    # Adapt test_execution_journal_migration_is_atomic_forward_expansion: only
    # an isolated copied migration receives the deliberate post-DDL failure.
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0021')
    assert revision.down_revision == '0020' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')
    with tempfile.TemporaryDirectory(prefix='b0454-pr-migration-') as temporary:
        root = Path(temporary).resolve()
        assert root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith('b0454-pr-migration-')
        copied = root/'migrations'
        shutil.copytree(Path(migrate.__file__).with_name('migrations'), copied,
            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        if fail:
            with (copied/'versions/0021_pr_phases.py').open('a', encoding='utf-8', newline='') as stream:
                stream.write("\n    op.execute('SELECT 1/0')\n")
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
                    await connection.run_sync(upgrade, '0020')
                async with engine.connect() as connection:
                    if fail:
                        with pytest.raises(Exception, match='division by zero'):
                            await connection.run_sync(upgrade, '0021', copied)
                    else:
                        await connection.run_sync(upgrade, '0021')
                async with engine.connect() as connection:
                    assert (await connection.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == ('0020' if fail else '0021')
                    schema = engine.get_execution_options()['schema_translate_map']['cap_exec']
                    columns = (await connection.execute(text('SELECT column_name FROM information_schema.columns '
                        "WHERE table_schema=:schema AND table_name='pr_phases'"), {'schema': schema})).scalars().all()
                    assert set(columns) == (set() if fail else {'client_id', 'tenant_id', 'op_id', 'digest', 'step', 'state', 'request', 'receipt'})
            finally:
                await engine.dispose()
        run_async(scenario())
