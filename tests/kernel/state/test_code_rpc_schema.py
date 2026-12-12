"""04.56: one forward RPC journal expansion with atomic failure and row bounds."""
from pathlib import Path
import shutil
import tempfile

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True])
def test_code_rpc_migration_is_atomic_after_reviewed_pr_journal(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_current_head() == '0072', 'the canonical feedback migration (05.55) must remain the single head'
    revision = scripts.get_revision('0022')
    assert revision.down_revision == '0021' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')
    # Same isolated post-DDL failure pattern as test_pr_phase_migration.
    with tempfile.TemporaryDirectory(prefix='b0456-rpc-migration-') as temporary:
        root = Path(temporary).resolve()
        assert root.parent == Path(tempfile.gettempdir()).resolve()
        copied = root/'migrations'
        shutil.copytree(Path(migrate.__file__).with_name('migrations'), copied,
            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        if fail:
            with (copied/'versions/0022_code_rpc.py').open('a', encoding='utf-8', newline='') as stream:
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
                    await connection.run_sync(upgrade, '0021')
                from agentogami.hosts.pr_phases import phases
                publication = dict(client_id='c', tenant_id='t', op_id='published', digest='d'*64,
                    step='branch', state='finished', request={'branch': 'work', 'head': 'a'*40},
                    receipt={'branch': 'work', 'head': 'a'*40})
                async with engine.begin() as connection:
                    await connection.execute(insert(phases).values(**publication))
                async with engine.connect() as connection:
                    if fail:
                        with pytest.raises(Exception, match='division by zero'):
                            await connection.run_sync(upgrade, '0022', copied)
                    else:
                        await connection.run_sync(upgrade, '0022')
                async with engine.connect() as connection:
                    assert (await connection.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == ('0021' if fail else '0022')
                    schema = engine.get_execution_options()['schema_translate_map']['cap_exec']
                    columns = (await connection.execute(text('SELECT column_name FROM information_schema.columns '
                        "WHERE table_schema=:schema AND table_name='rpc'"), {'schema': schema})).scalars().all()
                    assert set(columns) == (set() if fail else {'client_id', 'tenant_id', 'run_id',
                        'parent_op_id', 'tool_call_id', 'tool', 'request_hash', 'state', 'sequence',
                        'generation', 'args', 'result', 'result_hash'})
                    assert dict((await connection.execute(select(phases))).mappings().one()) == publication
                if not fail:
                    from agentogami.capabilities.exec.rpc import rpc
                    row = dict(client_id='c', tenant_id='t', run_id='r', parent_op_id='p',
                        tool_call_id='rpc-'+'a'*64, tool='read_task', request_hash='b'*64,
                        state='started', sequence=1, generation=1, args={}, result=None, result_hash=None)
                    async with engine.begin() as connection:
                        await connection.execute(insert(rpc).values(**row))
                    for changes, constraint in (({}, 'pk_exec_rpc'),
                            ({'sequence': 51}, 'ck_exec_rpc_sequence'),
                            ({'state': 'invented'}, 'ck_exec_rpc_(state|result)'),
                            ({'result_hash': 'c'*64}, 'ck_exec_rpc_result')):
                        candidate = row if not changes else {**row, 'sequence': 2, 'tool_call_id': 'rpc-'+'c'*64, **changes}
                        with pytest.raises(IntegrityError, match=constraint):
                            async with engine.begin() as connection:
                                await connection.execute(insert(rpc).values(**candidate))
                    async with engine.connect() as connection:
                        assert len((await connection.execute(select(rpc))).all()) == 1
            finally:
                await engine.dispose()
        run_async(scenario())
