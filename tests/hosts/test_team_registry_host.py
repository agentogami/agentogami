"""slice 2 on the real host and Postgres: the start-up read of `account_members` and the drift guard (the review's finding 1). The API's authenticator and the kernel's authority read the SAME registry, so for every key the two answer the
same, with the switch on and off; with `AGENTOGAMI_TEAM_INVITES` unset the rows are not read at all and the person is their own
account again (rollback fails closed).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from test_admin_people import people_client, run, served
from test_api import api_db, no_network  # noqa: F401 (fixtures)

from agentogami.contracts import Scope
from agentogami.hosts.identity_registry import TEAM_INVITES_VAR, invite_account
from agentogami.kernel.policy import account_members, google_invites

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
PAT, MIA = "pat@example.com", "mia@example.com"   # PAT owns an account of their own; MIA was invited into it (and has one too)


async def seed(api) -> None:
    async with api.host.units(Scope.system("t1")) as uow:
        for email in (PAT, MIA):
            await google_invites.add_invite(uow, client_id="t1", email=email, account=invite_account(email), admin=False,
                                            invited_by="boss", invited_at=NOW)
        await account_members.invite(uow, client_id="t1", account=invite_account(PAT), email=MIA, member=invite_account(MIA),
                                     invited_by=invite_account(PAT), now=NOW)
    async with api.host.units(Scope.system("t1")) as uow:
        assert await account_members.accept(uow, client_id="t1", account=invite_account(PAT), email=MIA, now=NOW + timedelta(hours=1))


def views(api, keys):
    async def both():
        cid = api.kernel.host.settings.client_id
        authority = api.kernel.composer._authority
        assert api.authenticator.registry is api.kernel.identity and authority.registry is api.kernel.identity
        return {who: (await api.authenticator.current(cid, *who), await authority.current(cid, *who)) for who in keys}
    return both()


@pytest.mark.parametrize("switch", ["1", None])
def test_the_api_and_the_kernels_authority_agree_for_every_key_with_the_switch_on_and_off(api_db, tmp_path_factory, monkeypatch, switch):
    if switch is None:
        monkeypatch.delenv(TEAM_INVITES_VAR, raising=False)
    else:
        monkeypatch.setenv(TEAM_INVITES_VAR, switch)
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team, you = invite_account(PAT), invite_account(MIA)
    keys = [(team, you), (you, you), (team, team), ("t1", "rita"), ("boss", "boss"), ("t1", you)]

    async def scenario():
        async with served(api_db, tmp, root) as api:
            async with api.host.engine.begin() as conn:
                from sqlalchemy import text
                await conn.execute(text("DELETE FROM account_members"))
            await seed(api)
        async with served(api_db, tmp, root, clean=False) as api:
            seen = await views(api, keys)
            reg = api.kernel.identity
            return seen, reg.team_enabled, (reg.member(MIA).role, reg.member(MIA).team)

    seen, enabled, (role, member_of) = run(root, scenario())
    for who, (api_view, kernel_view) in seen.items():
        assert api_view == kernel_view, who   # the drift guard: the two readers never disagree
    assert seen[(team, team)][0] is not None and seen[("t1", "rita")][0] is not None and seen[("t1", you)][0] is None
    if switch == "1":
        assert enabled and (role, member_of) == ("member", team)
        member = seen[(team, you)][0]
        assert member is not None and member.principal.scopes == frozenset() and member.client_staff is False
        assert seen[(you, you)] == (None, None), "the member's own principal is off the list while a member"
    else:
        assert not enabled and (role, member_of) == ("owner", None), "unset: no membership is read, the person is their own account"
        assert seen[(team, you)] == (None, None) and seen[(you, you)][0] is not None
