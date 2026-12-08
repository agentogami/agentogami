"""04.90 additive forward-only results migration; failed DDL fully rolls back.

Adapted from test_execution_journal_schema's real predecessor/DDL fault test.
"""
from pathlib import Path
import shutil

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('fail',[False,True])
def test_verification_migration_is_atomic_forward_expansion(fresh_schema,tmp_path,fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0015')
    assert len(scripts.get_heads())==1 and revision.down_revision=='0014'
    assert revision.module.migration_kind=='expand' and not hasattr(revision.module,'downgrade')
    copied = tmp_path/'migrations'
    shutil.copytree(Path(migrate.__file__).with_name('migrations'),copied,
        ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    if fail:
        with next((copied/'versions').glob('0015_*.py')).open('a',encoding='utf-8',newline='') as target:
            target.write("\n    op.execute('SELECT 1/0')\n")
    async def scenario():
        engine = fresh_schema.engine()
        def upgrade(connection,version,location=None):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            if location is not None: config.set_main_option('script_location',str(location))
            command.upgrade(config,version)
        try:
            async with engine.connect() as conn: await conn.run_sync(upgrade,'0014')
            async with engine.connect() as conn:
                if fail:
                    with pytest.raises(Exception,match='division by zero'):
                        await conn.run_sync(upgrade,'0015',copied)
                else:
                    await conn.run_sync(upgrade,'0015')
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one()==('0014' if fail else '0015')
                schema = engine.get_execution_options()['schema_translate_map']['cap_ver']
                found = (await conn.execute(text('SELECT count(*) FROM information_schema.tables WHERE table_schema=:schema AND table_name=\'results\''),{'schema':schema})).scalar_one()
                assert found==(0 if fail else 1)
        finally:
            await engine.dispose()
    run_async(scenario())
