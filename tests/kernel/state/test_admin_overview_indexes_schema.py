"""migration 0068: the five indexes the operator's Overview page reads through; expand, forward-only, no row and no column touched."""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate, tables
from agentogami.testing.db import run_async

WANTED = {
    "runs": ("ix_runs_client_created", "(client_id, created_at)"),
    "reservations": ("ix_reservations_client_created", "(client_id, created_at)"),
    "outbox_events": ("ix_outbox_events_settled_created", "(client_id, created_at)"),
    "usage_daily_rollups": ("ix_usage_daily_rollups_client_day", "(client_id, day_utc)"),
    "budget_scopes": ("ix_budget_scopes_kind_period", "(client_id, kind, period)"),
}


def test_0068_is_an_expand_step_with_no_downgrade_after_0067():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0068")
    assert revision.down_revision == "0067" and scripts.get_heads() == ["0068"]
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_metadata_declares_the_indexes_the_migration_makes():
    declared = {index.name for table in tables.metadata.tables.values() for index in table.indexes}
    assert {"ix_runs_client_created", "ix_reservations_client_created", "ix_outbox_events_settled_created",
            "ix_budget_scopes_kind_period"} <= declared


@pytest.mark.postgres
def test_0068_adds_the_indexes_without_touching_a_row_and_the_settled_one_is_partial(fresh_schema):
    async def scenario():
        engine = fresh_schema.engine()

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, version)

        async def indexes(conn):
            return {row[0]: row[1] for row in await conn.execute(text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() AND indexname LIKE 'ix\\_%'"))}

        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0067")
            async with engine.begin() as conn:
                assert not {name for name, _ in WANTED.values()} & set(await indexes(conn))
                await conn.execute(text(
                    "INSERT INTO budget_scopes (client_id,tenant_id,kind,key,period,currency,allowance,settled,held,model_requests,tool_calls) "
                    "VALUES ('c1','t1','principal','k','2026-12-10','USD',1,0,0,0,0)"))
                before = (await conn.execute(text("SELECT * FROM budget_scopes"))).all()
            await migrate.upgrade(engine, contract=True)
            async with engine.begin() as conn:
                found = await indexes(conn)
                for table, (name, columns) in WANTED.items():
                    assert name in found and f"ON {fresh_schema.name}.{table} USING btree {columns}" in found[name].replace('"', ""), (name, found.get(name))
                assert "WHERE (type = 'attempt.settled'::text)" in found["ix_outbox_events_settled_created"]
                assert (await conn.execute(text("SELECT * FROM budget_scopes"))).all() == before
            await migrate.upgrade(engine, contract=True)       # the same head is safe to reopen
        finally:
            await engine.dispose()

    run_async(scenario())
