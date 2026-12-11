"""migration 0058: `approval_rules`. Forward-only, one head, additive (a new table nothing older reads), policy writes it,
and the table refuses what the staff route never writes: a rule without a daily count limit, half an amount limit, a state other
than on or off, a client-wide row."""
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
INSERT = text("INSERT INTO approval_rules (client_id, tenant_id, rule_id, tool, tool_version, conditions, max_per_day, amount_arg, "
              "max_amount_per_day, set_by, staff_subject, state, revision) VALUES (:c, :t, :id, 'book_slot', '1', '[]', :n, :arg, "
              ":amount, 'staff1', 'staff', :state, 0)")


def test_the_revision_is_the_one_head_forward_only_and_policy_writes_it():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0058")
    assert scripts.get_heads() == ["0071"] and revision.down_revision == "0057"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert WRITERS["approval_rules"] == "policy"


@pytest.mark.postgres
def test_the_table_arrives_on_top_of_0057_and_refuses_a_rule_without_its_limits(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0057")
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT to_regclass('approval_rules')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            serial = iter(range(100))

            async def refuses(**more):
                values = {"c": "c1", "t": "t1", "id": f"r{next(serial)}", "n": 5, "arg": None, "amount": None, "state": "on", **more}
                try:
                    async with engine.begin() as conn:
                        await conn.execute(INSERT, values)
                except IntegrityError:
                    return True
                return False

            assert await refuses() is False
            assert await refuses(n=0), "every rule has a daily count limit"
            assert await refuses(arg="amount"), "an amount argument without its daily sum"
            assert await refuses(amount=50.0), "a daily sum without its argument"
            assert await refuses(arg="amount", amount=0.0), "a daily sum is positive"
            assert await refuses(arg="amount", amount=100.0) is False
            assert await refuses(state="deleted"), "a deleted rule's row is removed, never kept in a third state"
            assert await refuses(t="*"), "a rule belongs to one tenant"
            assert await refuses(id="r0"), "one row per rule id"
        finally:
            await engine.dispose()

    run_async(scenario())
