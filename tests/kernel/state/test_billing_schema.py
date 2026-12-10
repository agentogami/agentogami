"""migration 0047: the billing library's `bk_*` tables, `budget_caps.subscribed_accounts` and `billing_agent_cursors`.

Forward-only, one head, an expand step (nothing older reads any of it, and an existing caps row keeps its meaning). The `bk_*` DDL is
written out in the revision, never `create_all` at run time, so the contract that matters is DRIFT: the migrated schema must equal what
`billingkit.db.metadata` creates, table by table, column by column, constraint and index by index. A library change not carried into a
revision (or a revision edited by hand) fails here. The kernel's own metadata and writer map hold none of these tables: they are the
library's (written only by billingkit through `hosts/billing.py`) and the host's (`billing_agent_cursors`).
"""
from datetime import datetime, timezone

import importlib.util
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from schema_snapshot_writer import read_catalog
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0046():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0047")
    assert scripts.get_heads() == ["0066"] and revision.down_revision == "0046"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_no_billing_table_is_in_the_kernels_metadata_or_writer_map():
    pytest.importorskip("billingkit")
    from billingkit.db import metadata

    assert not any(name.startswith("bk_") or name == "billing_agent_cursors" for name in tables.metadata.tables)
    assert not any(name.startswith("bk_") or name == "billing_agent_cursors" for name in WRITERS)
    assert len(metadata.tables) == 13 and all(name.startswith("bk_") for name in metadata.tables)


if importlib.util.find_spec("billingkit") is not None:
    @pytest.mark.postgres
    def test_the_migrated_bk_tables_equal_the_librarys_metadata_so_drift_fails(pg_schema, fresh_schema):
        pytest.importorskip("billingkit")
        from billingkit.db import metadata

        from agentogami.testing.db import isolated_schema

        async def migrated():
            engine = fresh_schema.engine()
            try:
                await migrate.upgrade(engine, contract=True)
                async with engine.connect() as conn:
                    return await read_catalog(conn, fresh_schema.name)
            finally:
                await engine.dispose()

        async def created(schema):
            engine = schema.engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(metadata.create_all)
                async with engine.connect() as conn:
                    return await read_catalog(conn, schema.name)
            finally:
                await engine.dispose()

        from_migration = run_async(migrated())["tables"]
        with isolated_schema(pg_schema.url) as library_schema:
            from_library = run_async(created(library_schema))["tables"]
        assert set(from_library) == set(metadata.tables) and len(from_library) == 13
        for name, expected in from_library.items():
            assert from_migration[name] == expected, f"{name}: the migration differs from billingkit.db.metadata"

@pytest.mark.postgres
def test_the_columns_arrive_on_top_of_0046_and_an_existing_caps_row_keeps_its_meaning(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0046")
            async with engine.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO budget_caps (client_id, tenant_id, currency, platform_day, trial_day, paid_day, paid_accounts, "
                    "revision, updated_by, updated_at) VALUES ('c1', '*', 'USD', 5, 2, 50, '[\"acme\"]', 3, 'u9', :now)"), {"now": NOW})
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT to_regclass('bk_accounts'), to_regclass('billing_agent_cursors')"))).one() == (None, None)
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0066"
                row = (await conn.execute(text("SELECT paid_accounts, subscribed_accounts, revision FROM budget_caps"))).one()
            assert (row.paid_accounts, row.subscribed_accounts, row.revision) == (["acme"], [], 3), "the old row: same hand-marked list, none subscribed"

            async def run(statement, **params):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(statement, params)
                except IntegrityError:
                    return False
                return True

            update = text("UPDATE budget_caps SET subscribed_accounts = CAST(:v AS jsonb)")
            assert await run(update, v='["a", "b"]') and not await run(update, v='{"a": 1}') and not await run(update, v='"a"')
            cursor = text("INSERT INTO billing_agent_cursors (workspace_id, cursor, updated_at) VALUES (:w, :c, :u)")
            assert await run(cursor, w="ws_1", c="after-1", u=NOW)
            assert not await run(cursor, w="ws_1", c="after-2", u=NOW), "one cursor per live agent"
            assert not await run(cursor, w="", c="x", u=NOW), "an agent is named"
            assert not await run(text("INSERT INTO billing_agent_cursors (workspace_id, cursor) VALUES ('ws_2', 'x')")), "updated_at is required"
        finally:
            await engine.dispose()

    run_async(scenario())
