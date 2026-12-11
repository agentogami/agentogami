"""slice 4: the team routes and the sign-in hook on the real host and Postgres (`hosts/team_routes.py`).

The plan's attack cases (B3) for these routes, each with the rows checked where a refusal must write nothing:
- a newcomer with an invitation joins by signing in; a person with an account of their own joins by a click and leaves;
- a removed member's next request is a 401 (their session ended), the registry no longer knows them, signing in again is refused,
  and the old invitation cannot be joined; leaving and joining again needs a new invitation;
- another account: a forged `account_ref` and another address's invitation are 404; another owner neither sees nor removes this
  account's people;
- the owner's routes refuse a member (403 member), a token (403 google_signin_needed: a team is people signed in with Google) and an address that is the owner's own, a file person's or not
  plain; the cap holds;
- switched off, every route is 404 and an invited newcomer is refused at sign-in as before;
- joining is refused while the person's own agent is live, and the team's live agents are listed for its members.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import text
from test_admin_people import GOOGLE_ID, ORIGIN, people_client, run, served
from test_api import OPS, api_db, no_network  # noqa: F401 (fixtures)
from test_google_signin import CODE

from agentogami.contracts import Scope
from agentogami.hosts.identity_registry import TEAM_INVITES_VAR, invite_account, person_id
from agentogami.kernel.policy import google_invites

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
PAT, LEO, QUIN, MIA = "pat@example.com", "leo@example.com", "quin@example.com", "mia@example.com"
SAFE = {"Origin": ORIGIN}


def ref(account: str) -> str:
    return hashlib.sha256(f"team:{account}".encode()).hexdigest()[:16]


async def fresh(api_db, tmp, root, panel=(PAT, LEO, QUIN)):
    """A clean schema with `panel` as panel people (each their own account), then the host opened on it (the start-up read)."""
    async with served(api_db, tmp, root) as api:
        async with api.host.engine.begin() as conn:
            await conn.execute(text("DELETE FROM account_members"))
        async with api.host.units(Scope.system("t1")) as uow:
            for email in panel:
                await google_invites.add_invite(uow, client_id="t1", email=email, account=invite_account(email), admin=False,
                                                invited_by="boss", invited_at=NOW)
    return served(api_db, tmp, root, clean=False)


async def sign_in(api, email: str) -> tuple[httpx.AsyncClient, httpx.Response]:
    """A new browser through the host's own `/start` and `/callback`; the callback's answer, whatever it was."""
    import time
    browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=ORIGIN)
    started = await browser.get("/api/auth/google/start", params={"return_to": "/"})
    query = {k: v[0] for k, v in parse_qs(urlparse(started.headers["location"]).query).items()}
    now = time.time()
    api.google.claims = {"iss": "https://accounts.google.com", "aud": GOOGLE_ID, "exp": now + 300,
                         "iat": now - 5, "nonce": query["nonce"], "sub": "sub-" + email, "email": email, "email_verified": True,
                         "name": "Some Person"}
    return browser, await browser.get("/api/auth/google/callback", params={"code": CODE, "state": query["state"]})


async def rows(api) -> list[tuple]:
    async with api.host.engine.connect() as conn:
        return [tuple(r) for r in await conn.execute(text(
            "SELECT tenant_id, email, accepted_at IS NOT NULL, removed_at IS NOT NULL, removed_by FROM account_members ORDER BY email"))]


@pytest.fixture
def team_on(monkeypatch):
    monkeypatch.setenv(TEAM_INVITES_VAR, "1")


def test_a_newcomer_joins_by_signing_in_and_a_removed_member_is_out_at_the_next_request(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            made = await pat.post("/api/account/team/invites", headers=SAFE, json={"email": "Mia@Example.com", "request_id": "r1"})
            assert made.status_code == 201, made.text
            assert (made.json()["email"], made.json()["state"]) == (MIA, "pending"), "stored lowercase"
            listed = (await pat.get("/api/account/team")).json()
            assert listed["role"] == "owner" and [p["email"] for p in listed["people"]] == [MIA]
            mia, done = await sign_in(api, MIA)
            assert done.status_code == 302 and done.headers["location"] == "/", "signing in counts as joining"
            mine = (await mia.get("/api/account/team")).json()
            assert (mine["role"], mine["owner_email"], mine["you"]["state"]) == ("member", PAT, "member")
            assert (await mia.get("/api/workspaces")).status_code == 403, "a member builds nothing"
            assert (await mia.get("/api/team/agents")).json() == {"agents": []}
            for path, body in (("/api/account/team/invites", {"email": "x@example.com", "request_id": "r2"}),):
                refused = await mia.post(path, headers=SAFE, json=body)
                assert refused.status_code == 403 and refused.json()["code"] == "member", "a member invites nobody"
            assert (await mia.delete(f"/api/account/team/{person_id(PAT)}", headers=SAFE)).status_code == 403
            gone = await pat.delete(f"/api/account/team/{person_id(MIA)}", headers=SAFE)
            assert gone.status_code == 204
            assert (await mia.get("/api/account/team")).status_code == 401, "the session ended"
            assert api.kernel.identity.current("t1", team, invite_account(MIA)) is None
            assert await api.kernel.composer._authority.current("t1", team, invite_account(MIA)) is None
            _, again = await sign_in(api, MIA)
            assert again.headers["location"] == "/?signin_error=not_invited", "the old invitation is not joined again"
            assert await rows(api) == [(team, MIA, True, True, "u-" + hashlib.sha256(PAT.encode()).hexdigest()[:16])]

    run(root, scenario())


def test_a_person_with_their_own_account_joins_by_a_click_and_leaves(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            assert (await pat.post("/api/account/team/invites", headers=SAFE, json={"email": LEO, "request_id": "r1"})).status_code == 201
            leo = await api.browser(LEO)
            assert (await leo.get("/api/workspaces")).status_code == 200, "on the list already: signing in joins nothing"
            offers = (await leo.get("/api/account/invitations")).json()["invitations"]
            assert [(o["account_ref"], o["owner_email"]) for o in offers] == [(ref(team), PAT)]
            assert (await leo.post(f"/api/account/invitations/{ref('u-forged')}/join", headers=SAFE)).status_code == 404
            assert (await leo.post(f"/api/account/invitations/{ref(team)}/join")).status_code in (401, 403), "a write needs our Origin"
            joined = await leo.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)
            assert joined.status_code == 200 and joined.json() == {"role": "member", "team_owner_email": PAT}
            assert (await leo.get("/api/workspaces")).status_code == 403
            assert api.kernel.identity.current("t1", invite_account(LEO), invite_account(LEO)) is None, "own principal off the list"
            assert (await leo.post("/api/account/team/leave", headers=SAFE)).status_code == 204
            assert (await leo.get("/api/workspaces")).status_code == 200, "their own account is back at once"
            assert (await leo.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)).status_code == 404, \
                "joining again needs a new invitation"
            assert [r[:4] for r in await rows(api)] == [(team, LEO, True, True)]

    run(root, scenario())


def test_the_owners_routes_refuse_everyone_else_and_what_cannot_be_invited(api_db, tmp_path_factory, team_on):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat, quin = await api.browser(PAT), await api.browser(QUIN)
            refused = {}
            for name, email in (("self", PAT), ("odd", "café@example.com"), ("two", "a@b@c.com")):
                answer = await pat.post("/api/account/team/invites", headers=SAFE, json={"email": email, "request_id": "r"})
                refused[name] = (answer.status_code, answer.json()["code"])
            assert refused == {"self": (409, "self"), "odd": (422, "invalid"), "two": (422, "invalid")}
            # a token (a served agent's staff, a script) is nobody's team owner, and is told the true reason: a team is people signed in
            # with Google (production free-plan pass: it read "no such invitation or person", and the page "your sign-in expired")
            token = await api.client.post("/api/account/team/invites", headers={**OPS, **SAFE}, json={"email": MIA, "request_id": "r"})
            assert (token.status_code, token.json()["code"]) == (403, "google_signin_needed")
            assert "Google" in token.json()["detail"] and "invitation" not in token.json()["detail"]
            for method, path in (("GET", "/api/account/team"), ("GET", "/api/account/invitations"), ("GET", "/api/team/agents"),
                                 ("POST", "/api/account/team/leave"), ("DELETE", f"/api/account/team/{person_id(MIA)}"),
                                 ("POST", f"/api/account/invitations/{ref(team)}/join")):
                answer = await api.client.request(method, path, headers={**OPS, **SAFE}, json={})
                assert (answer.status_code, answer.json()["code"]) == (403, "google_signin_needed"), path
            assert await rows(api) == []
            for n in range(10):
                assert (await pat.post("/api/account/team/invites", headers=SAFE,
                                       json={"email": f"p{n}@example.com", "request_id": f"r{n}"})).status_code == 201
            full = await pat.post("/api/account/team/invites", headers=SAFE, json={"email": "p10@example.com", "request_id": "r10"})
            assert (full.status_code, full.json()["code"]) == (409, "cap")
            # another account's owner neither sees nor touches this team; another address's invitation is not theirs to join
            assert (await quin.get("/api/account/team")).json()["people"] == []
            assert (await quin.delete(f"/api/account/team/{person_id('p0@example.com')}", headers=SAFE)).status_code == 404
            assert (await quin.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)).status_code == 404
            assert len(await rows(api)) == 10

    run(root, scenario())


def test_switched_off_every_route_is_404_and_an_invited_newcomer_is_refused_as_before(api_db, tmp_path_factory, monkeypatch):
    monkeypatch.setenv(TEAM_INVITES_VAR, "1")
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            assert (await pat.post("/api/account/team/invites", headers=SAFE, json={"email": MIA, "request_id": "r"})).status_code == 201
        monkeypatch.delenv(TEAM_INVITES_VAR)
        async with served(api_db, tmp, root, clean=False) as api:
            pat = await api.browser(PAT)
            for method, path in (("GET", "/api/account/team"), ("POST", "/api/account/team/invites"), ("GET", "/api/team/agents"),
                                 ("GET", "/api/account/invitations")):
                assert (await pat.request(method, path, headers=SAFE, json={})).status_code == 404, path
            _, refused = await sign_in(api, MIA)
            assert refused.headers["location"] == "/?signin_error=not_invited"

    run(root, scenario())


def test_a_live_agent_of_ones_own_stops_a_join_and_the_teams_live_agents_are_listed_for_its_members(
        api_db, tmp_path_factory, team_on, monkeypatch):
    from developer_harness import serve_state, write_state
    tmp = tmp_path_factory.mktemp("team")
    spool = tmp / "spool"
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(spool))
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat, leo = await api.browser(PAT), await api.browser(LEO)
            own = (await leo.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            write_state(spool, serve_state(own, audience="internal"))
            shared = (await pat.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            write_state(spool, serve_state(shared, audience="internal"))
            customer = (await pat.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            write_state(spool, serve_state(customer, audience="customer"))
            assert (await pat.post("/api/account/team/invites", headers=SAFE, json={"email": LEO, "request_id": "r"})).status_code == 201
            busy = await leo.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)
            assert (busy.status_code, busy.json()["code"]) == (409, "live_agents")
            assert [r[2] for r in await rows(api)] == [False], "nothing joined"
            write_state(spool, serve_state(own, audience="internal", kind="stop", serving=False))
            assert (await leo.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)).status_code == 200
            listed = (await leo.get("/api/team/agents")).json()["agents"]
            assert [a["workspace_id"] for a in listed] == [shared], "the team's internal agents only, never a customer agent"
            assert [a["workspace_id"] for a in (await pat.get("/api/team/agents")).json()["agents"]] == [shared]

    run(root, scenario())


def test_the_session_says_who_is_a_member_and_whose_team_it_is(api_db, tmp_path_factory, monkeypatch):
    """Studio reads its shell from GET /api/auth/session: `team` (the switch), `role` and, for a member, `team_owner_email`."""
    monkeypatch.setenv(TEAM_INVITES_VAR, "1")
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            await pat.post("/api/account/team/invites", headers=SAFE, json={"email": MIA, "request_id": "r"})
            mia, _ = await sign_in(api, MIA)
            owner, member = (await pat.get("/api/auth/session")).json(), (await mia.get("/api/auth/session")).json()
            stranger = (await httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=ORIGIN).get("/api/auth/session")).json()
        monkeypatch.delenv(TEAM_INVITES_VAR)
        async with served(api_db, tmp, root, clean=False) as api:
            off = (await (await api.browser(PAT)).get("/api/auth/session")).json()
        return owner, member, stranger, off

    owner, member, stranger, off = run(root, scenario())
    assert {k: owner[k] for k in ("team", "role", "team_owner_email")} == {"team": True, "role": "owner", "team_owner_email": None}
    assert {k: member[k] for k in ("team", "role", "team_owner_email", "email")} == {
        "team": True, "role": "member", "team_owner_email": PAT, "email": MIA}
    assert (stranger["signed_in"], stranger["role"], stranger["team"]) == (False, None, True)
    assert (off["team"], off["role"]) == (False, "owner"), "switched off, everyone is their own account"


def test_the_admin_removing_an_owner_ends_the_team_and_a_member_is_listed_and_removable(api_db, tmp_path_factory, team_on):
    """B3: an owner the admin removes takes every member with them (their sessions end, their rows are removed, and inviting the owner
    back does not bring them back); a member who has no account of their own is listed read-only on People and can be removed there."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            for email in (MIA, "zed@example.com", LEO):
                assert (await pat.post("/api/account/team/invites", headers=SAFE, json={"email": email, "request_id": "r"})).status_code == 201
            mia, _ = await sign_in(api, MIA)
            zed, _ = await sign_in(api, "zed@example.com")
            listed = {p["email"]: p for p in (await api.client.get("/api/admin/people", headers=OPS)).json()["people"]}
            assert (listed[MIA]["source"], listed[MIA]["role"], listed[MIA]["team"]) == ("team", "member", team)
            assert listed[PAT]["role"] == "owner" and listed[PAT]["team"] is None
            gone = await api.client.delete(f"/api/admin/people/{person_id('zed@example.com')}", headers=OPS)
            assert gone.status_code == 204, gone.text
            assert (await zed.get("/api/account/team")).status_code == 401
            assert (await mia.get("/api/account/team")).status_code == 200
            owner_gone = await api.client.delete(f"/api/admin/people/{person_id(PAT)}", headers=OPS)
            assert owner_gone.status_code == 204, owner_gone.text
            assert (await mia.get("/api/account/team")).status_code == 401, "the owner's members are out at their next request"
            assert api.kernel.identity.team_members(team) == []
            assert {r[1]: r[3] for r in await rows(api)} == {MIA: True, "zed@example.com": True, LEO: True}, "every row of the team ends"
            back = await api.client.post("/api/admin/people", headers=OPS, json={"email": PAT, "plan": "trial", "admin": False})
            assert back.status_code == 201
            assert api.kernel.identity.team_members(team) == [], "inviting the owner back brings no member back"
            _, again = await sign_in(api, MIA)
            assert again.headers["location"] == "/?signin_error=not_invited"

    run(root, scenario())


# --- review of #288 -------------------------------------------------------------------------------------------------------------


def test_cancelling_a_row_the_registry_holds_as_a_member_ends_their_access(api_db, tmp_path_factory, team_on):
    """Finding 1 (c), the reviewer's second probe: whatever the row says, a person the registry holds as this account's member is out
    when the owner removes or cancels them (their sessions end), and so are the members of an owner the admin removes."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            assert (await pat.post("/api/account/team/invites", headers=SAFE, json={"email": MIA, "request_id": "r1"})).status_code == 201
            mia, _ = await sign_in(api, MIA)
            assert (await mia.get("/api/team/agents")).status_code == 200
            async with api.host.engine.begin() as conn:   # the end state of the race the reviewer proved: the row reset to pending
                await conn.execute(text("UPDATE account_members SET accepted_at = NULL, revision = revision + 1"))
            cancelled = await pat.delete(f"/api/account/team/{person_id(MIA)}", headers=SAFE)
            return cancelled.status_code, (await mia.get("/api/team/agents")).status_code, api.kernel.identity.member(MIA)

    cancelled, after, member = run(root, scenario())
    assert (cancelled, after, member) == (204, 401, None)


def test_a_join_the_registry_refuses_after_the_commit_leaves_no_accepted_row_and_answers_409(api_db, tmp_path_factory, team_on, monkeypatch):
    """Finding 1 (d): when the registry refuses a membership the database already accepted (its view changed between the check and the
    commit), the row is removed again and the person is told plainly; nothing is stuck as accepted, nothing answers 500."""
    from agentogami.hosts.identity_registry import IdentityRegistry, RegistryRefused
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    def refused(self, membership):
        raise RegistryRefused("exists")

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat, leo = await api.browser(PAT), await api.browser(LEO)
            for email in (LEO, MIA):
                await pat.post("/api/account/team/invites", headers=SAFE, json={"email": email, "request_id": "r"})
            monkeypatch.setattr(IdentityRegistry, "join", refused)
            joined = await leo.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)
            _, newcomer = await sign_in(api, MIA)
            return joined.status_code, joined.json().get("code"), newcomer.headers["location"], await rows(api)

    status, code, newcomer, found = run(root, scenario())
    assert (status, code) == (409, "not_invitable")
    assert newcomer == "/?signin_error=not_invited", "the hook's refused join signs nobody in"
    assert [(r[1], r[2], r[3]) for r in found] == [(LEO, True, True), (MIA, True, True)], "accepted, then removed again"


def test_the_sign_in_hook_waits_for_the_one_write_lock_the_routes_and_the_admin_hold(api_db, tmp_path_factory, team_on):
    """Finding 1 (b): the sign-in hook, the team routes and the admin's People writes take one lock (the registry's), so a renewal, a
    removal or an admin change cannot interleave with a Join."""
    import asyncio
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            await pat.post("/api/account/team/invites", headers=SAFE, json={"email": MIA, "request_id": "r"})
            lock = api.kernel.identity.writes
            async with lock:
                signing = asyncio.ensure_future(sign_in(api, MIA))
                invite = asyncio.ensure_future(pat.post("/api/account/team/invites", headers=SAFE,
                                                        json={"email": "zed@example.com", "request_id": "r2"}))
                await asyncio.sleep(0.5)
                waiting = (not signing.done(), not invite.done())
            _, done = await signing
            return waiting, done.headers["location"], (await invite).status_code

    waiting, location, invited = run(root, scenario())
    assert waiting == (True, True) and location == "/" and invited == 201


def test_inviting_an_admin_or_a_deploy_file_person_looks_like_any_invitation_and_is_refused_at_join(api_db, tmp_path_factory, team_on):
    """Finding 3: an owner learns nothing about an address from the invite (the same 201 as anyone's); the person is refused at Join."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    team = invite_account(PAT)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            answers = {email: await pat.post("/api/account/team/invites", headers=SAFE, json={"email": email, "request_id": "r"})
                       for email in ("boss@example.com", "rita@example.com", "someone@example.com")}
            boss = await api.browser("boss@example.com")
            offers = (await boss.get("/api/account/invitations")).json()["invitations"]
            joined = await boss.post(f"/api/account/invitations/{ref(team)}/join", headers=SAFE)
            return ({email: (a.status_code, sorted(a.json())) for email, a in answers.items()}, len(offers), joined.status_code,
                    joined.json()["code"], api.kernel.identity.member("boss@example.com").role)

    answers, offers, status, code, role = run(root, scenario())
    assert len(set(map(str, answers.values()))) == 1 and answers["someone@example.com"][0] == 201, answers
    assert (offers, status, code, role) == (1, 409, "not_invitable", "owner")


def test_the_admin_cannot_make_a_member_an_admin_behind_their_membership(api_db, tmp_path_factory, team_on):
    """Finding 4: an admin flag would silently suspend the membership (an admin is never a member), so People refuses it for a member."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat, leo = await api.browser(PAT), await api.browser(LEO)
            await pat.post("/api/account/team/invites", headers=SAFE, json={"email": LEO, "request_id": "r"})
            assert (await leo.post(f"/api/account/invitations/{ref(invite_account(PAT))}/join", headers=SAFE)).status_code == 200
            changed = await api.client.patch(f"/api/admin/people/{person_id(LEO)}", headers=OPS, json={"admin": True})
            return changed.status_code, changed.json()["code"], api.kernel.identity.member(LEO).role

    assert run(root, scenario()) == (409, "team_member", "member")


def test_a_join_waits_until_the_persons_own_schedules_are_stopped(api_db, tmp_path_factory, team_on):
    """Finding 5: while a member, the person's own principal is off the list, so their own schedules and tasks would fail; a Join is
    refused while any of them is active (409 own_work), and the dialog says so."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    own = invite_account(LEO)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat, leo = await api.browser(PAT), await api.browser(LEO)
            await pat.post("/api/account/team/invites", headers=SAFE, json={"email": LEO, "request_id": "r"})
            from sqlalchemy import delete, update
            from agentogami.hosts.trigger_schema import schedules   # the capability's own table (its schema is mapped per test)
            async with api.host.engine.begin() as conn:
                await conn.execute(delete(schedules).where(schedules.c.client_id == "t1"))
                await conn.execute(schedules.insert().values(
                    client_id="t1", tenant_id=own, revision=0, schedule_id="sch-1", subject_id=own, creator={}, trigger_principal={},
                    cadence={}, timezone="UTC", prompt="hello", allowed_tools=[], missed_policy="skip", expires_at="2027-01-01",
                    state="active", creation_key="ck-1", fingerprint="fp"))
            busy = await leo.post(f"/api/account/invitations/{ref(invite_account(PAT))}/join", headers=SAFE)
            async with api.host.engine.begin() as conn:
                await conn.execute(update(schedules).where(schedules.c.schedule_id == "sch-1").values(state="paused"))
            done = await leo.post(f"/api/account/invitations/{ref(invite_account(PAT))}/join", headers=SAFE)
            return busy.status_code, busy.json()["code"], done.status_code

    assert run(root, scenario()) == (409, "own_work", 200)


# --- re-review of #288 ----------------------------------------------------------------------------------------------------------


def test_an_owner_never_learns_the_google_name_of_an_address_they_invite(api_db, tmp_path_factory, team_on):
    """Re-review, finding 1 (the reviewer's probe): the name Google gave a person at a sign-in elsewhere (another account's customer,
    the deploy file's admin) is not shown to an owner who invites that address, neither in the invite's answer nor on the Team page.
    A name is shown only for a member, who joined this account."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            await sign_in(api, LEO)
            await sign_in(api, "boss@example.com")
            assert api.kernel.identity.name_of(LEO) == "Some Person", "the registry did learn the name at sign-in"
            pat = await api.browser(PAT)
            answers = {}
            for email in (LEO, "boss@example.com"):
                made = await pat.post("/api/account/team/invites", headers=SAFE, json={"email": email, "request_id": "r"})
                answers[email] = (made.status_code, made.json()["name"])
            listed = {p["email"]: p["name"] for p in (await pat.get("/api/account/team")).json()["people"]}
            return answers, listed

    answers, listed = run(root, scenario())
    assert answers == {LEO: (201, None), "boss@example.com": (201, None)}
    assert listed == {LEO: None, "boss@example.com": None}


def test_removing_a_person_drops_a_membership_the_registry_holds_but_does_not_count(api_db, tmp_path_factory, team_on):
    """Re-review, finding 2: a membership the registry holds but does not count now (here an admin flag set on the person in-process
    makes it inert) is dropped too when the owner removes them, so it cannot come back to life later."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat, leo = await api.browser(PAT), await api.browser(LEO)
            await pat.post("/api/account/team/invites", headers=SAFE, json={"email": LEO, "request_id": "r"})
            assert (await leo.post(f"/api/account/invitations/{ref(invite_account(PAT))}/join", headers=SAFE)).status_code == 200
            reg = api.kernel.identity
            reg.set_admin(LEO, True)   # an older state: the admin flag wins, the membership is held but not counted
            assert reg.team_members(invite_account(PAT)) == []
            gone = await pat.delete(f"/api/account/team/{person_id(LEO)}", headers=SAFE)
            reg.set_admin(LEO, False)
            return gone.status_code, reg.member(LEO).role

    assert run(root, scenario()) == (204, "owner"), "the held membership went with the removal"


def test_a_join_waits_until_the_persons_own_task_in_progress_rests(api_db, tmp_path_factory, team_on):
    """Re-review, finding 3: as with a schedule, an own task in progress (open, active, waiting, verifying) refuses a Join (409
    own_work); once paused it rests and the Join goes through."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)
    own = invite_account(LEO)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            from sqlalchemy import delete, update
            from agentogami.hosts.task_schema import tasks   # the capability's own table (its schema is mapped per test)
            pat, leo = await api.browser(PAT), await api.browser(LEO)
            await pat.post("/api/account/team/invites", headers=SAFE, json={"email": LEO, "request_id": "r"})
            async with api.host.engine.begin() as conn:
                await conn.execute(delete(tasks).where(tasks.c.client_id == "t1"))
                await conn.execute(tasks.insert().values(
                    client_id="t1", tenant_id=own, revision=0, task_id="task-1", owner_subject_id=own, principal={}, members=[],
                    objective="tidy the shelves", source_message={}, constraints={}, done_criteria=[], state="active",
                    scope_snapshot={}, spend_limit=0, max_runs=1, auto_resume=False, resume_cap=0, task_session_id="ts-1",
                    creation_key="ck-1", fingerprint="fp"))
            busy = await leo.post(f"/api/account/invitations/{ref(invite_account(PAT))}/join", headers=SAFE)
            async with api.host.engine.begin() as conn:
                await conn.execute(update(tasks).where(tasks.c.task_id == "task-1").values(state="paused"))
            done = await leo.post(f"/api/account/invitations/{ref(invite_account(PAT))}/join", headers=SAFE)
            return busy.status_code, busy.json().get("code"), done.status_code

    assert run(root, scenario()) == (409, "own_work", 200)
