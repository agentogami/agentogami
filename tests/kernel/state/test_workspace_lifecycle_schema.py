"""D272 canonical 0027: additive provenance, preserved legacy bytes, atomic DDL.

Copy the existing RPC migration test's reference transaction-failure precaution:
inject only into a disposable migration copy, never the shipped revision.
"""
from pathlib import Path
import shutil
import tempfile

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, Table, insert, select, text

from agentogami.kernel.state import migrate, tables
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True])
def test_d272_canonical_origin_upgrade_preserves_legacy_and_rolls_back_atomically(fresh_schema, state_db, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_heads() == ['0066'], 'canonical journal tables must follow the request-key digest contract'
    revision = scripts.get_revision('0027')
    assert revision.down_revision == '0026' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')
    with tempfile.TemporaryDirectory(prefix='b272-migration-') as temporary:
        copied = Path(temporary) / 'migrations'
        shutil.copytree(Path(migrate.__file__).with_name('migrations'), copied,
            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        if fail:
            with (copied / 'versions/0027_workspace_lifecycle.py').open('a', encoding='utf-8', newline='') as stream:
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
                async with engine.connect() as conn:
                    await conn.run_sync(upgrade, '0026')
                async with engine.begin() as conn:
                    legacy = await conn.run_sync(lambda sync: Table('runs', MetaData(), autoload_with=sync))
                    row = state_db.run_row(status='completed', input='synthetic legacy payload')
                    await conn.execute(insert(legacy).values(**row))
                    before = dict((await conn.execute(select(legacy))).mappings().one())
                async with engine.connect() as conn:
                    if fail:
                        with pytest.raises(Exception, match='division by zero'):
                            await conn.run_sync(upgrade, '0027', copied)
                    else:
                        await conn.run_sync(upgrade, '0027')
                        await conn.run_sync(upgrade, '0027')
                async with engine.connect() as conn:
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == ('0026' if fail else '0027')
                    columns = set((await conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='runs'"))).scalars())
                    private = {'workspace_id', 'workspace_owner_subject_id'}
                    assert columns & private == (set() if fail else private)
                    found = (await conn.execute(text("SELECT to_regclass('workspace_lifecycle')"))).scalar_one()
                    assert (found is None) == fail
                    after = dict((await conn.execute(text('SELECT * FROM runs'))).mappings().one())
                    assert {name: value for name, value in after.items() if name not in private} == before
                    if not fail:
                        assert after['workspace_id'] is None and after['workspace_owner_subject_id'] is None
                        assert (await conn.execute(select(tables.workspace_lifecycle))).all() == []
            finally:
                await engine.dispose()
        run_async(scenario())
