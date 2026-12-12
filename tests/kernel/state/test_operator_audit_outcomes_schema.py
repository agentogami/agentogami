"""Migration 0071: the Operator area's list of changes also records what did not change (a refused key change, a check of a key) and
"Back to the server file" under its own name.

Forward-only, one head, an expand step on 0070: the action and detail checks of 0069 are replaced under their own names by ones that
accept every row the old ones did, plus three actions and one detail key (`outcome`). A row stays insert-only, and a value-shaped
field still has nowhere to land."""
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0070():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0071")
    assert scripts.get_heads() == ["0072"] and revision.down_revision == "0070"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_writer_and_the_check_name_the_same_actions():
    from agentogami.hosts.operator_audit import ACTIONS
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert set(scripts.get_revision("0071").module.ACTIONS) == set(ACTIONS)


@pytest.mark.postgres
def test_old_rows_stay_and_the_new_actions_and_outcome_are_accepted_but_nothing_value_shaped(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    insert = text("INSERT INTO operator_audit (client_id, tenant_id, audit_id, actor, action, target, detail) "
                  "VALUES ('c1', '*', CAST(:a AS uuid), 'owner', :act, 'openai_api_key', CAST(:d AS jsonb))")
    ids = iter(f"{n:08d}-1111-4111-8111-111111111111" for n in range(1, 100))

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
                await conn.run_sync(upgrade, "0070")
                await conn.commit()
            async with engine.begin() as conn:   # a row an older binary wrote before the upgrade
                await conn.execute(insert, {"a": next(ids), "act": "route_saved", "d": '{"revision": 4, "note": "x"}'})
            assert await refused(engine, insert, a=next(ids), act="key_tested", d='{"outcome": "accepted"}'), "0070 refused it"
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.begin() as conn:
                assert (await conn.execute(text("SELECT count(*) FROM operator_audit"))).scalar_one() == 1, "the old row stays"
                for action, detail in (("route_file", '{"revision": 5}'), ("key_refused", '{"outcome": "key_refused"}'),
                                       ("key_tested", '{"outcome": "answered"}'), ("key_set", '{"hint": "k9Qz"}')):
                    await conn.execute(insert, {"a": next(ids), "act": action, "d": detail})
            assert await refused(engine, insert, a=next(ids), act="key_read", d="{}"), "a known action only"
            assert await refused(engine, insert, a=next(ids), act="key_refused", d='{"key": "sk-x"}'), "no value-shaped field"
            assert await refused(engine, insert, a=next(ids), act="key_tested", d='{"outcome": "ok", "value": "sk-x"}')
            assert await refused(engine, text("DELETE FROM operator_audit")), "a row is never deleted"
        finally:
            await engine.dispose()
    run_async(scenario())
