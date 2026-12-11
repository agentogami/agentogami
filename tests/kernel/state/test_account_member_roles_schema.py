"""migration 0067: `account_members.role`, the role an invitation gives (`member` or `builder`), and its one writer.

Forward-only, one head, an expand step: a column with a default, so every row from before is a `member` (today's behaviour), and a
CHECK that refuses any other value (`owner`, `admin`: a role is never raised by a row). Old code on the new schema never names the
column: its inserts get `member`, and its reads build a `Membership` without a role, which the registry holds as a member (fewer
rights, the safe direction).

The writer (`kernel/policy/account_members.py`) is attacked on real Postgres: an invitation stores its role, inviting again takes the
new role, `set_role` changes a pending invitation or a live member and nothing removed, and refuses a role outside the two.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(days=14)
OLD_INSERT = text("INSERT INTO account_members (client_id, tenant_id, email, member, invited_by, invited_at, expires_at, accepted_at) "
                  "VALUES ('c1', 'u-0000000000000001', :e, 'u-1111111111111111', 'u-owner', :now, :later, :acc)")


def _member(email: str) -> str:
    import hashlib
    return "u-" + hashlib.sha256(email.encode("ascii")).hexdigest()[:16]


def test_0067_is_an_expand_step_with_no_downgrade_below_the_one_head():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0067")
    assert scripts.get_heads() == ["0070"] and revision.down_revision == "0066"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


@pytest.mark.postgres
def test_rows_from_before_become_members_and_the_column_refuses_any_other_role(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0066")
            async with engine.begin() as conn:   # a pending invitation and a live member, written before the column existed
                await conn.execute(OLD_INSERT, {"e": "old@example.com", "now": NOW, "later": LATER, "acc": None})
                await conn.execute(OLD_INSERT, {"e": "live@example.com", "now": NOW, "later": LATER, "acc": NOW})
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0070"
                roles = (await conn.execute(text("SELECT email, role FROM account_members ORDER BY email"))).all()
            assert [tuple(r) for r in roles] == [("live@example.com", "member"), ("old@example.com", "member")]

            async with engine.begin() as conn:   # old code on the new schema names no role: the default
                await conn.execute(OLD_INSERT, {"e": "older@example.com", "now": NOW, "later": LATER, "acc": None})
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT role FROM account_members WHERE email = 'older@example.com'"))).scalar_one() == "member"

            async def refuses(role):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(text("UPDATE account_members SET role = :r WHERE email = 'old@example.com'"), {"r": role})
                except IntegrityError:
                    return True
                return False

            assert await refuses("builder") is False
            for bad in ("owner", "admin", "", "Builder"):
                assert await refuses(bad), bad
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT role FROM account_members WHERE email = 'old@example.com'"))).scalar_one() == "builder"
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_an_invitation_keeps_its_role_inviting_again_takes_the_new_one_and_set_role_changes_only_a_live_row(state_db):
    from agentogami.contracts import Scope
    from agentogami.kernel.policy import account_members as am
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(Scope.system("c-role")) as uow:
            plain = await am.invite(uow, client_id="c-role", account="u-team", email="mia@example.com",
                                    member=_member("mia@example.com"), invited_by="u-team", now=NOW)
            built = await am.invite(uow, client_id="c-role", account="u-team", email="bob@example.com",
                                    member=_member("bob@example.com"), invited_by="u-team", now=NOW, role="builder")
        assert (plain.role, built.role) == ("member", "builder"), "the default role is member"
        async with units(Scope.system("c-role")) as uow:
            again = await am.invite(uow, client_id="c-role", account="u-team", email="mia@example.com",
                                    member=_member("mia@example.com"), invited_by="u-team", now=NOW, role="builder")
        assert (again.role, again.revision) == ("builder", 2), "a renewed invitation takes the new role"
        with pytest.raises(ValueError):
            async with units(Scope.system("c-role")) as uow:
                await am.invite(uow, client_id="c-role", account="u-team", email="eve@example.com", member=_member("eve@example.com"),
                                invited_by="u-team", now=NOW, role="owner")
        async with units(Scope.system("c-role")) as uow:
            joined = await am.accept(uow, client_id="c-role", account="u-team", email="bob@example.com", now=NOW)
            assert joined is not None and joined.role == "builder", "a Join keeps the invitation's role"
            down = await am.set_role(uow, client_id="c-role", account="u-team", email="bob@example.com", role="member", now=NOW)
            assert down is not None and (down.role, down.revision, down.accepted) == ("member", joined.revision + 1, True)
            pending = await am.set_role(uow, client_id="c-role", account="u-team", email="mia@example.com", role="member", now=NOW)
            assert pending is not None and (pending.role, pending.accepted_at) == ("member", None)
            [held] = await am.list_memberships(uow, "c-role")
            assert held.role == "member"
            assert await am.set_role(uow, client_id="c-role", account="u-team", email="nobody@example.com", role="builder", now=NOW) is None
            assert await am.set_role(uow, client_id="c-role", account="u-other", email="bob@example.com", role="builder", now=NOW) is None, \
                "another account's row is not this one"
            await am.remove(uow, client_id="c-role", account="u-team", email="bob@example.com", by="u-team", now=NOW)
            assert await am.set_role(uow, client_id="c-role", account="u-team", email="bob@example.com", role="builder", now=NOW) is None, \
                "a removed person's row is history: never changed"
            assert await am.set_role(uow, client_id="c-role", account="u-team", email="mia@example.com", role="builder",
                                     now=LATER + timedelta(days=1)) is None, "an expired invitation is not changed"
        with pytest.raises(ValueError):
            async with units(Scope.system("c-role")) as uow:
                await am.set_role(uow, client_id="c-role", account="u-team", email="mia@example.com", role="admin", now=NOW)
        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT email, role, revision FROM account_members WHERE client_id = 'c-role' "
                                            "ORDER BY email"))).all()
        assert [tuple(r) for r in rows] == [("bob@example.com", "member", 4), ("mia@example.com", "member", 3)], \
            "the refused writes changed nothing"

    state_db.run(scenario)


def test_a_membership_built_without_a_role_is_a_member():
    """Old code builds `Membership` without the field: the default keeps it a member."""
    from agentogami.kernel.policy.account_members import ROLES, Membership
    row = Membership(client_id="c1", account="u-a", email="mia@example.com", member="u-b", invited_by="u-a", invited_at=NOW,
                     expires_at=LATER, accepted_at=NOW, removed_at=None, removed_by=None, revision=1)
    assert row.role == "member" and ROLES == ("member", "builder")
