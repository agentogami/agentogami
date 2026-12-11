"""The operator's QA sign-in (`identity.google.qa_people`, `POST /api/auth/qa`), tested by its attacks on the real host and Postgres.

A QA address signs in with the operator's secret in place of Google's answer, and from there it is the Google path unchanged: the
callback's own admission (`GoogleSignIn.admit`), the same session cookie, the registry's roles and the `team_roles` gate. So:
- without `qa_people` there is no route; a wrong secret, a token of the token table or no bearer starts nothing, and is logged;
- a cross-site request, one without `Origin` and a GET are refused;
- a QA address nobody admitted is `not_invited` and gets no session; nothing in the request can choose who the person is;
- a QA builder and a QA member meet the gate on EVERY route exactly as a Google builder and member do (the same sweep);
- nothing a QA builder sends raises their role (the sign-in request, the team routes), and the QA secret is no API token;
- a QA builder hands billing the owner's email; the owner's role change ends the QA builder's sessions;
- on production a QA address is never an admin (the People page refuses the flag, with a sentence why); elsewhere it may be;
- a secret is a vault reference of at least the token table's length, never shared with a token, the client secret or another
  entry, and the secret and its hash are in no log line and no table.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from test_admin_people import BOSS, GRANT, ORIGIN, PEOPLE, people_client, run, secrets_for, served
from test_api import TOKENS, api_db, no_network  # noqa: F401 (fixtures)
from test_team_builder_gate import (MIA, PAT, ZED, Recorder, everything_on, fake_billing_library, routes_of,  # noqa: F401
                                    seed, sweep)
from wiring_harness import key_secrets

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.auth import GoogleRefused
from agentogami.hosts.identity_registry import TEAM_INVITES_VAR, invite_account, person_id

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

QA_OWNER, QA_BUILDER, QA_MEMBER, QA_STRANGER = "qa-owner@studio.test", "qa-builder@studio.test", "qa-member@studio.test", \
    "qa-stranger@studio.test"
SECRET = {QA_OWNER: "qa-owner-5b1e0c9d7a3f42e8b6d1c0f9e8a7b6c5", QA_BUILDER: "qa-builder-8e2d4c6a0b9f1e3d5c7a9b0d2f4e6a8c",
          QA_MEMBER: "qa-member-1f3e5d7c9b0a2c4e6f8d0b1a3c5e7f9d", QA_STRANGER: "qa-stranger-6c8a0e2f4d6b8a1c3e5f7d9b0a2c4e6f"}
REF = {QA_OWNER: "qa_owner", QA_BUILDER: "qa_builder", QA_MEMBER: "qa_member", QA_STRANGER: "qa_stranger"}
OWNER_ENTRY = {"email": QA_OWNER, "account": "qa-acct", "user": "qa-owner", "scopes": ["text.read"], "roles": [],
               "client_staff": False}
SAFE = {"Origin": ORIGIN}


def qa_client(tmp, *, people=(QA_OWNER, QA_BUILDER, QA_MEMBER, QA_STRANGER), allow=(OWNER_ENTRY,), env=None, refs=None):
    def extra(deploy):
        google = deploy["identity"]["google"]
        google["allow"] = [*google["allow"], *copy.deepcopy(list(allow))]
        google["qa_people"] = [{"email": email, "token": {"secret": (refs or REF)[email]}} for email in people]
        if env is not None:
            deploy["environment"] = env
    return people_client(tmp, extra=extra)


def qa_secrets(values=None):
    base = secrets_for()
    more = {variable_for(SecretRef(secret=REF[email])): value for email, value in (values or SECRET).items()}

    class Both:
        async def resolve(self, ref):
            name = variable_for(ref)
            return await (key_secrets(**{name: more[name]}) if name in more else base).resolve(ref)
    return Both()


async def qa_signin(api, email=None, *, secret=None, headers=None, method="POST", **kw) -> tuple[httpx.Response, httpx.AsyncClient]:
    browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=ORIGIN)
    sent = {"Authorization": f"Bearer {secret if secret is not None else SECRET[email]}", **SAFE, **(headers or {})}
    sent = {k: v for k, v in sent.items() if v is not None}
    return await browser.request(method, "/api/auth/qa", headers=sent, **kw), browser


async def signed_in(browser) -> dict:
    return (await browser.get("/api/auth/session")).json()


@contextmanager
def logged():
    """Every log line of the sign-in, the authenticator and the People page while the block runs."""
    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    names = ("agentogami.hosts.google_signin", "agentogami.hosts.auth", "agentogami.hosts.admin_people",
             "agentogami.hosts.identity_registry")
    handler, saved = Keep(level=logging.INFO), {}
    for name in names:
        log = logging.getLogger(name)
        saved[name] = log.level
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    try:
        yield lines
    finally:
        for name in names:
            logging.getLogger(name).removeHandler(handler)
            logging.getLogger(name).setLevel(saved[name])


def never_shows(lines, *words) -> None:
    for word in words:
        assert not any(word in line for line in lines), word


async def tables_hold(api, *words) -> list[str]:
    """The tables of the schema whose rows, as text, hold any of `words`."""
    found = []
    async with api.host.engine.connect() as conn:
        tables = [r[0] for r in await conn.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"))]
        for table in tables:
            rows = [r[0] for r in await conn.execute(text(f'SELECT t::text FROM "{table}" t'))]
            if any(word in row for row in rows for word in words):
                found.append(table)
    return found


# --- no route, wrong secrets, the wrong request ----------------------------------------------------------------------------------


def test_without_qa_people_there_is_no_qa_route(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = people_client(tmp)

    async def scenario():
        async with served(api_db, tmp, root) as api:
            answer, browser = await qa_signin(api, secret=SECRET[QA_OWNER])
            return answer.status_code, answer.headers.get("set-cookie"), await signed_in(browser)

    status, cookie, session = run(root, scenario())
    assert status in (404, 405) and cookie is None and session["signed_in"] is False


def test_a_wrong_secret_a_token_or_no_bearer_is_refused_logged_and_starts_nothing(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp)

    async def scenario():
        async with served(api_db, tmp, root, secrets=qa_secrets()) as api:
            out = []
            with logged() as lines:
                for headers in ({"Authorization": "Bearer " + SECRET[QA_OWNER][:-1] + "0"},   # one character off
                                {"Authorization": "Bearer " + TOKENS["alice"]},              # a token of the token table
                                {"Authorization": "Basic " + SECRET[QA_OWNER]},              # not a bearer
                                {"Authorization": None}):                                     # nothing
                    answer, browser = await qa_signin(api, secret="", headers=headers)
                    out.append((answer.status_code, answer.json(), answer.headers.get("set-cookie"),
                                (await signed_in(browser))["signed_in"]))
            return out, lines

    out, lines = run(root, scenario())
    assert out == [(401, {"error": "not_a_qa_secret"}, None, False)] * 4
    assert sum("qa sign-in refused" in line for line in lines) == 4
    never_shows(lines, SECRET[QA_OWNER], hashlib.sha256(SECRET[QA_OWNER].encode()).hexdigest(), QA_OWNER)


def test_a_cross_site_request_one_without_origin_or_a_get_is_refused(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp)

    async def scenario():
        async with served(api_db, tmp, root, secrets=qa_secrets()) as api:
            out = []
            for headers, method in (({"Origin": None}, "POST"), ({"Origin": "https://evil.com"}, "POST"),
                                    ({"Origin": "http://127.0.0.1:8081"}, "POST"), ({}, "GET")):
                answer, browser = await qa_signin(api, QA_OWNER, headers=headers, method=method)
                out.append((answer.status_code, answer.headers.get("set-cookie"), (await signed_in(browser))["signed_in"]))
            return out

    assert run(root, scenario()) == [(403, None, False), (403, None, False), (403, None, False), (405, None, False)]


# --- who the person is ----------------------------------------------------------------------------------------------------------


def test_a_qa_address_nobody_admitted_is_not_invited_and_gets_no_session(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp)

    async def scenario():
        async with served(api_db, tmp, root, secrets=qa_secrets()) as api:
            with logged() as lines:
                answer, browser = await qa_signin(api, QA_STRANGER)
            return answer.status_code, answer.json(), answer.headers.get("set-cookie"), await signed_in(browser), lines

    status, body, cookie, session, lines = run(root, scenario())
    assert (status, body, cookie, session["signed_in"]) == (403, {"error": "not_invited"}, None, False)
    assert any(f"qa sign-in refused for person {person_id(QA_STRANGER)}: not_invited" in line for line in lines)
    never_shows(lines, QA_STRANGER, SECRET[QA_STRANGER])


def test_a_qa_address_on_the_allow_list_is_that_person_and_nothing_in_the_request_changes_who(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp)
    secret = SECRET[QA_OWNER]

    async def scenario():
        async with served(api_db, tmp, root, secrets=qa_secrets()) as api:
            with logged() as lines:
                # the request names somebody else everywhere it could: the body, the query, a header; none of it is read
                answer, browser = await qa_signin(api, QA_OWNER, params={"email": BOSS["email"], "role": "owner"},
                                                  headers={"X-Email": BOSS["email"]},
                                                  json={"email": BOSS["email"], "account": "boss", "admin": True, "role": "owner"})
                session = await signed_in(browser)
                admin = await browser.get(PEOPLE, headers=SAFE)   # the admin area: BOSS's, not this person's
                agents = await browser.get("/api/workspaces", headers=SAFE)
            held = await tables_hold(api, secret, hashlib.sha256(secret.encode()).hexdigest())
            return answer, session, admin.status_code, agents.status_code, lines, held

    answer, session, admin, agents, lines, held = run(root, scenario())
    assert answer.status_code == 200 and answer.json() == {"signed_in": True}
    cookie = answer.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert session["signed_in"] is True and session["email"] == QA_OWNER and session["role"] == "owner"
    assert admin == 404 and agents == 200
    assert any(f"qa sign-in: a session was started for person {person_id(QA_OWNER)}" in line for line in lines)
    never_shows(lines, secret, hashlib.sha256(secret.encode()).hexdigest(), QA_OWNER)
    assert held == [], f"the secret or its hash is stored in {held}"


# --- the gate: the same code path as a Google person ------------------------------------------------------------------------


@asynccontextmanager
async def qa_team_host(api_db, tmp, root):
    """PAT owns an account with two builders (MIA by Google, QA_BUILDER by QA) and two members (ZED, QA_MEMBER)."""
    async with served(api_db, tmp, root, secrets=qa_secrets()) as api:
        await seed(api, owners=(PAT,), builders=(MIA, QA_BUILDER), members=(ZED, QA_MEMBER))
    async with served(api_db, tmp, root, secrets=qa_secrets(), clean=False) as api:
        yield api


def test_a_qa_builder_and_member_meet_the_gate_on_every_route_exactly_as_google_ones(
        api_db, tmp_path_factory, everything_on) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp)

    async def scenario():
        async with qa_team_host(api_db, tmp, root) as api:
            recorder = Recorder(api.authenticator)
            people = {"google builder": await api.browser(MIA), "google member": await api.browser(ZED)}
            for name, email in (("qa builder", QA_BUILDER), ("qa member", QA_MEMBER)):
                answer, people[name] = await qa_signin(api, email)
                assert answer.status_code == 200, answer.text
            sessions = {name: await signed_in(browser) for name, browser in people.items()}
            seen = {}
            for name, browser in people.items():
                recorder.calls.clear()
                await sweep(browser, routes_of(api.app))
                seen[name] = dict(recorder.calls)
            return sessions, seen

    sessions, seen = run(root, scenario())
    assert sessions["qa builder"]["role"] == "builder" and sessions["qa member"]["role"] == "member"
    assert sessions["qa builder"]["team_owner_email"] == PAT
    for qa, google in (("qa builder", "google builder"), ("qa member", "google member")):
        differ = sorted(str(route) for route in set(seen[qa]) | set(seen[google]) if seen[qa].get(route) != seen[google].get(route))
        assert differ == [], (qa, "met the gate differently from", google, differ)
        assert len(seen[qa]) >= 150, (qa, len(seen[qa]))
    assert any("OwnerOnly" in outcomes for outcomes in seen["qa builder"].values())


def test_nothing_a_qa_builder_sends_raises_their_role_and_the_qa_secret_is_no_api_token(
        api_db, tmp_path_factory, everything_on) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp)
    raise_me = {"role": "owner", "admin": True, "account": "qa-acct", "email": PAT}

    async def scenario():
        async with qa_team_host(api_db, tmp, root) as api:
            # the sign-in request asks for more everywhere it could
            answer, qa = await qa_signin(api, QA_BUILDER, params=raise_me, headers={"X-Role": "owner"}, json=raise_me)
            first = await signed_in(qa)
            # the team routes that would raise a role are the owner's
            own = await qa.patch(f"/api/account/team/{person_id(QA_BUILDER)}", headers=SAFE, json={"role": "owner", "request_id": "qa-up-1"})
            other = await qa.patch(f"/api/account/team/{person_id(QA_MEMBER)}", headers=SAFE, json={"role": "builder", "request_id": "qa-up-2"})
            invite = await qa.post("/api/account/team/invites", headers=SAFE, json={"email": "friend@studio.test", "request_id": "qa-up-3"})
            later = await signed_in(qa)
            team = (await (await api.browser(PAT)).get("/api/account/team", headers=SAFE)).json()
            # the QA secret signs in at /api/auth/qa only: as a bearer anywhere else it is no token
            bare = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=ORIGIN)
            as_token = await bare.get("/api/workspaces", headers={"Authorization": f"Bearer {SECRET[QA_BUILDER]}", **SAFE})
            return answer.status_code, first, (own, other, invite), later, team, as_token.status_code

    status, first, refused, later, team, as_token = run(root, scenario())
    assert status == 200 and first["role"] == "builder" and first["email"] == QA_BUILDER
    for answer in refused:
        assert answer.status_code == 403 and answer.json()["code"] == "owner_only", answer.text
    assert later["role"] == "builder"
    roles = {person.get("email"): person.get("role") for person in team.get("people", team.get("members", []))}
    assert roles.get(QA_BUILDER) == "builder" and roles.get(QA_MEMBER) == "member", team
    assert "friend@studio.test" not in str(team)
    assert as_token == 401


def test_a_qa_builder_hands_billing_the_owners_email_and_the_owners_role_change_ends_their_sessions(
        api_db, tmp_path_factory, monkeypatch, everything_on) -> None:
    from agentogami.hosts.api import create_app

    accounts: dict[str, str | None] = {}
    seen: list = []
    fake_billing_library(monkeypatch, accounts, seen)
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp)

    async def welcome(tenant_id: str) -> bool:
        return True

    async def scenario():
        async with qa_team_host(api_db, tmp, root) as api:
            billing = SimpleNamespace(service=None, welcome=welcome, kernel=api.kernel, client_id="t1", click_limiter=None)
            app = create_app(api.kernel, api.authenticator, billing=billing)
            answer, qa = await qa_signin(api, QA_BUILDER)
            assert answer.status_code == 200
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                client.cookies = qa.cookies
                balance = (await client.get("/api/billing/status")).status_code
            owner = await api.browser(PAT)
            before = (await qa.get("/api/account/team", headers=SAFE)).status_code
            changed = await owner.patch(f"/api/account/team/{person_id(QA_BUILDER)}", headers=SAFE, json={"role": "member", "request_id": "qa-role-1"})
            after = await signed_in(qa)
            return balance, before, changed.status_code, after

    balance, before, changed, after = run(root, scenario())
    assert balance == 200 and [ref.email for ref in seen] == [PAT], "billing gets the owner's email, never the QA builder's"
    assert before == 200 and changed == 200
    assert after["signed_in"] is False, "a builder made a member signs in again: their sessions end"


# --- production: never the operator ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("env", ["prod", "dev"])
def test_on_production_the_people_page_never_makes_a_qa_address_an_admin(api_db, tmp_path_factory, env) -> None:
    tmp = tmp_path_factory.mktemp("qa")
    root = qa_client(tmp, env=env)

    async def scenario():
        async with served(api_db, tmp, root, secrets=qa_secrets()) as api:
            boss = await api.browser(BOSS["email"])
            with logged() as lines:
                invited_admin = await boss.post(PEOPLE, headers=SAFE, json={"email": QA_STRANGER, "plan": "trial", "admin": True})
                invited = await boss.post(PEOPLE, headers=SAFE, json={"email": QA_MEMBER, "plan": "trial", "admin": False})
                promoted = await boss.patch(f"{PEOPLE}/{person_id(QA_MEMBER)}", headers=SAFE, json={"admin": True})
            rows = await api.rows()
            return invited_admin, invited, promoted, rows, lines

    invited_admin, invited, promoted, rows, lines = run(root, scenario())
    assert invited.status_code == 201
    if env == "prod":
        for answer in (invited_admin, promoted):
            assert answer.status_code == 409 and answer.json()["code"] == "qa_admin", answer.text
            assert "never an admin" in answer.json()["detail"]
        assert all(row[2] is False for row in rows if row[0] in (QA_MEMBER, QA_STRANGER)), rows
        assert QA_STRANGER not in [row[0] for row in rows]
    else:   # the test copy: an admin QA person may click through the Operator area
        assert invited_admin.status_code == 201 and promoted.status_code == 200, (invited_admin.text, promoted.text)


# --- secrets at load ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["short", "placeholder", "a token's", "the client secret", "another entry's"])
def test_a_qa_secret_that_is_short_or_shared_is_refused_at_start_and_never_echoed(api_db, tmp_path_factory, case) -> None:
    from test_admin_people import GOOGLE_SECRET

    tmp = tmp_path_factory.mktemp("qa")
    value = {"short": "qa-0123456789", "placeholder": "changeme", "a token's": TOKENS["alice"],
             "the client secret": GOOGLE_SECRET, "another entry's": SECRET[QA_OWNER]}[case]
    root = qa_client(tmp, people=(QA_OWNER, QA_BUILDER))
    values = {QA_OWNER: SECRET[QA_OWNER], QA_BUILDER: value}

    async def scenario():
        async with served(api_db, tmp, root, secrets=qa_secrets(values)):
            pass

    with pytest.raises(GoogleRefused) as caught:
        run(root, scenario())
    words = str(caught.value)
    assert "identity.google.qa_people[1].token" in words, words
    assert value not in words and hashlib.sha256(value.encode()).hexdigest() not in words
    assert ("too short" in words) if case in ("short", "placeholder") else ("has the value of" in words), words
