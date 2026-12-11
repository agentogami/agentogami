"""item 10 S9, canonical 0035: the two lookup indexes of `erased_runs`; expand, forward-only, nothing rewritten."""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_0035_adds_the_two_erased_run_lookup_indexes_without_touching_a_row(fresh_schema):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0035')
    assert scripts.get_heads() == ['0067'] and revision.down_revision == '0034'  # 0036 (05.56) follows
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        async def indexes(conn):
            return {row[0]: row[1] for row in await conn.execute(text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'erased_runs' AND schemaname = current_schema()"))}
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0034')
            async with engine.begin() as conn:
                assert set(await indexes(conn)) == {'pk_erased_runs'}
                await conn.execute(text(
                    "INSERT INTO erased_runs (client_id,tenant_id,run_id,workspace_id,workspace_owner_subject_id,root_run_id,"
                    "principal_kind,principal_subject_digest,session_digest,status,mode,generation,spec_hash,"
                    "request_fingerprint,provenance_digest,run_created_at) VALUES ('c1','t1','r1','ws_a','u1','r1','user',"
                    "'d','sd','completed','chat',0,'s','f','p',now())"))
                before = (await conn.execute(text('SELECT * FROM erased_runs'))).all()
            await migrate.upgrade(engine, contract=True)
            async with engine.begin() as conn:
                found = await indexes(conn)
                assert set(found) == {'pk_erased_runs', 'ix_erased_runs_session', 'ix_erased_runs_workspace'}
                assert 'client_id, tenant_id, session_digest' in found['ix_erased_runs_session']
                assert 'client_id, tenant_id, workspace_id' in found['ix_erased_runs_workspace']
                assert (await conn.execute(text('SELECT * FROM erased_runs'))).all() == before
            await migrate.upgrade(engine, contract=True)  # the same head is safe to reopen
        finally:
            await engine.dispose()
    run_async(scenario())
