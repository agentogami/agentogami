"""Migration 0070: `operator_model_routes`, the Operator area's model route: one row per client with the models the operator chose
for the brain's roles, each with up to two fallbacks, its revision and up to 20 earlier versions.

Forward-only, one head, an expand step on 0069 (a new table nothing older reads). The table is the host's
(`hosts/operator_routes.py` writes it), not in the kernel's metadata or writer map."""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import PRIVATE_TABLE_WRITERS, WRITERS
from agentogami.testing.db import run_async


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0069():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0070")
    assert scripts.get_heads() == ["0072"] and revision.down_revision == "0069"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_table_is_the_hosts_with_one_writer():
    from agentogami.hosts.operator_routes import operator_model_routes
    assert "operator_model_routes" not in tables.metadata.tables and "operator_model_routes" not in WRITERS
    assert PRIVATE_TABLE_WRITERS["operator_model_routes"] == "agentogami/hosts/operator_routes.py"
    assert set(operator_model_routes.c.keys()) == {"client_id", "tenant_id", "roles", "note", "history", "revision",
                                                   "updated_by", "created_at", "updated_at"}


@pytest.mark.postgres
def test_the_table_arrives_on_top_of_0069_one_row_per_client_and_refuses_a_bad_shape(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    insert = text("INSERT INTO operator_model_routes (client_id, tenant_id, roles, history, revision, updated_by) "
                  "VALUES (:c, :t, CAST(:r AS jsonb), CAST(:h AS jsonb), :n, :by)")
    good = {"c": "c1", "t": "*", "r": '{"main": {"model": "a:b", "fallback": []}}', "h": "[]", "n": 1, "by": "owner"}

    async def refused(engine, **change):
        try:
            async with engine.begin() as conn:
                await conn.execute(insert, {**good, "c": "c2", **change})
        except DBAPIError:
            return True
        return False

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0069")
                assert (await conn.execute(text("SELECT to_regclass('operator_model_routes')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.begin() as conn:
                await conn.execute(insert, good)
            assert await refused(engine, c="c1"), "one row per client"
            assert await refused(engine, t="t1"), "client-wide"
            assert await refused(engine, n=0), "a saved route has revision 1 or more"
            assert await refused(engine, r="[]"), "roles is an object"
            assert await refused(engine, h="{}"), "history is a list"
            assert await refused(engine, h="[" + ",".join(["{}"] * 21) + "]"), "at most 20 earlier versions"
            assert await refused(engine, by=""), "someone saved it"
        finally:
            await engine.dispose()
    run_async(scenario())
