"""SK-A2 migration 0056: `brain_skill_revisions` and `brain_skill_sets`, the brain skills the owner adds.

Forward-only, one head, an expand step on 0055. The tables are the host's (`hosts/brain_skill_store.py` writes them), like
`agent_copies`: the kernel's metadata and writer map hold none of them. A version row is insert-only for its content."""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

PIN = "sha256:" + "a" * 64


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0055():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0056")
    assert scripts.get_heads() == ["0066"] and revision.down_revision == "0055"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_tables_are_the_hosts_not_the_kernels():
    for name in ("brain_skill_revisions", "brain_skill_sets"):
        assert name not in tables.metadata.tables and name not in WRITERS


@pytest.mark.postgres
def test_the_tables_arrive_on_top_of_0055_and_guard_what_is_written(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    insert = text("INSERT INTO brain_skill_revisions (client_id, tenant_id, pin, name, description, files, created_by) "
                  "VALUES (:c, :t, :p, :n, 'Use when.', CAST(:f AS jsonb), 'u1')")

    async def refused(engine, statement, **values):
        try:
            async with engine.begin() as conn:
                await conn.execute(statement, values)
        except DBAPIError:
            return True
        return False

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0055")
                assert (await conn.execute(text("SELECT to_regclass('brain_skill_revisions')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.begin() as conn:
                await conn.execute(insert, {"c": "c1", "t": "*", "p": PIN, "n": "refunds", "f": '{"SKILL.md": "x"}'})
            assert await refused(engine, insert, c="c1", t="*", p=PIN, n="refunds", f='{"SKILL.md": "x"}'), "one row per pin"
            assert await refused(engine, insert, c="c1", t="t1", p="sha256:" + "b" * 64, n="r", f="{}"), "client-wide"
            assert await refused(engine, insert, c="c1", t="*", p="sha256:short", n="r", f="{}"), "a pin is a sha256"
            assert await refused(engine, insert, c="c1", t="*", p="sha256:" + "c" * 64, n="Bad Name", f="{}"), "a skill name"
            assert await refused(engine, insert, c="c1", t="*", p="sha256:" + "d" * 64, n="r", f="[]"), "files are an object"
            assert await refused(engine, text("UPDATE brain_skill_revisions SET name = 'other' WHERE pin = :p"), p=PIN), \
                "a version is never changed in place"
            sets = text("INSERT INTO brain_skill_sets (client_id, tenant_id, pins, disabled, revision, updated_by) "
                        "VALUES ('c1', '*', CAST(:p AS jsonb), '[]'::jsonb, :r, 'u1')")
            assert await refused(engine, sets, p="[]", r=0), "a saved set has revision 1 or more"
            assert await refused(engine, sets, p="{}", r=1), "pins are a list"
            async with engine.begin() as conn:
                await conn.execute(sets, {"p": "[]", "r": 1})
                await conn.execute(text("DELETE FROM brain_skill_revisions WHERE pin = :p"), {"p": PIN})   # the prune may delete
        finally:
            await engine.dispose()
    run_async(scenario())


def test_0057_is_the_one_head_forward_only_and_an_expand_on_0056():
    """0056 created `brain_skill_sets` without the `created_at` the table invariant asks of every table
    (`test_state_schema_snapshot`). A database that already ran 0056 never reruns it, so the column comes in a new revision."""
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0057")
    assert scripts.get_heads() == ["0066"] and revision.down_revision == "0056"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


@pytest.mark.postgres
def test_0057_gives_a_set_that_0056_already_wrote_its_created_at_and_a_fresh_database_has_it_from_the_start(fresh_schema):
    """A deployment that ran 0056 holds set rows with no `created_at`: 0057 adds it NOT NULL with `now()` for those rows (an expand
    step: an older binary that inserts without it still works); the rows' other columns are untouched. A fresh database has it."""
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    columns = text("SELECT column_name, is_nullable, column_default FROM information_schema.columns "
                   "WHERE table_schema = current_schema() AND table_name = 'brain_skill_sets' AND column_name = 'created_at'")
    insert = text("INSERT INTO brain_skill_sets (client_id, tenant_id, pins, disabled, revision, updated_by) "
                  "VALUES (:c, '*', CAST(:p AS jsonb), '[]'::jsonb, 1, 'u1')")

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0056")
                assert (await conn.execute(columns)).first() is None, "0056 has no created_at (it is never edited)"
                await conn.execute(insert, {"c": "ran-0056", "p": '["sha256:' + "a" * 64 + '"]'})
                await conn.commit()
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.begin() as conn:
                column, nullable, default = (await conn.execute(columns)).one()
                assert (column, nullable) == ("created_at", "NO") and "now()" in default
                old = (await conn.execute(text("SELECT created_at IS NOT NULL AS stamped, pins, revision, updated_by "
                                               "FROM brain_skill_sets WHERE client_id = 'ran-0056'"))).one()
                assert tuple(old) == (True, ["sha256:" + "a" * 64], 1, "u1"), "the old row keeps its content and gets a time"
                await conn.execute(insert, {"c": "after", "p": "[]"})   # a writer that does not name it (the store's own insert)
                assert (await conn.execute(text("SELECT created_at IS NOT NULL FROM brain_skill_sets WHERE client_id = 'after'"))
                        ).scalar_one() is True
        finally:
            await engine.dispose()
    run_async(scenario())
