"""B9 (spec docs/refactor/specs/billing-credits-affiliates.md): open sign-up. With `AGENTOGAMI_GOOGLE_OPEN_SIGNUP=1` a Google account that
Google verified and that is not on the list gets the invite path's account (`u-` + 16 hex of the email's sha256) and
`identity.google.invite_grant`, recorded by `kernel/policy/google_invites.py` with `invited_by = "open-signup"`. Unset, nothing changes:
the invite-only refusal. Real host, real Postgres, a mock Google.

Attack-asserting: unset refuses and writes nothing; an unverified email never signs up (Google's claim is checked before this runs);
a deployment with no `invite_grant` has nothing to give and refuses; the new person is never an admin and never reaches the admin area;
two first sign-ins of one address at once make one row; the operator can still remove a person; an address that is not one plain ASCII
address cannot become a row.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from test_admin_people import (BOSS, GOOGLE_ID, ORIGIN, PEOPLE, SAFE, Served, pid, people_client, run, served)
from test_api import ALICE, OPS, TABLE, TOKENS, api_db, no_network  # noqa: F401 (fixtures)
from test_google_signin import CODE

from agentogami.hosts.identity_registry import invite_account

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

STRANGER = "stranger@example.com"
OPEN = "AGENTOGAMI_GOOGLE_OPEN_SIGNUP"


async def sign_in(api: Served, email: str, *, verified: Any = True) -> tuple[httpx.AsyncClient, httpx.Response]:
    """A new browser through the host's own `/start` and `/callback`; the response of the callback, whatever it was."""
    browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=ORIGIN)
    started = await browser.get("/api/auth/google/start", params={"return_to": "/"})
    query = {k: v[0] for k, v in parse_qs(urlparse(started.headers["location"]).query).items()}
    now = time.time()
    api.google.claims = {"iss": "https://accounts.google.com", "aud": GOOGLE_ID, "exp": now + 300, "iat": now - 5, "nonce": query["nonce"],
                         "sub": "sub-" + email, "email": email, "email_verified": verified, "name": "Some Person"}
    return browser, await browser.get("/api/auth/google/callback", params={"code": CODE, "state": query["state"]})


def test_unset_an_unknown_verified_address_is_refused_as_before_and_nothing_is_written(api_db, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.delenv(OPEN, raising=False)
    tmp = tmp_path_factory.mktemp("signup")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            before = await api.written()
            _, answer = await sign_in(api, STRANGER)
            assert answer.status_code == 302 and answer.headers["location"] == "/?signin_error=not_invited"
            assert "set-cookie" not in answer.headers or "session" not in answer.headers["set-cookie"].lower().split("=")[0]
            assert await api.written() == before
            for value in ("0", "true", "yes", ""):      # only the exact "1" switches it on
                monkeypatch.setenv(OPEN, value)
                async with served(api_db, tmp, root, clean=False) as other:
                    assert (await sign_in(other, STRANGER))[1].headers["location"] == "/?signin_error=not_invited", value
            assert await api.written() == before

    run(root, scenario())


def test_on_a_verified_unknown_address_gets_the_invite_paths_account_and_grant_and_is_recorded_as_open_signup(
        api_db, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setenv(OPEN, "1")
    tmp = tmp_path_factory.mktemp("signup")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            browser, answer = await sign_in(api, STRANGER)
            assert answer.status_code == 302 and answer.headers["location"] == "/", answer.headers.get("location")
            account = "u-" + hashlib.sha256(STRANGER.encode()).hexdigest()[:16]
            assert account == invite_account(STRANGER) and len(account) == 18 and STRANGER not in account
            assert await api.rows() == [(STRANGER, account, False, "open-signup")], "never an admin; the row says how they came"
            session = (await browser.get("/api/auth/session")).json()
            assert (session["signed_in"], session["email"]) == (True, STRANGER)
            member = api.authenticator.registry.member(STRANGER)
            assert member is not None and member.account == account and member.admin is False and member.source == "panel"
            principal = member.allowed.principal
            assert (principal.tenant_id, principal.subject_id, principal.scopes) == (account, account, frozenset({"text.read"})), \
                "identity.google.invite_grant, exactly"
            # the kernel's authority knows them as the API does
            assert await api.kernel.composer._authority.current("t1", account, account) == await api.authenticator.current("t1", account, account)
            # not an operator: every admin route is the admin 404, whatever the sign-up
            for path in (PEOPLE, "/api/admin/system", "/api/admin/budget-caps", "/api/admin/models"):
                assert (await browser.get(path)).status_code == 404, path
            # the operator sees them on the People page and can remove them
            listed = {p["email"]: p for p in (await api.client.get(PEOPLE, headers=OPS)).json()["people"]}
            assert (listed[STRANGER]["source"], listed[STRANGER]["invited_by"], listed[STRANGER]["admin"]) == ("panel", "open-signup", False)
            assert (await api.client.delete(f"{PEOPLE}/{pid(STRANGER)}", headers=OPS)).status_code == 204
            assert (await browser.get("/api/auth/session")).json()["signed_in"] is False and await api.rows() == []   # live rows

    run(root, scenario())


def test_a_removed_person_stays_out_under_open_sign_up_until_an_admin_adds_them_again(api_db, tmp_path_factory, monkeypatch) -> None:
    """Review round 1, finding 5 (manager decision): removal keeps the row with a `removed_at` mark, so the next sign-in is refused
    like an uninvited address (not made again); the listing leaves them out; the admin adding them back clears the mark and they get in,
    with the same account. The row is never deleted, and a restart (a fresh registry) still refuses them."""
    monkeypatch.setenv(OPEN, "1")
    tmp = tmp_path_factory.mktemp("signup")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            _, first = await sign_in(api, STRANGER)
            assert first.headers["location"] == "/"
            assert (await api.client.delete(f"{PEOPLE}/{pid(STRANGER)}", headers=OPS)).status_code == 204
            kept = await api.rows("SELECT email, removed_at IS NOT NULL FROM google_invites WHERE email = '%s'" % STRANGER)
            assert kept == [(STRANGER, True)], "the row is kept, marked removed"
            listed = [p["email"] for p in (await api.client.get(PEOPLE, headers=OPS)).json()["people"]]
            assert STRANGER not in listed
            _, again = await sign_in(api, STRANGER)
            assert again.status_code == 302 and again.headers["location"] == "/?signin_error=signup_removed", "removed: refused, told why, not made again"
            assert await api.rows("SELECT count(*) FROM google_invites WHERE email = '%s' AND removed_at IS NOT NULL" % STRANGER) == [(1,)]
            async with served(api_db, tmp, root, clean=False) as restarted:   # a fresh registry read from the rows
                assert (await sign_in(restarted, STRANGER))[1].headers["location"] == "/?signin_error=signup_removed"
            added = await api.client.post(PEOPLE, headers=OPS, json={"email": STRANGER, "plan": "trial", "admin": False})
            assert added.status_code == 201, added.text
            assert added.json()["account"] == invite_account(STRANGER)
            assert await api.rows("SELECT removed_at IS NULL FROM google_invites WHERE email = '%s'" % STRANGER) == [(True,)]
            assert (await sign_in(api, STRANGER))[1].headers["location"] == "/", "added again: admitted"

    run(root, scenario())


def test_a_person_removed_between_the_removal_check_and_the_insert_is_refused_and_not_added_to_the_registry(
        api_db, tmp_path_factory, monkeypatch) -> None:
    """Review round 2, finding 3: when open sign-up's insert meets a row (the panel invited the address a moment ago), the row is re-read.
    If an admin removed that person in the same moment there is no live row: refused, and the registry does not learn of them."""
    monkeypatch.setenv(OPEN, "1")
    tmp = tmp_path_factory.mktemp("signup")
    root = people_client(tmp)

    async def scenario() -> None:
        from agentogami.hosts import open_signup
        from agentogami.kernel.policy import google_invites
        real = open_signup.add_invite

        async def raced(uow, **kwargs):
            written = await real(uow, **kwargs)            # the row is made ...
            await google_invites.remove_invite(uow, client_id=kwargs["client_id"], email=kwargs["email"], now=kwargs["invited_at"])
            return None                                    # ... and an admin removed it before this insert saw it: a conflict

        async with served(api_db, tmp, root) as api:
            monkeypatch.setattr(open_signup, "add_invite", raced)
            _, answer = await sign_in(api, STRANGER)
            assert answer.headers["location"] == "/?signin_error=signup_removed"
            assert api.authenticator.registry.member(STRANGER) is None
            assert await api.rows() == [], "no live row"

    run(root, scenario())


def test_a_second_sign_in_and_a_second_browser_are_the_same_account_and_one_row(api_db, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setenv(OPEN, "1")
    tmp = tmp_path_factory.mktemp("signup")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            first, second = await sign_in(api, STRANGER), await sign_in(api, STRANGER)
            assert first[1].headers["location"] == "/" == second[1].headers["location"]
            assert len(await api.rows()) == 1
            # two FIRST sign-ins of one address at the same moment make one row (and both get in)
            other = "racer@example.com"
            results = await asyncio.gather(*(sign_in(api, other) for _ in range(5)))
            assert {answer.headers["location"] for _, answer in results} == {"/"}
            assert [row[0] for row in await api.rows() if row[0] == other] == [other]

    run(root, scenario())


def test_an_unverified_address_a_deployment_without_a_grant_and_a_file_person_are_handled_as_before(api_db, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setenv(OPEN, "1")
    tmp = tmp_path_factory.mktemp("signup")
    root = people_client(tmp)

    async def unverified() -> None:
        async with served(api_db, tmp, root) as api:
            for claim in (False, "true", None, 1):
                _, answer = await sign_in(api, STRANGER, verified=claim)
                assert answer.headers["location"] == "/?signin_error=google_unverified", claim
            assert await api.rows() == [], "an unverified address never becomes a row"
            boss, answer = await sign_in(api, BOSS["email"])
            assert answer.headers["location"] == "/" and await api.rows() == [], "a file person signs in as the file says; no row"
            assert (await boss.get(PEOPLE)).status_code == 200

    run(root, unverified())
    tmp2 = tmp_path_factory.mktemp("signup-nogrant")
    no_grant = people_client(tmp2, grant=None)

    async def refused() -> None:
        async with served(api_db, tmp2, no_grant) as api:
            _, answer = await sign_in(api, STRANGER)
            assert answer.headers["location"] == "/?signin_error=signup_closed", "no invite_grant: nothing to give, and not the invite-list message"
            assert await api.rows() == []

    run(no_grant, refused())


def test_an_address_that_is_not_one_plain_ascii_address_cannot_become_a_row(api_db, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setenv(OPEN, "1")
    tmp = tmp_path_factory.mktemp("signup")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            for email in ("josé@example.com", "two@@example.com", "a@b@example.com", "no-at-sign.example.com", "x" * 300 + "@example.com"):
                _, answer = await sign_in(api, email)
                assert answer.headers["location"] == "/?signin_error=signup_address", email
            assert await api.rows() == []

    run(root, scenario())
