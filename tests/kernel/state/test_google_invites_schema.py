"""migration 0044: `google_invites`, the people the admin invites from the panel. Forward-only, one head, additive (a new
table nothing older reads), and the table enforces what the routes rely on: the client-wide tenant `*`, an ASCII lowercase email
unique per client, an account unique per client and never `*`, and the writer map says policy writes it."""
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
INSERT = text("INSERT INTO google_invites (client_id, tenant_id, email, account, admin, invited_by, invited_at) "
              "VALUES (:c, :t, :e, :a, false, 'u9', :now)")


def row(**more):
    return {"c": "c1", "t": "*", "e": "new@example.com", "a": "u-0123456789abcdef", "now": NOW, **more}


def test_the_revision_is_the_one_head_forward_only_and_policy_writes_it():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0044")
    assert scripts.get_heads() == ["0069"] and revision.down_revision == "0043"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert WRITERS["google_invites"] == "policy"


@pytest.mark.postgres
def test_the_table_arrives_on_top_of_0043_and_refuses_what_the_routes_never_write(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0043")
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT to_regclass('google_invites')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0069"

            async def accepts(**more):
                async with engine.begin() as conn:
                    await conn.execute(INSERT, row(**more))

            async def refuses(**more):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(INSERT, row(**more))
                except IntegrityError:
                    return True
                return False

            async with engine.connect() as conn:   # 0047 (review round 1): a removal is a nullable mark on the kept row
                assert (await conn.execute(text("SELECT is_nullable FROM information_schema.columns WHERE table_name = 'google_invites' "
                                                "AND column_name = 'removed_at' AND table_schema = current_schema()"))).scalar_one() == "YES"
            await accepts()
            assert await refuses(), "the same email twice for one client"
            assert await refuses(a="u-other", e="same.account@example.com") is False, "another account is fine"
            assert await refuses(e="x@example.com", a="u-0123456789abcdef"), "the same account twice for one client"
            await accepts(c="c2")   # another client may invite the same address
            assert await refuses(e="Upper@example.com", a="u-1"), "an email is stored lowercase"
            assert await refuses(e="café@example.com", a="u-2"), "an email is ASCII"
            assert await refuses(e="", a="u-3"), "an email is not empty"
            assert await refuses(t="t1", e="a1@example.com", a="u-4"), "the row is client-wide: tenant *"
            assert await refuses(a="*", e="a2@example.com"), "an account is never the client-wide tenant"
            assert await refuses(a="", e="a3@example.com"), "an account is not empty"
            async with engine.connect() as conn:
                [count] = (await conn.execute(text("SELECT count(*) FROM google_invites"))).one()
            assert count == 3
        finally:
            await engine.dispose()

    run_async(scenario())
