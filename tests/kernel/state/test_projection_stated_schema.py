"""(review 1, finding 2), migration 0060: `history_projections.stated`, what a compacted request states again.

Forward-only, one head, an expand step on top of 0059: one nullable column, so an existing projection keeps its meaning (NULL:
it states nothing again, as before) and an older binary that does not read it keeps working. The database refuses anything but
a JSON object (the record of what the summary's request stated, `events/stated.py`). Its one writer is context (`kernel/context/projections.py`); erasure purges the whole row (`hosts/erasure_registry.py`).
"""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0059():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0060")
    assert scripts.get_heads() == ["0066"] and revision.down_revision == "0059"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_column_is_contexts_and_nobody_elses():
    assert "stated" in tables.history_projections.c and tables.history_projections.c.stated.nullable
    assert WRITERS["history_projections"] == "context"


@pytest.mark.postgres
def test_the_column_arrives_on_top_of_0059_and_holds_only_an_object(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    def columns(conn):
        return conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
                                 "AND table_name = 'history_projections'"))

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0059")
                assert "stated" not in {row[0] for row in await columns(conn)}
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0065"
                assert "stated" in {row[0] for row in await columns(conn)}
                definition = (await conn.execute(text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_history_projections_stated' "
                    "AND conrelid = 'history_projections'::regclass"
                ))).scalar_one()
            assert "jsonb_typeof(stated)" in definition and "'object'" in definition and "IS NULL" in definition
        finally:
            await engine.dispose()

    run_async(scenario())
