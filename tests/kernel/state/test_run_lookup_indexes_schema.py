"""migration 0073: the indexes the page's reads and each run's end look runs up by; expand, forward-only, no row and no column touched."""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate, tables
from agentogami.testing.db import run_async

WANTED = {
    "ix_runs_session": ("runs", "(client_id, tenant_id, session_id)", ""),
    "ix_runs_child_root": ("runs", "(client_id, tenant_id, root_run_id)", " WHERE (parent_run_id IS NOT NULL)"),
    "ix_runs_child_parent": ("runs", "(client_id, tenant_id, parent_run_id)", " WHERE (parent_run_id IS NOT NULL)"),
    "ix_outbox_events_admitted_workspace": ("outbox_events",
        "(client_id, tenant_id, (((payload -> 'workspace'::text) ->> 'workspace_id'::text)))",
        " WHERE ((type = 'run.admitted'::text) AND (((payload -> 'workspace'::text) ->> 'workspace_id'::text) IS NOT NULL))"),
}


def test_0073_is_an_expand_step_with_no_downgrade_after_0072():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0073")
    assert scripts.get_heads() == ["0073"] and revision.down_revision == "0072"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


@pytest.mark.postgres
def test_0073_adds_the_indexes_the_metadata_declares_without_touching_a_row(fresh_schema):
    async def scenario():
        engine = fresh_schema.engine()

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, version)

        async def indexes(conn):
            return {row[0]: row[1].replace('"', "") for row in await conn.execute(text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema()"))}

        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0072")
            async with engine.begin() as conn:
                assert not set(WANTED) & set(await indexes(conn))
                await conn.execute(text(
                    "INSERT INTO outbox_events (client_id,tenant_id,event_id,schema_version,seq,ts,type,session_id,run_id,root_run_id,payload) "
                    "VALUES ('c1','t1','e1',1,1,now(),'run.admitted','s1','r1','r1','{\"workspace\": {\"workspace_id\": \"w1\"}}')"))
                before = (await conn.execute(text("SELECT * FROM outbox_events"))).all()
            await migrate.upgrade(engine, contract=True)
            async with engine.begin() as conn:
                made = await indexes(conn)
                for name, (table, columns, where) in WANTED.items():
                    assert made[name] == f"CREATE INDEX {name} ON {fresh_schema.name}.{table} USING btree {columns}{where}"
                assert (await conn.execute(text("SELECT * FROM outbox_events"))).all() == before
                # what the table metadata declares is what the migration made: built from it, each index reads the same
                for name, (table, _, _) in WANTED.items():
                    await conn.execute(text(f"DROP INDEX {name}"))
                    [declared] = [index for index in tables.metadata.tables[table].indexes if index.name == name]
                    await conn.run_sync(declared.create)
                assert {name: (await indexes(conn))[name] for name in WANTED} == {name: made[name] for name in WANTED}
            await migrate.upgrade(engine, contract=True)       # the same head is safe to reopen
        finally:
            await engine.dispose()

    run_async(scenario())
