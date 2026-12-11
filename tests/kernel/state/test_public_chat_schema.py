"""migration 0064: a customer agent's public chat page and widget are off until the client turns them on.

`agent_addresses.public_chat` says whether the platform's public door serves the agent's chat page and widget. An address made
before this revision belonged to an agent whose public link was already in use (it was live as soon as the agent went live), so it
stays on; an address made after it starts off. `public_chat_by` and `public_chat_at` record the person whose click set it, and come
together. Forward-only, one head, an expand step (new columns with defaults: an older binary writes and reads the table unchanged).
Policy stays the one writer (`kernel/policy/developer_keys.py:set_public_chat`).
"""
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
ADDRESS = text("INSERT INTO agent_addresses (client_id, tenant_id, workspace_id, slug) VALUES (:c, '*', :w, :s)")


def test_the_revision_is_the_one_head_forward_only_and_an_expand():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0064")
    assert scripts.get_heads() == ["0070"] and revision.down_revision == "0063"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert WRITERS["agent_addresses"] == "policy"


@pytest.mark.postgres
def test_an_address_made_before_keeps_its_public_link_and_a_new_one_starts_off(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0063")
            async with engine.begin() as conn:
                await conn.execute(ADDRESS, {"c": "c1", "w": "ws_old", "s": "old-abc234"})
            await migrate.upgrade(engine, contract=True)
            async with engine.begin() as conn:
                await conn.execute(ADDRESS, {"c": "c1", "w": "ws_new", "s": "new-abc234"})
            async with engine.connect() as conn:
                rows = dict((await conn.execute(text("SELECT workspace_id, public_chat FROM agent_addresses"))).all())
            assert rows == {"ws_old": True, "ws_new": False}, "in use before: kept on; made after: off until the client's click"
            try:
                async with engine.begin() as conn:
                    await conn.execute(text("UPDATE agent_addresses SET public_chat_by = 'u1' WHERE workspace_id = 'ws_new'"))
                refused = False
            except IntegrityError:
                refused = True
            assert refused, "a person without the time of the click is refused"
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_set_public_chat_records_the_click_and_the_address_reads_it(state_db):
    from agentogami.contracts import Scope
    from agentogami.kernel.policy.developer_keys import address_of, ensure_address, set_public_chat
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(Scope.system("c1")) as uow:
            made = await ensure_address(uow, client_id="c1", workspace_id="ws_1", make_slug=lambda: "bakery-abc234")
        assert made.public_chat is False
        async with units(Scope.system("c1")) as uow:
            on = await set_public_chat(uow, client_id="c1", workspace_id="ws_1", on=True, by="u1", at=NOW)
        assert on is not None and on.public_chat is True and on.public_chat_by == "u1" and on.public_chat_at == NOW
        async with units(Scope.system("c1")) as uow:
            assert (await address_of(uow, "c1", "ws_1")).public_chat is True
            assert await set_public_chat(uow, client_id="c1", workspace_id="ws_none", on=True, by="u1", at=NOW) is None
        async with units(Scope.system("c2")) as uow:
            assert await set_public_chat(uow, client_id="c2", workspace_id="ws_1", on=True, by="u1", at=NOW) is None, \
                "another client's address is not this client's to switch"
        async with units(Scope.system("c1")) as uow:
            off = await set_public_chat(uow, client_id="c1", workspace_id="ws_1", on=False, by="u2", at=NOW)
        assert off.public_chat is False and off.public_chat_by == "u2"

    state_db.run(scenario)
