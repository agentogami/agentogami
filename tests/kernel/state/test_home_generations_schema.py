"""migration 0049: `home_generations`, the person's current Home conversation number.

Forward-only, one head, an expand step on 0048. The table is the host's (`hosts/home_conversation.py` writes it), like
`billing_agent_cursors`: the kernel's metadata and writer map hold none of it.
"""
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0048():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0049")
    assert scripts.get_heads() == ["0070"] and revision.down_revision == "0048"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_table_is_the_hosts_not_the_kernels():
    assert "home_generations" not in tables.metadata.tables and "home_generations" not in WRITERS


@pytest.mark.postgres
def test_the_table_arrives_on_top_of_0048_one_row_per_person_and_a_negative_number_is_refused(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    insert = text("INSERT INTO home_generations (client_id, tenant_id, subject_id, generation, created_at, updated_at) "
                  "VALUES (:c, :t, :s, :g, :now, :now)")

    async def refused(engine, **values):
        try:
            async with engine.begin() as conn:
                await conn.execute(insert, {"now": NOW, **values})
        except IntegrityError:
            return True
        return False

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0048")
                assert (await conn.execute(text("SELECT to_regclass('home_generations')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0070"
            async with engine.begin() as conn:
                await conn.execute(insert, {"c": "c1", "t": "t1", "s": "u1", "g": 0, "now": NOW})
            assert await refused(engine, c="c1", t="t1", s="u1", g=1), "one row per person"
            assert await refused(engine, c="c1", t="t1", s="u2", g=-1), "a generation is not negative"
            assert await refused(engine, c="c1", t="t1", s="", g=0), "an owner coordinate is not empty"
        finally:
            await engine.dispose()
    run_async(scenario())
