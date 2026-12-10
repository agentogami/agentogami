"""R4 migration 0051: where a chunk sits in its document (`chunks.section_id/start_char/end_char/page_from/page_to`) and the
document's anatomy (`sources.anatomy`), all nullable.

Forward-only, one head, an expand step on 0050, and a metadata-only change: no backfill and no rewrite, so a live agent's
search, citations and test-world pins do not change on deploy (STUDY-2026-11 section 11).
"""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError

from agentogami.capabilities.knowledge.store import chunk_rows, indexes, sources
from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async

VECTOR = [1.0] + [0.0] * 767
NEW_CHUNK_COLUMNS = ("section_id", "start_char", "end_char", "page_from", "page_to")


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0050():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0051")
    assert scripts.get_heads() == ["0067"] and revision.down_revision == "0050"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert "ACCESS EXCLUSIVE" in revision.module.__doc__, "the docstring states the lock truthfully"


@pytest.mark.postgres
def test_the_columns_arrive_null_on_existing_rows_without_a_rewrite_or_backfill_and_guard_new_rows(empty_state_db):
    fresh_schema = empty_state_db.schema

    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def relfilenodes(conn, physical):
        return dict((await conn.execute(text(
            "SELECT c.relname, c.relfilenode FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND c.relname IN ('chunks', 'sources')"), {"s": physical})).all())

    async def columns(conn, physical, table, names):
        return dict((await conn.execute(text(
            "SELECT column_name, data_type || ' ' || is_nullable || ' ' || coalesce(column_default, '-') "
            "FROM information_schema.columns WHERE table_schema = :s AND table_name = :t AND column_name = ANY(:n)"),
            {"s": physical, "t": table, "n": list(names)})).all())

    async def scenario():
        engine = fresh_schema.engine()
        physical = engine.get_execution_options().get("schema_translate_map", {}).get("cap_knowledge", "cap_knowledge")
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0050")
            async with engine.begin() as conn:
                await conn.execute(insert(indexes).values(client_id="c1", tenant_id="t1", name="idx",
                                                          model_id="offline", dimensions=768))
                await conn.execute(insert(sources).values(client_id="c1", tenant_id="t1", index_name="idx", source_id="s",
                                                          kind="document", source="a.pdf", content_sha256="a" * 64))
                for n in range(3):
                    await conn.execute(insert(chunk_rows).values(client_id="c1", tenant_id="t1", index_name="idx",
                        chunk_id=f"c{n}", source_id="s", position=n + 1, total=3, text="needle text", model_id="offline",
                        dimensions=768, embedding=VECTOR))
                assert await columns(conn, physical, "chunks", NEW_CHUNK_COLUMNS) == {}
                assert await columns(conn, physical, "sources", ["anatomy"]) == {}
                before = await relfilenodes(conn, physical)
                text_vectors = (await conn.execute(text(
                    f'SELECT text_vector::text FROM "{physical}".chunks ORDER BY chunk_id'))).scalars().all()
            await migrate.upgrade(engine, contract=True)
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0067"
                assert await columns(conn, physical, "chunks", NEW_CHUNK_COLUMNS) == {
                    "section_id": "text YES -", "start_char": "integer YES -", "end_char": "integer YES -",
                    "page_from": "integer YES -", "page_to": "integer YES -"}
                assert await columns(conn, physical, "sources", ["anatomy"]) == {"anatomy": "jsonb YES -"}
                assert await relfilenodes(conn, physical) == before, "adding the columns must not rewrite either table"
                row = (await conn.execute(select(*(chunk_rows.c[name] for name in NEW_CHUNK_COLUMNS)).order_by(chunk_rows.c.chunk_id))).all()
                assert row == [(None,) * 5] * 3, "no backfill: every existing chunk stays NULL"
                assert (await conn.execute(select(sources.c.anatomy))).scalars().all() == [None]
                assert (await conn.execute(text(
                    f'SELECT text_vector::text FROM "{physical}".chunks ORDER BY chunk_id'))).scalars().all() == text_vectors
            # the guards: NULL and a sound value pass, a span or page range that cannot be one is refused
            def chunk(n, **values):
                return insert(chunk_rows).values(client_id="c1", tenant_id="t1", index_name="idx", chunk_id=f"n{n}", source_id="s",
                    position=10 + n, total=20, text="x", model_id="offline", dimensions=768, embedding=VECTOR, **values)
            async with engine.begin() as conn:
                await conn.execute(chunk(0, section_id="s1", start_char=0, end_char=5, page_from=1, page_to=1))
                await conn.execute(chunk(1, start_char=None, end_char=None))
            for n, bad in enumerate([dict(start_char=5, end_char=5), dict(start_char=7, end_char=3), dict(start_char=-1, end_char=4),
                                     dict(start_char=3), dict(end_char=3), dict(page_from=0, page_to=1), dict(page_from=3, page_to=2),
                                     dict(page_from=2)], 2):
                with pytest.raises(IntegrityError):
                    async with engine.begin() as conn:
                        await conn.execute(chunk(n, **bad))
            for bad in ('[1]', '"x"', '3'):
                with pytest.raises(IntegrityError):
                    async with engine.begin() as conn:
                        await conn.execute(text(f"UPDATE \"{physical}\".sources SET anatomy = '{bad}'::jsonb"))
            async with engine.begin() as conn:
                await conn.execute(text(f"UPDATE \"{physical}\".sources SET anatomy = '{{\"version\": 1}}'::jsonb"))
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
        finally:
            await engine.dispose()

    run_async(scenario())
