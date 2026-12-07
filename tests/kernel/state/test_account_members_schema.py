"""migration 0065: `account_members`, the people invited into one account, and its one writer
(`kernel/policy/account_members.py`).

Forward-only, one head, an expand step (a new table nothing older reads, no backfill). The table enforces what the registry and the
routes rely on: a row of a real account (never the client-wide tenant), a member id that is not the account itself (nobody invites
themselves), a plain lowercase ASCII email, a removal that names who removed and when, and ONE live accepted membership per email
per client (a partial unique index: one account at a time, so two Joins at once give one membership).

The writer's rules are attacked here on real Postgres: the cap of 10 people (members plus pending invitations) and 20 invitations a
day hold, an invitation again renews the same row, an expired or removed invitation cannot be accepted, a person who is a member
elsewhere is refused, and a Join of the same invitation twice is one membership.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(days=14)
INSERT = text("INSERT INTO account_members (client_id, tenant_id, email, member, invited_by, invited_at, expires_at, accepted_at, "
              "removed_at, removed_by) VALUES (:c, :t, :e, :m, 'u-owner', :now, :later, :acc, :rem, :by)")


def row(**more):
    return {"c": "c1", "t": "u-0000000000000001", "e": "mia@example.com", "m": "u-1111111111111111", "now": NOW, "later": LATER,
            "acc": None, "rem": None, "by": None, **more}


def test_the_revision_is_the_one_head_forward_only_and_policy_writes_it():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0065")
    assert scripts.get_heads() == ["0065"] and revision.down_revision == "0064"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert WRITERS["account_members"] == "policy"


@pytest.mark.postgres
def test_the_table_arrives_on_top_of_0064_and_refuses_what_the_writer_never_writes(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0064")
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT to_regclass('account_members')"))).scalar_one() is None
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0065"

            async def refuses(**more):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(INSERT, row(**more))
                except IntegrityError:
                    return True
                return False

            assert await refuses() is False, "a pending invitation"
            assert await refuses(), "the same email twice in one account"
            assert await refuses(t="*", e="a1@example.com"), "never the client-wide tenant"
            assert await refuses(t="", e="a2@example.com"), "an account is not empty"
            assert await refuses(e="self@example.com", m="u-0000000000000001"), "nobody invites themselves: member = account"
            assert await refuses(e="Upper@example.com"), "an email is stored lowercase"
            assert await refuses(e="café@example.com"), "an email is ASCII"
            assert await refuses(e=""), "an email is not empty"
            assert await refuses(e="a3@example.com", m=""), "a member id is not empty"
            assert await refuses(e="a4@example.com", rem=NOW), "a removal names who removed"
            assert await refuses(e="a5@example.com", by="u-owner"), "and when"
            assert await refuses(e="a6@example.com", later=NOW), "an invitation expires after it was made"
            # one account at a time: one live accepted membership per email per client
            assert await refuses(t="u-000000000000000a", e="one@example.com", acc=NOW) is False
            assert await refuses(t="u-000000000000000b", e="one@example.com") is False, "a pending one elsewhere is fine"
            assert await refuses(t="u-000000000000000c", e="one@example.com", acc=NOW), "a second live membership"
            assert await refuses(t="u-000000000000000d", e="one@example.com", acc=NOW, rem=NOW, by="u-x") is False, \
                "a removed membership is not live"
            assert await refuses(c="c2", t="u-000000000000000e", e="one@example.com", acc=NOW) is False, "another client is apart"
            async with engine.connect() as conn:
                [revision] = (await conn.execute(text("SELECT DISTINCT revision FROM account_members"))).one()
            assert revision == 1, "a new row is revision 1"
        finally:
            await engine.dispose()

    run_async(scenario())


# --- the writer ---------------------------------------------------------------------------------------------------------------

def _member(email: str) -> str:
    import hashlib
    return "u-" + hashlib.sha256(email.encode("ascii")).hexdigest()[:16]


@pytest.mark.postgres
def test_an_invitation_is_pending_14_days_and_inviting_again_renews_the_same_row(state_db):
    from agentogami.contracts import Scope
    from agentogami.kernel.policy import account_members as am
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(Scope.system("c-renew")) as uow:
            first = await am.invite(uow, client_id="c-renew", account="u-team", email="mia@example.com",
                                    member=_member("mia@example.com"), invited_by="u-team", now=NOW)
        assert (first.account, first.email, first.member, first.revision) == ("u-team", "mia@example.com", _member("mia@example.com"), 1)
        assert first.expires_at - first.invited_at == timedelta(days=14) and first.pending(NOW) and not first.pending(LATER)
        async with units(Scope.system("c-renew")) as uow:
            again = await am.invite(uow, client_id="c-renew", account="u-team", email="mia@example.com",
                                    member=_member("mia@example.com"), invited_by="u-team", now=NOW + timedelta(days=20))
            assert await am.invitations_for(uow, client_id="c-renew", email="mia@example.com", now=NOW + timedelta(days=20)) == [again]
        assert again.revision == 2 and again.expires_at == NOW + timedelta(days=34), "an expired invitation renewed, not a second row"
        async with units(Scope.system("c-renew")) as uow:
            joined = await am.accept(uow, client_id="c-renew", account="u-team", email="mia@example.com", now=NOW + timedelta(days=21))
            assert joined is not None and joined.accepted and joined.revision == 3
            with pytest.raises(am.MembershipRefused) as live:
                await am.invite(uow, client_id="c-renew", account="u-team", email="mia@example.com",
                                member=_member("mia@example.com"), invited_by="u-team", now=NOW + timedelta(days=22))
        assert live.value.code == "member", "a live member is not invited again"
        async with units(Scope.system("c-renew")) as uow:
            gone = await am.remove(uow, client_id="c-renew", account="u-team", email="mia@example.com", by="u-team",
                                   now=NOW + timedelta(days=23))
            assert gone is not None and gone.removed_by == "u-team" and not gone.accepted
            assert await am.list_memberships(uow, "c-renew") == []
            assert await am.accept(uow, client_id="c-renew", account="u-team", email="mia@example.com", now=NOW + timedelta(days=23)) is None, \
                "a removed membership cannot be joined again: it needs a new invitation"
            renewed = await am.invite(uow, client_id="c-renew", account="u-team", email="mia@example.com",
                                      member=_member("mia@example.com"), invited_by="u-team", now=NOW + timedelta(days=24))
        assert (renewed.accepted_at, renewed.removed_at, renewed.removed_by, renewed.revision) == (None, None, None, 5)

    state_db.run(scenario)


@pytest.mark.postgres
def test_an_expired_or_cancelled_invitation_is_never_accepted(state_db):
    from agentogami.contracts import Scope
    from agentogami.kernel.policy import account_members as am
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(Scope.system("c-exp")) as uow:
            await am.invite(uow, client_id="c-exp", account="u-team", email="old@example.com", member=_member("old@example.com"),
                            invited_by="u-team", now=NOW)
            await am.invite(uow, client_id="c-exp", account="u-team", email="cut@example.com", member=_member("cut@example.com"),
                            invited_by="u-team", now=NOW)
            assert await am.remove(uow, client_id="c-exp", account="u-team", email="cut@example.com", by="u-team", now=NOW) is not None
        async with units(Scope.system("c-exp")) as uow:
            assert await am.accept(uow, client_id="c-exp", account="u-team", email="old@example.com", now=LATER) is None
            assert await am.accept(uow, client_id="c-exp", account="u-team", email="cut@example.com", now=NOW) is None
            assert await am.accept(uow, client_id="c-exp", account="u-other", email="old@example.com", now=NOW) is None, \
                "another account's invitation is not this one"
            assert await am.accept(uow, client_id="c-other", account="u-team", email="old@example.com", now=NOW) is None, \
                "another client's row is not this client's"
            assert await am.invitations_for(uow, client_id="c-exp", email="old@example.com", now=LATER) == []
            assert await am.list_memberships(uow, "c-exp") == []

    state_db.run(scenario)


@pytest.mark.postgres
def test_ten_people_and_twenty_invitations_a_day_hold_and_a_refusal_writes_nothing(state_db):
    from agentogami.contracts import Scope
    from agentogami.kernel.policy import account_members as am
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    async def count(engine, client):
        async with engine.connect() as conn:
            return (await conn.execute(text("SELECT count(*) FROM account_members WHERE client_id = :c"), {"c": client})).scalar_one()

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)

        async def invite(client, n, at, account="u-team"):
            email = f"p{n}@example.com"
            async with units(Scope.system(client)) as uow:
                return await am.invite(uow, client_id=client, account=account, email=email, member=_member(email), invited_by=account, now=at)

        for n in range(10):
            await invite("c-cap", n, NOW)
        async with units(Scope.system("c-cap")) as uow:
            assert await am.accept(uow, client_id="c-cap", account="u-team", email="p0@example.com", now=NOW) is not None
        with pytest.raises(am.MembershipRefused) as full:
            await invite("c-cap", 10, NOW)
        assert full.value.code == "cap" and await count(engine, "c-cap") == 10, "members plus pending: the eleventh is refused"
        renewed = await invite("c-cap", 3, NOW + timedelta(hours=1))
        assert renewed.revision == 2, "renewing a pending person does not take a new seat"
        later = NOW + timedelta(days=15)   # the nine pending ones expired: their seats are free, the member's is not
        for n in range(10, 19):
            await invite("c-cap", n, later)
        with pytest.raises(am.MembershipRefused) as still:
            await invite("c-cap", 19, later)
        assert still.value.code == "cap"
        async with units(Scope.system("c-cap")) as uow:
            await am.remove(uow, client_id="c-cap", account="u-team", email="p10@example.com", by="u-team", now=later)
        await invite("c-cap", 19, later)   # a cancelled invitation frees its seat

        for n in range(15):   # the day limit, in another client; each cancelled at once so the cap does not meet it first
            await invite("c-day2", n, NOW + timedelta(minutes=n))
            async with units(Scope.system("c-day2")) as uow:
                await am.remove(uow, client_id="c-day2", account="u-team", email=f"p{n}@example.com", by="x", now=NOW + timedelta(minutes=n))
        for n in range(15, 20):
            await invite("c-day2", n, NOW + timedelta(hours=1))
        before = await count(engine, "c-day2")
        with pytest.raises(am.MembershipRefused) as day:
            await invite("c-day2", 20, NOW + timedelta(hours=2))
        assert day.value.code == "day_limit" and await count(engine, "c-day2") == before
        await invite("c-day2", 0, NOW + timedelta(hours=3))   # inviting one already counted address again is not a new one
        await invite("c-day2", 21, NOW + timedelta(hours=25))   # a day later the window has room again

    state_db.run(scenario)


@pytest.mark.postgres
def test_one_account_at_a_time_and_two_joins_at_once_give_one_membership(state_db):
    from agentogami.contracts import Scope
    from agentogami.kernel.policy import account_members as am
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    email = "ann@example.com"

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        for account in ("u-a", "u-b"):
            async with units(Scope.system("c-one")) as uow:
                await am.invite(uow, client_id="c-one", account=account, email=email, member=_member(email), invited_by=account, now=NOW)

        async def join(account):
            async with units(Scope.system("c-one")) as uow:
                try:
                    return await am.accept(uow, client_id="c-one", account=account, email=email, now=NOW)
                except am.MembershipRefused as refused:
                    return refused.code

        results = await asyncio.gather(join("u-a"), join("u-b"))
        won = [r for r in results if isinstance(r, am.Membership)]
        assert len(won) == 1 and "elsewhere" in results, results
        async with units(Scope.system("c-one")) as uow:
            assert [m.account for m in await am.list_memberships(uow, "c-one")] == [won[0].account]
            again = await am.accept(uow, client_id="c-one", account=won[0].account, email=email, now=NOW)
        assert again == won[0], "the same Join twice is the same membership, unchanged"
        loser = "u-b" if won[0].account == "u-a" else "u-a"
        async with units(Scope.system("c-one")) as uow:
            await am.remove(uow, client_id="c-one", account=won[0].account, email=email, by=email, now=NOW)   # the member leaves
        async with units(Scope.system("c-one")) as uow:
            moved = await am.accept(uow, client_id="c-one", account=loser, email=email, now=NOW)
        assert moved is not None and moved.account == loser, "after leaving, the other invitation can be joined"

    state_db.run(scenario)


@pytest.mark.postgres
def test_inviting_again_never_undoes_a_join_that_commits_while_it_waits(state_db):
    """Review of #288, finding 1 (the reviewer's probe): the owner's renewal read the row as pending, then waited on the row lock of a
    Join that committed; the renewal must not reset that membership to pending (the person would hold no row while the registry holds
    them). It is refused as `member`, and the row stays accepted."""
    from agentogami.contracts import Scope
    from agentogami.kernel.policy import account_members as am
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(Scope.system("c-race")) as uow:
            await am.invite(uow, client_id="c-race", account="u-team", email="mia@example.com", member=_member("mia@example.com"),
                            invited_by="u-team", now=NOW)
        accepted, release = asyncio.Event(), asyncio.Event()

        async def join():
            async with units(Scope.system("c-race")) as uow:
                row = await am.accept(uow, client_id="c-race", account="u-team", email="mia@example.com", now=NOW + timedelta(minutes=1))
                accepted.set()
                await release.wait()   # commit only after the renewal has read the row as pending
            return row

        async def renew():
            await accepted.wait()
            async with units(Scope.system("c-race")) as uow:
                task = asyncio.ensure_future(am.invite(uow, client_id="c-race", account="u-team", email="mia@example.com",
                                                       member=_member("mia@example.com"), invited_by="u-team",
                                                       now=NOW + timedelta(minutes=2)))
                await asyncio.sleep(0.5)   # its read saw "pending"; its write now waits on the Join's row lock
                release.set()
                try:
                    return await task
                except am.MembershipRefused as refused:
                    return refused.code

        joined, renewed = await asyncio.gather(join(), renew())
        async with engine.connect() as conn:
            final = (await conn.execute(text("SELECT accepted_at IS NOT NULL, removed_at IS NOT NULL FROM account_members "
                                             "WHERE client_id = 'c-race'"))).all()
        assert joined is not None and joined.accepted
        assert renewed == "member", renewed
        assert final == [(True, False)], "the membership the Join committed stands"

    state_db.run(scenario)
