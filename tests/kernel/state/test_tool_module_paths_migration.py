"""05.49 canonical migration `tool_module_paths`: stored specs follow the brain's tool modules to their new import paths.

A snapshot naming `agentogami.ext.brain.kernel` is re-keyed under the hash of the renamed spec, and `runs` and `feedback` follow;
a snapshot with no old path, and one whose stored hash is not the hash of its stored spec, are not touched; running it again
changes nothing."""
import importlib
from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import insert, select, text

from agentogami.capabilities.quality.tables import feedback
from agentogami.kernel.state import migrate, tables
from agentogami.testing.db import run_async


VERSIONS = Path(migrate.__file__).with_name('migrations') / 'versions'
[_FILE] = sorted(VERSIONS.glob('[0-9][0-9][0-9][0-9]_tool_module_paths.py'))   # its number is the next free one at the move
MIGRATION = importlib.import_module('agentogami.kernel.state.migrations.versions.' + _FILE.stem)


def spec_of(name, modules):
    return {'spec_version': 1, 'name': name, 'version': 'v1', 'tools': {'modules': modules}, 'instructions': 'agentogami.ext.brain is prose here'}


def snapshot(spec, *, hash_=None, report=None):
    return {'client_id': 'c1', 'tenant_id': 't1', 'spec_hash': hash_ or MIGRATION.canonical_hash(spec), 'spec': spec,
            'report': report or {}, 'core_release': '0.1.0'}


@pytest.mark.parametrize('old,new', [
    ('agentogami.ext.brain.kernel', 'brain.kernel'), ('agentogami.ext.brain', 'brain'), ('agentogami.ext.workspace', 'brain.ext.workspace'),
    ('brain.kernel', 'brain.kernel'), ('acme.tools', 'acme.tools'), ('agentogami.extra', 'agentogami.extra'),
    ('agentogami.ext_not', 'agentogami.ext_not')])
def test_rename_is_exactly_the_two_moved_prefixes(old, new):
    assert MIGRATION.rename(old) == new


@pytest.mark.postgres
def test_stored_specs_follow_the_moved_tool_modules_and_a_second_run_changes_nothing(empty_state_db):
    # The fixture, not `from conftest import`: which conftest that names depends on the collection order.
    fresh_schema = empty_state_db.schema
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision(MIGRATION.revision)
    assert revision.down_revision == MIGRATION.down_revision and Path(revision.module.__file__) == Path(MIGRATION.__file__)
    assert revision.module.migration_kind == 'contract' and not hasattr(revision.module, 'downgrade')
    rows = empty_state_db
    old = spec_of('brain', ['agentogami.ext.brain.kernel', 'agentogami.ext.brain.connection_tools', 'acme.extra'])
    plain = spec_of('acme', ['acme.tools'])
    tampered = spec_of('tampered', ['agentogami.ext.brain.kernel'])
    report = {'tools': [{'module': 'agentogami.ext.brain.kernel', 'name': 'research_read', 'note': 'agentogami.ext.brain stays in prose'}]}
    old_hash, plain_hash, tampered_hash = MIGRATION.canonical_hash(old), MIGRATION.canonical_hash(plain), 'f' * 64
    renamed = {**old, 'tools': {'modules': ['brain.kernel', 'brain.connection_tools', 'acme.extra']}}
    new_hash = MIGRATION.canonical_hash(renamed)
    assert len({old_hash, new_hash}) == 2

    async def scenario():
        engine = fresh_schema.engine()

        def upgrade_to(connection, target):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, target)
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade_to, MIGRATION.down_revision)
            async with engine.begin() as conn:
                await conn.execute(insert(tables.spec_snapshots).values(**snapshot(old, report=report)))
                await conn.execute(insert(tables.spec_snapshots).values(**snapshot(plain)))
                await conn.execute(insert(tables.spec_snapshots).values(**snapshot(tampered, hash_=tampered_hash)))
                for run_id, spec_hash in (('r-old', old_hash), ('r-plain', plain_hash), ('r-tampered', tampered_hash)):
                    await conn.execute(insert(tables.runs).values(**rows.run_row(run_id=run_id, status='completed', spec_hash=spec_hash)))
                await conn.execute(insert(feedback).values(client_id='c1', tenant_id='t1', feedback_id='f1', run_id='r-old',
                    spec_hash=old_hash, subject_id='u1', giver_kind='end_user', rating='up'))
            await migrate.upgrade(engine, contract=True)
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == scripts.get_heads()[0]   # head-agnostic: later expand revisions follow the 0038 contract (0040)
                found = {row.spec_hash: row for row in (await conn.execute(select(tables.spec_snapshots))).all()}
                assert set(found) == {new_hash, plain_hash, tampered_hash}, 'the old key is gone, the others stay'
                assert found[new_hash].spec == renamed and found[new_hash].core_release == '0.1.0'
                assert found[new_hash].report['tools'][0]['module'] == 'brain.kernel'
                assert found[new_hash].report['tools'][0]['note'] == 'agentogami.ext.brain stays in prose', 'only module fields change'
                assert found[new_hash].spec['instructions'] == old['instructions'], 'prose is never renamed'
                assert found[plain_hash].spec == plain and found[tampered_hash].spec == tampered
                hashes = dict((await conn.execute(select(tables.runs.c.run_id, tables.runs.c.spec_hash))).all())
                assert hashes == {'r-old': new_hash, 'r-plain': plain_hash, 'r-tampered': tampered_hash}
                assert (await conn.execute(select(feedback.c.spec_hash))).scalar_one() == new_hash
            async with engine.begin() as conn:
                again = await conn.run_sync(lambda connection: MIGRATION.rewrite(connection))
            assert again == 0, 'a second run changes nothing'
            async with engine.connect() as conn:
                assert set((await conn.execute(select(tables.spec_snapshots.c.spec_hash))).scalars()) == {new_hash, plain_hash, tampered_hash}
        finally:
            await engine.dispose()
    run_async(scenario())
