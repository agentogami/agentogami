"""migration 0059: `webhook_triggers` and `webhook_deliveries`, the platform's webhook triggers and their deliveries.

Forward-only, one head, an expand step (on 0057 for now: the integrator re-chains it after `0058_approval_rules`). The tables are
the host's (`hosts/webhook_rows.py` writes them), like `agent_copies`: the kernel's metadata and writer map hold none of them.
The replay guard is the database's: one accepted delivery id per trigger."""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import PRIVATE_TABLE_WRITERS, WRITERS
from agentogami.testing.db import run_async

TRIGGER = "wh_" + "a" * 32


def test_the_revision_is_the_one_head_forward_only_and_an_expand():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0059")
    assert scripts.get_heads() == ["0066"] and revision.down_revision == "0058"   # re-chained on 0058_approval_rules (batch 4)
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_tables_are_the_hosts_with_one_writer():
    for name in ("webhook_triggers", "webhook_deliveries"):
        assert name not in tables.metadata.tables and name not in WRITERS
        assert PRIVATE_TABLE_WRITERS[name] == "agentogami/hosts/webhook_rows.py"


@pytest.mark.postgres
def test_the_tables_arrive_on_top_of_0057_and_one_delivery_id_is_accepted_once(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    trigger = text("INSERT INTO webhook_triggers (client_id, tenant_id, trigger_id, workspace_id, name, instruction, fields, enabled, "
                   "key_id, nonce, ciphertext, secret_generation, revision, created_by) VALUES ('c1', :t, :id, 'ws_1', 'n', 'i', "
                   "CAST(:f AS jsonb), true, 'v1', :nonce, '\\x00'::bytea, 0, 0, 'u1')")
    delivery = text("INSERT INTO webhook_deliveries (client_id, tenant_id, record_id, trigger_id, delivery_id, outcome) "
                    "VALUES ('c1', '*', :r, :trigger, :d, :o)")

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
                await conn.run_sync(upgrade, "0057")
                assert (await conn.execute(text("SELECT to_regclass('webhook_triggers')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            nonce = b"\x01" * 12
            async with engine.begin() as conn:
                await conn.execute(trigger, {"t": "*", "id": TRIGGER, "f": "[]", "nonce": nonce})
            assert await refused(engine, trigger, t="t1", id="wh_" + "b" * 32, f="[]", nonce=nonce), "client-wide"
            assert await refused(engine, trigger, t="*", id="hook-1", f="[]", nonce=nonce), "a trigger id is wh_ and 32 hex"
            assert await refused(engine, trigger, t="*", id="wh_" + "c" * 32, f="{}", nonce=nonce), "fields are a list"
            assert await refused(engine, trigger, t="*", id="wh_" + "d" * 32, f="[]", nonce=b"\x01"), "a 12-byte nonce"
            async with engine.begin() as conn:
                await conn.execute(delivery, {"r": "r1", "trigger": TRIGGER, "d": "msg-1", "o": "accepted"})
                await conn.execute(delivery, {"r": "r2", "trigger": TRIGGER, "d": "msg-1", "o": "refused"})   # a replay's refusal
            assert await refused(engine, delivery, r="r3", trigger=TRIGGER, d="msg-1", o="accepted"), "one accepted id per trigger"
            assert await refused(engine, delivery, r="r4", trigger=TRIGGER, d=None, o="accepted"), "an acceptance names its id"
            assert await refused(engine, delivery, r="r5", trigger=TRIGGER, d="m", o="started"), "three outcomes"
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE webhook_deliveries SET outcome = 'failed' WHERE record_id = 'r1'"))
                await conn.execute(delivery, {"r": "r6", "trigger": TRIGGER, "d": "msg-1", "o": "accepted"})   # a failed try is retried
        finally:
            await engine.dispose()
    run_async(scenario())
