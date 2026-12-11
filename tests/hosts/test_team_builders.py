"""Team builders through the team routes, the sign-in hook and the admin's People page, on the real host and Postgres.

The owner invites a person as a builder or a member, changes the role later, and removes them; a builder joins by signing in or by a
click, sees the builder's view of the team and leaves. Each guard is tested by its attack, with the rows checked where a refusal
must write nothing:
- a role other than member or builder in a body is 422 and writes nothing; only the owner changes a role (a builder is 403
  `owner_only` at the gate, a member 403 `member`, a token 404);
- an account whose owners sign in as more than one principal has no builders (409, no row);
- a builder changed to member loses their session at once and is a member (403 `member`) when they sign in again;
- a removed builder is out at their next request and does not come back with the old cookie or by signing in;
- the admin removing a builder on People ends their membership (also after a restart), and the admin flag cannot be set on a builder;
- a role change and a removal of the same person at once leave the registry equal to the rows;
- a pending builder invitation grants nothing.
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from test_admin_people import BOSS, RITA, people_client, run, served
from test_api import OPS, api_db, no_network  # noqa: F401 (fixtures)
from test_team_routes import LEO, MIA, PAT, SAFE, fresh, ref, sign_in

from agentogami.contracts import Scope
from agentogami.hosts.identity_registry import TEAM_INVITES_VAR, invite_account, person_id
from agentogami.kernel.policy import account_members

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]


@pytest.fixture
def team_on(monkeypatch):
    monkeypatch.setenv(TEAM_INVITES_VAR, "1")


async def rows(api) -> dict[str, tuple]:
    async with api.host.engine.connect() as conn:
        return {r[0]: tuple(r[1:]) for r in await conn.execute(text(
            "SELECT email, role, accepted_at IS NOT NULL, removed_at IS NOT NULL, revision FROM account_members ORDER BY email"))}


async def invite(owner, email: str, role: str | None = "builder"):
    return await owner.post("/api/account/team/invites", headers=SAFE,
                            json={"email": email, "request_id": "r1", **({} if role is None else {"role": role})})


def test_a_builder_invited_joins_by_signing_in_sees_the_builders_view_and_leaves(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            made = await invite(pat, MIA)
            assert made.status_code == 201 and made.json()["role"] == "builder", made.text
            assert (await invite(pat, LEO, None)).json()["role"] == "member", "the default role is member"
            pending = api.kernel.identity.member(MIA)
            mia, done = await sign_in(api, MIA)
            assert pending is None and done.headers["location"] == "/", "signing in counts as joining"
            session = (await mia.get("/api/auth/session")).json()
            view = (await mia.get("/api/account/team")).json()
            owner_view = (await pat.get("/api/account/team")).json()
            ws = (await pat.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            seen = [w["workspace_id"] for w in (await mia.get("/api/workspaces")).json()["workspaces"]]
            left = await mia.post("/api/account/team/leave", headers=SAFE)
            after = await mia.get("/api/workspaces")
            return session, view, owner_view, ws, seen, left.status_code, after.status_code, await rows(api)

    session, view, owner_view, ws, seen, left, after, found = run(root, scenario())
    assert (session["role"], session["team_owner_email"]) == ("builder", PAT)
    assert (view["role"], view["owner_email"], view["can_invite"], view["you"]["role"]) == ("builder", PAT, False, "builder")
    assert {p["email"]: p["role"] for p in view["people"]} == {MIA: "builder", LEO: "member"}, "a read-only list of the team"
    assert "limits" not in view and "roles" not in view
    assert owner_view["role"] == "owner" and {p["email"]: p["role"] for p in owner_view["people"]} == {MIA: "builder", LEO: "member"}
    assert owner_view["roles"] == ["member", "builder"]
    assert ws in seen, "the builder sees the owner's workspaces"
    assert left == 204 and after == 401, "leaving ends the team session; a newcomer has no account of their own to come back to"
    assert found[MIA][:3] == ("builder", True, True)


def test_a_click_join_answers_the_rows_role_and_a_pending_builder_invitation_grants_nothing(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat, leo = await api.browser(PAT), await api.browser(LEO)
            ws = (await pat.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            await invite(pat, LEO)
            offers = (await leo.get("/api/account/invitations")).json()["invitations"]
            before = [w["workspace_id"] for w in (await leo.get("/api/workspaces")).json()["workspaces"]]
            joined = await leo.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)
            after = [w["workspace_id"] for w in (await leo.get("/api/workspaces")).json()["workspaces"]]
            left = await leo.post("/api/account/team/leave", headers=SAFE)
            own = (await leo.get("/api/auth/session")).json()["role"]
            return offers, before, joined, after, left.status_code, own, ws

    offers, before, joined, after, left, own, ws = run(root, scenario())
    assert [o["role"] for o in offers] == ["builder"], "the invitation says which role it gives"
    assert ws not in before, "attack 8: a pending invitation gives no access to the account"
    assert joined.status_code == 200 and joined.json() == {"role": "builder", "team_owner_email": PAT}
    assert ws in after
    assert left == 204 and own == "owner", "leave as a builder: their own account is back"


def test_a_role_in_a_body_is_member_or_builder_and_only_the_owner_changes_one(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            for bad in ("owner", "admin", "", "Builder", 1, None):
                answer = await pat.post("/api/account/team/invites", headers=SAFE, json={"email": MIA, "request_id": "r", "role": bad})
                assert (answer.status_code, answer.json()["code"]) == (422, "invalid"), (bad, answer.text)
            assert await rows(api) == {}, "attack 9: nothing written"
            await invite(pat, MIA)
            await invite(pat, "zed@example.com", "member")
            mia, _ = await sign_in(api, MIA)
            zed, _ = await sign_in(api, "zed@example.com")
            before = await rows(api)
            path = f"/api/account/team/{person_id(MIA)}"
            as_builder = await mia.patch(path, headers=SAFE, json={"role": "member", "request_id": "r"})
            assert (as_builder.status_code, as_builder.json()["code"]) == (403, "owner_only"), "attack 10: refused at the gate"
            as_token = await api.client.patch(path, headers={**SAFE, **OPS}, json={"role": "member", "request_id": "r"})
            # attack 11: the handler's owner_of refuses a token, with the true reason (a team is people signed in with Google)
            assert (as_token.status_code, as_token.json()["code"]) == (403, "google_signin_needed"), as_token.text
            as_member = await zed.patch(path, headers=SAFE, json={"role": "member", "request_id": "r"})
            assert (as_member.status_code, as_member.json()["code"]) == (403, "member"), "a member: the member gate, as on every owner route"
            for bad in ("owner", "admin", "", None):
                answer = await pat.patch(path, headers=SAFE, json={"role": bad, "request_id": "r"})
                assert answer.status_code == 422, bad
            assert await rows(api) == before, "nothing written"
            assert (await pat.patch(f"/api/account/team/{'0' * 16}", headers=SAFE, json={"role": "member", "request_id": "r"})).status_code == 404

    run(root, scenario())


def test_a_builder_changed_to_member_loses_the_session_and_is_a_member_and_back_again(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            await invite(pat, MIA)
            await invite(pat, "zed@example.com")   # stays pending: its role changes in the row only
            mia, _ = await sign_in(api, MIA)
            assert (await mia.get("/api/workspaces")).status_code == 200
            down = await pat.patch(f"/api/account/team/{person_id(MIA)}", headers=SAFE, json={"role": "member", "request_id": "r"})
            cut = await mia.get("/api/workspaces")
            mia2, _ = await sign_in(api, MIA)
            as_member = await mia2.get("/api/workspaces")
            team_view = (await mia2.get("/api/account/team")).json()["role"]
            up = await pat.patch(f"/api/account/team/{person_id(MIA)}", headers=SAFE, json={"role": "builder", "request_id": "r"})
            kept = await mia2.get("/api/workspaces")
            pending = await pat.patch(f"/api/account/team/{person_id('zed@example.com')}", headers=SAFE,
                                      json={"role": "member", "request_id": "r"})
            return down, cut.status_code, as_member, team_view, up, kept.status_code, pending, await rows(api)

    down, cut, as_member, team_view, up, kept, pending, found = run(root, scenario())
    assert down.status_code == 200 and down.json()["role"] == "member"
    assert cut == 401, "builder to member ends their sessions at once, so no open page keeps the owner's principal"
    assert (as_member.status_code, as_member.json()["code"]) == (403, "member"), "attack 5: signed in again, a member"
    assert team_view == "member"
    assert up.json()["role"] == "builder" and kept == 200, "member to builder: the next request has the builder's access"
    assert pending.status_code == 200 and found["zed@example.com"][:2] == ("member", False)


def test_an_account_whose_owners_are_several_principals_has_no_builders_and_the_deployments_account_no_members(
        api_db, tmp_path_factory, team_on):
    """RITA owns account t1 (the deployment's own client id here) as one of two principals: no builder can act as both, and that
    account never has members."""
    tmp = tmp_path_factory.mktemp("team")
    second = {**RITA, "email": "rita2@example.com", "user": "rita2"}

    def edit(deploy):
        deploy["identity"]["google"]["allow"] = [BOSS, RITA, second]

    root = people_client(tmp, extra=edit)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            rita = await api.browser(RITA["email"])
            builder = await invite(rita, MIA)
            member = await invite(rita, LEO, "member")
            owner_view = (await rita.get("/api/account/team")).json()
            return builder, member, owner_view, await rows(api)

    builder, member, owner_view, found = run(root, scenario())
    assert (builder.status_code, builder.json()["code"]) == (409, "several_owners")
    assert (member.status_code, member.json()["code"]) == (409, "builders_only")
    assert owner_view["roles"] == [] and found == {}, "nothing written"


def test_a_removed_builder_is_out_at_the_next_request_and_never_comes_back_with_the_old_cookie(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            await invite(pat, MIA)
            mia, _ = await sign_in(api, MIA)
            assert (await mia.get("/api/workspaces")).status_code == 200
            gone = await pat.delete(f"/api/account/team/{person_id(MIA)}", headers=SAFE)
            after = await mia.get("/api/workspaces")
            held = api.kernel.identity.member(MIA)
            again = await invite(pat, MIA)
            old_cookie = await mia.get("/api/workspaces")
            return gone.status_code, after.status_code, held, again.status_code, old_cookie.status_code

    gone, after, held, again, old_cookie = run(root, scenario())
    assert (gone, after, held) == (204, 401, None), "attack 4"
    assert again == 201 and old_cookie == 401, "invited again: the old cookie does not come back"


def test_the_admin_removing_a_builder_ends_the_membership_for_good_and_cannot_make_a_builder_an_admin(
        api_db, tmp_path_factory, team_on):
    """Validation H3: People handled every non-member as an owner, ended the builder's OWN account's team, and the next snapshot
    rebuilt them as a builder."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            await invite(pat, LEO)   # LEO has a panel row of their own
            leo = await api.browser(LEO)
            assert (await leo.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)).status_code == 200
            listed = {p["email"]: p for p in (await api.client.get("/api/admin/people", headers=OPS)).json()["people"]}
            flag = await api.client.patch(f"/api/admin/people/{person_id(LEO)}", headers=OPS, json={"admin": True})
            gone = await api.client.delete(f"/api/admin/people/{person_id(LEO)}", headers=OPS)
            after = await leo.get("/api/workspaces")
            held = api.kernel.identity.member(LEO)
            found = await rows(api)
        async with served(api_db, tmp, root, clean=False) as api:   # a restart reads the rows again
            restarted = api.kernel.identity.member(LEO)
        return listed, flag, gone.status_code, after.status_code, held, found, restarted

    listed, flag, gone, after, held, found, restarted = run(root, scenario())
    assert (listed[LEO]["role"], listed[LEO]["team"]) == ("builder", team)
    assert (flag.status_code, flag.json()["code"]) == (409, "team_member"), "the admin flag would silently end the membership"
    assert (gone, after, held) == (204, 401, None)
    assert found[LEO][1:3] == (True, True), "the membership row ended"
    assert restarted is None, "and the builder does not come back after a restart"


def test_a_role_change_and_a_removal_at_once_leave_the_registry_equal_to_the_rows(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            await invite(pat, MIA)
            await sign_in(api, MIA)
            path = f"/api/account/team/{person_id(MIA)}"
            await asyncio.gather(pat.patch(path, headers=SAFE, json={"role": "member", "request_id": "r"}),
                                 pat.delete(path, headers=SAFE))
            async with api.host.units(Scope.system("t1")) as uow:
                live = {m.email: m.role for m in await account_members.list_memberships(uow, "t1")}
            held = {m.email: m.role for m in api.kernel.identity.team_members(team)}
            return live, held

    live, held = run(root, scenario())
    assert live == held == {}, "attack 12"
