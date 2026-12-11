"""Issue #80, agentic-rag AR.7, migration 0055: the document's AI summary (`sources.summary`), nullable.

Forward-only, one head, an expand step on 0052, and a metadata-only change: no backfill and no rewrite, so a live agent's card and
answers do not change on deploy (a source ingested before this release keeps NULL for good).
"""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError

from agentogami.capabilities.knowledge.store import indexes, sources
from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0052():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0055")
    assert scripts.get_heads() == ["0067"] and revision.down_revision == "0054"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert "ACCESS EXCLUSIVE" in revision.module.__doc__, "the docstring states the lock truthfully"


@pytest.mark.postgres
def test_the_column_arrives_null_on_existing_rows_without_a_rewrite_and_guards_new_rows(empty_state_db):
    fresh_schema = empty_state_db.schema

    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def relfilenode(conn, physical):
        return (await conn.execute(text(
            "SELECT c.relfilenode FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND c.relname = 'sources'"), {"s": physical})).scalar_one()

    async def column(conn, physical):
        return (await conn.execute(text(
            "SELECT data_type || ' ' || is_nullable || ' ' || coalesce(column_default, '-') FROM information_schema.columns "
            "WHERE table_schema = :s AND table_name = 'sources' AND column_name = 'summary'"), {"s": physical})).scalar_one_or_none()

    async def scenario():
        engine = fresh_schema.engine()
        physical = engine.get_execution_options().get("schema_translate_map", {}).get("cap_knowledge", "cap_knowledge")
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0052")
            async with engine.begin() as conn:
                await conn.execute(insert(indexes).values(client_id="c1", tenant_id="t1", name="idx", model_id="offline", dimensions=768))
                await conn.execute(insert(sources).values(client_id="c1", tenant_id="t1", index_name="idx", source_id="s",
                                                          kind="document", source="a.pdf", content_sha256="a" * 64))
                assert await column(conn, physical) is None
                before = await relfilenode(conn, physical)
            await migrate.upgrade(engine, contract=True)
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0067"
                assert await column(conn, physical) == "jsonb YES -"
                assert await relfilenode(conn, physical) == before, "adding the column must not rewrite the table"
                assert (await conn.execute(select(sources.c.summary))).scalars().all() == [None], "no backfill: an old source stays NULL"
            for bad in ('[1]', '"x"', '3'):
                with pytest.raises(IntegrityError):
                    async with engine.begin() as conn:
                        await conn.execute(text(f"UPDATE \"{physical}\".sources SET summary = '{bad}'::jsonb"))
            async with engine.begin() as conn:
                await conn.execute(text(f"UPDATE \"{physical}\".sources SET summary = '{{\"state\": \"done\"}}'::jsonb"))
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
        finally:
            await engine.dispose()

    run_async(scenario())
