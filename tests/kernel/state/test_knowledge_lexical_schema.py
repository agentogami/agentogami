"""R1 migration 0050: `cap_knowledge.chunks.lexical`, a nullable tsvector, and a partial GIN index on the rows that have it.

Forward-only, one head, an expand step on 0049, and like 0037 a metadata-only change: no backfill and no rewrite, so a
live agent's search does not change on deploy (STUDY-2026-11 section 11). `text_vector` is untouched.
"""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import insert, select, text

from agentogami.capabilities.knowledge.store import chunk_rows, indexes, sources
from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async

VECTOR = [1.0] + [0.0] * 767


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0049():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0050")
    assert revision.down_revision == "0049"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


@pytest.mark.postgres
def test_the_column_and_partial_index_arrive_on_rows_without_a_rewrite_or_backfill(empty_state_db):
    fresh_schema = empty_state_db.schema

    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        physical = engine.get_execution_options().get("schema_translate_map", {}).get("cap_knowledge", "cap_knowledge")
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0049")
            async with engine.begin() as conn:
                await conn.execute(insert(indexes).values(client_id="c1", tenant_id="t1", name="idx",
                                                          model_id="offline", dimensions=768))
                await conn.execute(insert(sources).values(client_id="c1", tenant_id="t1", index_name="idx", source_id="s",
                                                          kind="document", source="a.pdf", content_sha256="a" * 64))
                for n in range(3):
                    await conn.execute(insert(chunk_rows).values(client_id="c1", tenant_id="t1", index_name="idx",
                        chunk_id=f"c{n}", source_id="s", position=n + 1, total=3, text="needle text", model_id="offline",
                        dimensions=768, embedding=VECTOR))
                assert not (await conn.execute(text(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = :s AND table_name = 'chunks' "
                    "AND column_name = 'lexical'"), {"s": physical})).first()
                before = (await conn.execute(text(
                    "SELECT c.relfilenode, c.reltuples FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = :s AND c.relname = 'chunks'"), {"s": physical})).one()
                text_vectors = (await conn.execute(text(
                    f'SELECT text_vector::text FROM "{physical}".chunks ORDER BY chunk_id'))).scalars().all()
            await migrate.upgrade(engine, contract=True)
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0069"   # the head now: 0051 (R4) and 0052 follow this revision
                column = (await conn.execute(text(
                    "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_schema = :s AND table_name = 'chunks' AND column_name = 'lexical'"),
                    {"s": physical})).one()
                assert tuple(column) == ("tsvector", "YES", None)
                after = (await conn.execute(text(
                    "SELECT c.relfilenode, c.reltuples FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = :s AND c.relname = 'chunks'"), {"s": physical})).one()
                assert after[0] == before[0], "adding the column must not rewrite the table"
                assert (await conn.execute(select(chunk_rows.c.lexical))).scalars().all() == [None, None, None]
                assert (await conn.execute(text(
                    f'SELECT text_vector::text FROM "{physical}".chunks ORDER BY chunk_id'))).scalars().all() == text_vectors
                definition = (await conn.execute(text(
                    "SELECT indexdef FROM pg_indexes WHERE schemaname = :s AND indexname = 'ix_knowledge_chunks_lexical'"),
                    {"s": physical})).scalar_one()
                assert "USING gin (lexical)" in definition and "WHERE (lexical IS NOT NULL)" in definition
                # The existing text index stays.
                assert (await conn.execute(text(
                    "SELECT count(*) FROM pg_indexes WHERE schemaname = :s AND indexname = 'ix_knowledge_text'"),
                    {"s": physical})).scalar_one() == 1
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
        finally:
            await engine.dispose()

    run_async(scenario())
