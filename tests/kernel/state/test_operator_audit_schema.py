"""Migration 0069: `operator_audit`, the Operator area's list of changes (a provider key set, put back or removed; later a
model route saved or restored).

Forward-only, one head, an expand step on 0068 (a new table nothing older reads). The table is the host's
(`hosts/operator_audit.py` writes it), not in the kernel's metadata or writer map. A row is never changed or deleted, and it
holds a reference, a hint and a revision at most: its `detail` takes only those keys, so no value has a column to land in."""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import PRIVATE_TABLE_WRITERS, WRITERS
from agentogami.testing.db import run_async

AUDIT = "11111111-1111-4111-8111-111111111111"


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0068():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0069")
    assert scripts.get_heads() == ["0070"] and revision.down_revision == "0068"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_table_is_the_hosts_with_one_writer():
    from agentogami.hosts.operator_audit import operator_audit
    assert "operator_audit" not in tables.metadata.tables and "operator_audit" not in WRITERS
    assert PRIVATE_TABLE_WRITERS["operator_audit"] == "agentogami/hosts/operator_audit.py"
    assert set(operator_audit.c.keys()) == {"client_id", "tenant_id", "audit_id", "created_at", "actor", "action", "target",
                                            "detail"}


@pytest.mark.postgres
def test_the_table_arrives_on_top_of_0068_and_refuses_a_change_an_unknown_action_and_a_value_shaped_detail(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    insert = text("INSERT INTO operator_audit (client_id, tenant_id, audit_id, actor, action, target, detail) "
                  "VALUES ('c1', :t, CAST(:a AS uuid), 'owner', :act, 'openai_api_key', CAST(:d AS jsonb))")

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
                await conn.run_sync(upgrade, "0068")
                assert (await conn.execute(text("SELECT to_regclass('operator_audit')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.begin() as conn:
                await conn.execute(insert, {"t": "*", "a": AUDIT, "act": "key_set", "d": '{"hint": "k9Qz"}'})
            other = "22222222-2222-4222-8222-222222222222"
            assert await refused(engine, insert, t="*", a=AUDIT, act="key_set", d="{}"), "one row per audit id"
            assert await refused(engine, insert, t="t1", a=other, act="key_set", d="{}"), "client-wide"
            assert await refused(engine, insert, t="*", a=other, act="key_read", d="{}"), "a known action only"
            assert await refused(engine, insert, t="*", a=other, act="key_set", d='{"key": "sk-x"}'), "no value-shaped field"
            assert await refused(engine, insert, t="*", a=other, act="key_set", d="[]"), "detail is an object"
            assert await refused(engine, text("UPDATE operator_audit SET actor = 'someone' WHERE audit_id = CAST(:a AS uuid)"),
                                 a=AUDIT), "a row is never changed"
            assert await refused(engine, text("DELETE FROM operator_audit WHERE audit_id = CAST(:a AS uuid)"), a=AUDIT), \
                "nor deleted"
        finally:
            await engine.dispose()
    run_async(scenario())
