"""The admin panel's server side on the real host and Postgres: admin by Gmail, the People page (invite, plan, admin,
remove), the read-only Models and System cards. Contract-first (the shapes the Studio screen codes against are asserted exactly)
and attack-asserting: each refusal of the decision is a case here, with the rows checked to prove nothing was written.

The host serves the API tests' example client with `client_id` t1 (so OPS, the operator of account t1, is the deployment's own
operator), a Google allow list (BOSS is an admin; RITA is not) and an `invite_grant`. Google's token endpoint is a mock
transport (`test_google_signin.FakeGoogle`); a person "signs in" through the real `/api/auth/google/...` routes, so the cookie
the tests send is the one the host set.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import text
from test_admin_budget_caps import PAID, TRIAL, capped_client
from test_api import ALICE, CAROL, OPS, TABLE, TOKENS, Clock, api_db, no_network, start, token_variable  # noqa: F401 (fixtures)
from test_google_signin import CODE, FakeGoogle
from wiring_harness import edit_yaml, key_secrets, new_id, restored_imports, settings_for

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.identity_registry import invite_account, person_id
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state.event_loop import run_async
from agentogami.testing.census.models import CensusTransport

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

ORIGIN = "http://127.0.0.1:8080"
GOOGLE_ID = "admin-test-client.apps.googleusercontent.com"
GOOGLE_SECRET = "GOCSPX-planted-google-secret-0042"
PLANTED = {"google_client_secret": GOOGLE_SECRET, "web_key": "planted-web-key-value-777", "web_url": "https://planted.example/web",
           "embed_key": "planted-embedding-key-value-888"}
BOSS = {"email": "boss@example.com", "account": "boss", "user": "boss", "scopes": ["text.read"], "roles": [],
        "client_staff": False, "admin": True}
RITA = {"email": "rita@example.com", "account": "t1", "user": "rita", "scopes": ["text.read"], "roles": [],
        "client_staff": False}
GRANT = {"scopes": ["text.read"], "roles": [], "client_staff": False}
PEOPLE = "/api/admin/people"
NEW = "newbie@example.com"
SAFE = {"Origin": ORIGIN}


def pid(email: str) -> str:
    return person_id(email)


def people_client(tmp: Path, *, grant: dict[str, Any] | None = GRANT, extra: Any = None) -> Path:
    root = capped_client(tmp)
    google: dict[str, Any] = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
                              "public_origin": ORIGIN, "allow": [BOSS, RITA]}
    if grant is not None:
        google["invite_grant"] = grant

    def edit(deploy: dict[str, Any]) -> None:
        deploy.update(identity={"tokens": list(TABLE), "google": google})
        if extra is not None:
            extra(deploy)

    edit_yaml(root / "deploy" / "dev.yaml", edit)
    return root


def secrets_for() -> Any:
    values = {token_variable(name): value for name, value in TOKENS.items()}
    values[variable_for(SecretRef(secret="google_client_id"))] = GOOGLE_ID
    values[variable_for(SecretRef(secret="google_client_secret"))] = GOOGLE_SECRET
    return key_secrets(**values, **{variable_for(SecretRef(secret=name)): value for name, value in
                                    (("web_key", PLANTED["web_key"]), ("web_url", PLANTED["web_url"]))})


class Served:
    """The host on its schema: `client` carries no credentials, `kernel`, `host`, `authenticator`, and a Google that answers."""

    def __init__(self, app: Any, client: httpx.AsyncClient, kernel: Any, host: Any, authenticator: Any, google: FakeGoogle) -> None:
        self.app, self.client, self.kernel, self.host, self.authenticator, self.google = (
            app, client, kernel, host, authenticator, google)

    async def browser(self, email: str, name: str = "Some Person") -> httpx.AsyncClient:
        """A new browser signed in with Google as `email`: through `/start` and `/callback`, the host's own routes."""
        browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN)
        started = await browser.get("/api/auth/google/start", params={"return_to": "/"})
        query = {k: v[0] for k, v in parse_qs(urlparse(started.headers["location"]).query).items()}
        now = time.time()
        self.google.claims = {"iss": "https://accounts.google.com", "aud": GOOGLE_ID, "exp": now + 300, "iat": now - 5,
                              "nonce": query["nonce"], "sub": "sub-" + email, "email": email, "email_verified": True,
                              "name": name}
        done = await browser.get("/api/auth/google/callback", params={"code": CODE, "state": query["state"]})
        assert done.status_code == 302 and done.headers["location"] == "/", (email, done.headers.get("location"))
        return browser

    async def rows(self, sql: str = "SELECT email, account, admin, invited_by FROM google_invites WHERE removed_at IS NULL ORDER BY email") -> list[Any]:
        async with self.host.engine.connect() as conn:
            return [tuple(r) for r in await conn.execute(text(sql))]

    async def written(self) -> list[Any]:
        """Every row a People write may touch: nothing written means this is unchanged."""
        return [await self.rows(), await self.rows("SELECT * FROM budget_caps ORDER BY client_id"),
                await self.rows("SELECT * FROM budget_scopes WHERE kind IN ('deployment','principal') ORDER BY key, period")]


@asynccontextmanager
async def served(api_db: Any, tmp: Path, root: Path, *, secrets: Any = None, clean: bool = True):
    settings = dataclasses.replace(settings_for(api_db, tmp, root), client_id="t1")
    google = FakeGoogle()
    transport = CensusTransport("anthropic", [])
    async with httpx.AsyncClient(transport=transport) as http, bootstrap(settings, secrets=secrets or secrets_for()) as host:
        if clean:
            async with host.engine.begin() as conn:   # the module's schema is shared: start unsaved, before the kernel reads it
                await conn.execute(text("DELETE FROM google_invites"))
                await conn.execute(text("DELETE FROM budget_caps"))
        async with open_kernel(host, load_client(root, "dev"), http_client=http, clock=Clock()) as kernel:
            authenticator = await authenticator_for(kernel)
            if authenticator.google is not None:
                authenticator.google.transport = httpx.MockTransport(google.handler)
            app = create_app(kernel, authenticator)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                yield Served(app, client, kernel, host, authenticator, google)


def run(root: Path, scenario: Any) -> Any:
    with restored_imports():
        put_client_on_path(root)
        return run_async(scenario)


def one(payload: dict[str, Any] | None = None, **more: Any) -> dict[str, Any]:
    return {"email": NEW, "plan": "trial", "admin": False, **(payload or {}), **more}


def refused(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code and isinstance(body["detail"], str) and body["detail"], body
    assert set(body) == {"detail", "code"}, body


PERSON_KEYS = {"id", "shadowed", "email", "name", "account", "plan", "admin", "source", "invited_by", "invited_at", "today_spent_usd", "day_cap_usd",
               "role", "team"}   # A team member is listed read-only, with the account they are in


# --- who may reach it ---------------------------------------------------------------------------------------------------


def test_a_non_operator_gets_the_admin_areas_404_on_every_new_route_and_nothing_is_written(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            rita = await api.browser(RITA["email"])   # a Google person who is not an admin
            before = await api.written()
            requests = [("GET", PEOPLE, None), ("POST", PEOPLE, one()), ("PATCH", f"{PEOPLE}/{pid(RITA['email'])}", {"plan": "paid"}),
                        ("DELETE", f"{PEOPLE}/{pid(RITA['email'])}", None), ("GET", "/api/admin/models", None),
                        ("GET", "/api/admin/system", None)]
            for name, who in (("alice", {"headers": ALICE}), ("carol (operator of another account)", {"headers": CAROL}),
                              ("rita (Google, not admin)", {"client": rita, "headers": SAFE})):
                client = who.get("client", api.client)
                absent = await client.get("/api/admin/not-a-route", headers=who["headers"])
                assert absent.status_code == 404
                for method, path, body in requests:
                    answer = await client.request(method, path, headers=who["headers"], **({} if body is None else {"json": body}))
                    assert answer.status_code == 404 and answer.content == absent.content, (name, method, path, answer.text)
            assert await api.written() == before
            for method, path, body in requests:   # no credential: the 401, as for every route
                assert (await api.client.request(method, path, **({} if body is None else {"json": body}))).status_code == 401

    run(root, scenario())


def test_a_google_admin_is_the_operator_on_admin_routes_only(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            boss, rita = await api.browser(BOSS["email"]), await api.browser(RITA["email"])
            # the session says whether the person is the operator, so Studio asks for the admin area only then (a non-operator's
            # every page asked `/api/admin/tenants` and logged its 404)
            assert (await boss.get("/api/auth/session")).json()["operator"] is True
            assert (await rita.get("/api/auth/session")).json()["operator"] is False
            for path in (PEOPLE, "/api/admin/models", "/api/admin/system", "/api/admin/tenants", "/api/admin/inbox",
                         "/api/admin/budget-caps"):
                assert (await boss.get(path)).status_code == 200, path
                assert (await rita.get(path)).status_code == 404, path
            # The admin principal never applies elsewhere: Alice's run is not the admin's (their own tenant is "boss"), and the
            # operator-only inspection of a run answers them exactly as it answers Rita, a non-operator.
            run_id = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            for path in (f"/api/runs/{run_id}", f"/api/runs/{run_id}/inspect", "/api/runs/nope/inspect"):
                seen = [await who.get(path) for who in (boss, rita)]
                assert seen[0].status_code == seen[1].status_code and seen[0].content == seen[1].content, (path, seen[0].text)
            assert (await boss.get(f"/api/runs/{run_id}")).status_code == 404
            assert (await api.client.get(f"/api/runs/{run_id}", headers=ALICE)).status_code == 200
            # and the token path is unchanged: the operator token reaches the same routes
            assert (await api.client.get(PEOPLE, headers=OPS)).status_code == 200

    run(root, scenario())


# --- the list -------------------------------------------------------------------------------------------------------------


def test_the_list_has_the_exact_shape_files_first_plan_from_the_caps_and_spend_from_todays_rows(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            first = await api.client.get(PEOPLE, headers=OPS)
            assert first.status_code == 200
            body = first.json()
            assert set(body) == {"invites_enabled", "people"} and body["invites_enabled"] is True
            assert [p["email"] for p in body["people"]] == [BOSS["email"], RITA["email"]]
            for person in body["people"]:
                assert set(person) == PERSON_KEYS
                assert (person["source"], person["invited_by"], person["invited_at"]) == ("deployment", None, None)
                assert (person["today_spent_usd"], person["day_cap_usd"]) == (None, None), "no budget row for today yet"
            assert [(p["plan"], p["admin"], p["account"]) for p in body["people"]] == [
                ("trial", True, "boss"), ("trial", False, "t1")]
            # the invited person: a panel person with their own account and the operator as `invited_by`
            created = await api.client.post(PEOPLE, headers=OPS, json=one(plan="paid"))
            assert created.status_code == 201, created.text
            person = created.json()
            account = invite_account(NEW)
            assert set(person) == PERSON_KEYS and account.startswith("u-") and len(account) == 18 and NEW not in account
            assert (person["email"], person["name"], person["account"], person["plan"], person["admin"], person["source"],
                    person["invited_by"]) == (NEW, None, account, "paid", False, "panel", "u9")
            assert person["invited_at"] == api.kernel.clock().isoformat()
            assert person["today_spent_usd"] is None and person["day_cap_usd"] is None
            # today's spend and cap come from the principal day rows that exist
            async with api.host.engine.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO budget_scopes (client_id, tenant_id, kind, key, period, currency, allowance, settled, held, "
                    "model_requests, tool_calls) VALUES ('t1', :tenant, 'principal', :key, :day, 'USD', :cap, :spent, 0, 0, 0)"),
                    {"tenant": account, "key": json.dumps([account, account], separators=(",", ":")), "day": "2001-02-03",
                     "cap": PAID, "spent": 1_250_000})
            listed = {p["email"]: p for p in (await api.client.get(PEOPLE, headers=OPS)).json()["people"]}
            assert (listed[NEW]["today_spent_usd"], listed[NEW]["day_cap_usd"], listed[NEW]["plan"]) == (
                1.25, PAID / 1_000_000, "paid")
            assert listed[RITA["email"]]["today_spent_usd"] is None
            # a person who signed in has the name Google gave
            await api.browser(RITA["email"], name="Rita Real")
            names = {p["email"]: p["name"] for p in (await api.client.get(PEOPLE, headers=OPS)).json()["people"]}
            assert names[RITA["email"]] == "Rita Real" and names[BOSS["email"]] is None

    run(root, scenario())


# --- invite, sign in, isolation, remove ----------------------------------------------------------------------------------


def test_an_invited_gmail_signs_in_with_its_own_account_which_cannot_read_the_owners_and_removal_ends_its_session(
        api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            account = invite_account(NEW)
            stranger = await api.browser(RITA["email"])
            not_yet = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url=ORIGIN)
            started = await not_yet.get("/api/auth/google/start")
            q = {k: v[0] for k, v in parse_qs(urlparse(started.headers["location"]).query).items()}
            now = time.time()
            api.google.claims = {"iss": "https://accounts.google.com", "aud": GOOGLE_ID, "exp": now + 300, "iat": now - 5,
                                 "nonce": q["nonce"], "sub": "s", "email": NEW, "email_verified": True, "name": "N"}
            refused_at_the_door = await not_yet.get("/api/auth/google/callback", params={"code": CODE, "state": q["state"]})
            assert refused_at_the_door.headers["location"] == "/?signin_error=not_invited", "not invited yet"

            assert (await api.client.post(PEOPLE, headers=OPS, json=one(plan="paid"))).status_code == 201
            caps = (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()
            assert caps["paid_accounts"] == ["acme", account] and caps["revision"] == 1 and caps["source"] == "admin"
            assert await api.rows() == [(NEW, account, False, "u9")]

            newbie = await api.browser(NEW, name="Nina Newbie")
            session = (await newbie.get("/api/auth/session")).json()
            assert (session["signed_in"], session["email"]) == (True, NEW)
            # their own account: a run of Alice's (account t1) is invisible to them, and theirs is invisible to Alice
            alices = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            assert (await newbie.get(f"/api/runs/{alices}")).status_code == 404
            mine = await newbie.post("/api/sessions/" + new_id("session") + "/runs", headers=SAFE,
                                     json={"input": "hello", "request_key": new_id("key")})
            assert mine.status_code == 202, mine.text
            assert (await newbie.get(f"/api/runs/{mine.json()['run_id']}")).status_code == 200
            assert (await api.client.get(f"/api/runs/{mine.json()['run_id']}", headers=ALICE)).status_code == 404
            # they are not an operator, whatever the grant says
            assert (await newbie.get(PEOPLE)).status_code == 404 and (await newbie.get("/api/admin/system")).status_code == 404
            # the kernel knows them as the API does
            kernel_view = await api.kernel.composer._authority.current("t1", account, account)
            assert kernel_view is not None and kernel_view == await api.authenticator.current("t1", account, account)
            assert kernel_view.principal.scopes == frozenset({"text.read"}) and kernel_view.client_staff is False

            # remove: their NEXT request authenticates nothing, and the paid list no longer holds them
            removed = await api.client.delete(f"{PEOPLE}/{pid(NEW)}", headers=OPS)
            assert removed.status_code == 204 and removed.content == b""
            assert (await newbie.get(f"/api/runs/{mine.json()['run_id']}")).status_code == 401
            assert (await newbie.get("/api/auth/session")).json()["signed_in"] is False
            assert await api.rows() == []
            assert (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()["paid_accounts"] == ["acme"]
            assert await api.kernel.composer._authority.current("t1", account, account) is None
            assert await api.authenticator.current("t1", account, account) is None
            # invited again: the same account, the old cookie does not come back to life, a new sign in does
            assert (await api.client.post(PEOPLE, headers=OPS, json=one())).json()["account"] == account
            assert (await newbie.get("/api/auth/session")).json()["signed_in"] is False
            again = await api.browser(NEW)
            assert (await again.get(f"/api/runs/{mine.json()['run_id']}")).status_code == 200, "same account, same runs"
            assert (await stranger.get("/api/auth/session")).json()["signed_in"] is True, "another person's session is untouched"
            assert (await api.client.delete(f"{PEOPLE}/{pid(NEW)}", headers=OPS)).status_code == 204
            assert (await api.client.delete(f"{PEOPLE}/{pid(NEW)}", headers=OPS)).status_code == 404

    run(root, scenario())


def test_the_panels_people_survive_a_restart_and_a_row_for_a_file_email_never_wins(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def first() -> None:
        async with served(api_db, tmp, root) as api:
            assert (await api.client.post(PEOPLE, headers=OPS, json=one(admin=True))).status_code == 201

    async def second() -> None:
        settings = dataclasses.replace(settings_for(api_db, tmp, root), client_id="t1")
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http, \
                bootstrap(settings, secrets=secrets_for()) as host:
            async with host.engine.begin() as conn:   # a row for an address the FILE also names (written outside the routes)
                await conn.execute(text("INSERT INTO google_invites (client_id, tenant_id, email, account, admin, invited_by, "
                                        "invited_at) VALUES ('t1', '*', :e, 'u-planted-file-email', true, 'x', now())"),
                                   {"e": RITA["email"]})
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                registry = kernel.identity
                assert registry[NEW].operator is not None, "loaded from the table at start, admin flag included"
                member = registry.member(RITA["email"])
                assert member.source == "deployment" and member.admin is False and member.account == "t1", "the file wins"
                authenticator = await authenticator_for(kernel)
                assert authenticator.registry is registry is kernel.identity
            async with host.engine.begin() as conn:
                await conn.execute(text("DELETE FROM google_invites"))

    run(root, first())
    run(root, second())


def test_the_admin_flag_of_a_panel_person_takes_effect_at_once_in_both_directions(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            assert (await api.client.post(PEOPLE, headers=OPS, json=one())).status_code == 201
            newbie = await api.browser(NEW)
            account = invite_account(NEW)
            assert (await newbie.get("/api/admin/system")).status_code == 404
            promoted = await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json={"admin": True})
            assert promoted.status_code == 200 and promoted.json()["admin"] is True, promoted.text
            assert (await newbie.get("/api/admin/system")).status_code == 200, "the same cookie, no new sign in"
            assert (await newbie.get(PEOPLE)).status_code == 200
            operator = await api.kernel.composer._authority.current("t1", "t1", account)   # acts as the deployment's operator
            assert operator is not None and "operator" in operator.principal.scopes and operator.client_staff is False
            assert operator == await api.authenticator.current("t1", "t1", account)
            assert await api.rows() == [(NEW, account, True, "u9")]
            demoted = await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json={"admin": False})
            assert demoted.status_code == 200 and demoted.json()["admin"] is False
            assert (await newbie.get("/api/admin/system")).status_code == 404, "and off again at once"
            assert await api.kernel.composer._authority.current("t1", "t1", account) is None
            assert (await newbie.get("/api/auth/session")).json()["signed_in"] is True, "still signed in as themselves"

    run(root, scenario())


def test_self_removal_and_self_demotion_are_refused_and_another_admin_can_do_both(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            assert (await api.client.post(PEOPLE, headers=OPS, json=one(admin=True))).status_code == 201
            newbie, boss = await api.browser(NEW), await api.browser(BOSS["email"])
            before = await api.written()
            refused(await newbie.delete(f"{PEOPLE}/{pid(NEW)}", headers=SAFE), 409, "self")
            refused(await newbie.patch(f"{PEOPLE}/{pid(NEW)}", headers=SAFE, json={"admin": False}), 409, "self")
            refused(await boss.delete(f"{PEOPLE}/{pid(BOSS['email'])}", headers=SAFE), 409, "self")
            refused(await boss.patch(f"{PEOPLE}/{pid(BOSS['email'])}", headers=SAFE, json={"admin": False}), 409, "self")
            assert await api.written() == before
            # an admin may still edit their own plan, and another admin may remove them
            assert (await newbie.patch(f"{PEOPLE}/{pid(NEW)}", headers=SAFE, json={"plan": "paid"})).json()["plan"] == "paid"
            assert (await boss.patch(f"{PEOPLE}/{pid(NEW)}", headers=SAFE, json={"admin": False})).status_code == 200
            assert (await boss.delete(f"{PEOPLE}/{pid(NEW)}", headers=SAFE)).status_code == 204
            assert (await newbie.get("/api/auth/session")).json()["signed_in"] is False

    run(root, scenario())


def test_deployment_entries_are_read_only_but_their_plan_is_editable(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            before = await api.written()
            for body in ({"admin": True}, {"admin": False}, {"admin": True, "plan": "paid"}):
                refused(await api.client.patch(f"{PEOPLE}/{pid(RITA['email'])}", headers=OPS, json=body), 409, "set_by_deployment")
            refused(await api.client.delete(f"{PEOPLE}/{pid(RITA['email'])}", headers=OPS), 409, "set_by_deployment")
            assert await api.written() == before
            paid = await api.client.patch(f"{PEOPLE}/{pid(RITA['email'])}", headers=OPS, json={"plan": "paid"})
            assert paid.status_code == 200 and (paid.json()["plan"], paid.json()["source"]) == ("paid", "deployment")
            caps = (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()
            assert caps["paid_accounts"] == ["acme", "t1"] and caps["updated_by"] == "u9" and caps["revision"] == 1
            assert (await api.client.get(PEOPLE, headers=OPS)).json()["people"][1]["plan"] == "paid"
            # a repeat is a no-op (no new revision), and back to trial takes the account off the list again
            again = await api.client.patch(f"{PEOPLE}/{pid(RITA['email'])}", headers=OPS, json={"plan": "paid"})
            assert again.status_code == 200
            assert (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()["revision"] == 1
            back = await api.client.patch(f"{PEOPLE}/{pid(RITA['email'])}", headers=OPS, json={"plan": "trial"})
            assert back.json()["plan"] == "trial"
            assert (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()["paid_accounts"] == ["acme"]
            refused(await api.client.patch(f"{PEOPLE}/{pid('nobody@example.com')}", headers=OPS, json={"plan": "paid"}), 404, "not_found")
            refused(await api.client.delete(f"{PEOPLE}/{pid('nobody@example.com')}", headers=OPS), 404, "not_found")
            refused(await api.client.patch(f"{PEOPLE}/caf%C3%A9", headers=OPS, json={"plan": "paid"}), 404, "not_found")

    run(root, scenario())


def test_a_plan_change_goes_through_the_caps_save_so_a_stale_revision_is_409_and_writes_nothing(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            assert (await api.client.post(PEOPLE, headers=OPS, json=one())).status_code == 201
            read_at = (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()["revision"]
            assert read_at == 0
            # someone else saves the caps in between (the caps page)
            caps = (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()
            body = {k: caps[k] for k in ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")}
            body.update(per_run=None, task_runs_max=None)   # The caps page always carries the two run limits
            assert (await api.client.put("/api/admin/budget-caps", headers=OPS, json={**body, "trial_day": TRIAL + 1})).status_code == 200
            before = await api.written()
            stale = await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json={"plan": "paid", "revision": read_at})
            refused(stale, 409, "stale")
            assert await api.written() == before
            fresh = await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json={"plan": "paid", "revision": 1})
            assert fresh.status_code == 200 and fresh.json()["plan"] == "paid"
            caps = (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()
            assert caps["revision"] == 2 and invite_account(NEW) in caps["paid_accounts"] and caps["trial_day"] == TRIAL + 1
            # a stale revision on the invite: nothing, not even the invite row, is written
            before = await api.written()
            refused(await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json={"plan": "trial", "revision": 1}), 409, "stale")
            assert await api.written() == before and (await api.client.get(
                "/api/admin/budget-caps", headers=OPS)).json()["revision"] == 2

    run(root, scenario())


def test_bad_addresses_bad_bodies_and_duplicates_are_refused_with_nothing_written(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            assert (await api.client.post(PEOPLE, headers=OPS, json=one())).status_code == 201
            before = await api.written()
            bad_emails = ["", "   ", "nobody", "a@b@c", "@example.com", "a@", "ｒｉｔａ@example.com", "café@example.com",
                          "Kelvin@example.com", "has space@example.com", "a" * 250 + "@example.com", 17, None, ["a@b.c"]]
            for email in bad_emails:
                refused(await api.client.post(PEOPLE, headers=OPS, json=one(email=email)), 422, "invalid")
            for bad in ({"plan": "gold"}, {"plan": None}, {"admin": "yes"}, {"admin": 1}, {"surprise": True}):
                refused(await api.client.post(PEOPLE, headers=OPS, json=one(bad)), 422, "invalid")
            for raw in (b"{not json", b"[1]", b"null", b"\xff\xfe"):
                refused(await api.client.post(PEOPLE, headers={**OPS, "Content-Type": "application/json"}, content=raw),
                        422, "invalid")
            # duplicates: the panel's person (also with another case and spacing) and a deployment person
            for email in (NEW, NEW.upper(), f"  {NEW}  ", RITA["email"], BOSS["email"].upper()):
                refused(await api.client.post(PEOPLE, headers=OPS, json=one(email=email)), 409, "exists")
            for bad in ({"plan": "gold"}, {"admin": "yes"}, {"surprise": 1}, {"revision": -1}, {"revision": True}, {"plan": None}):
                refused(await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json=bad), 422, "invalid")
            refused(await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers={**OPS, "Content-Type": "application/json"},
                                           content=b"{no"), 422, "invalid")
            assert await api.written() == before
            ok = await api.client.post(PEOPLE, headers=OPS, json={"email": "  Mixed.Case@Example.COM "})
            assert ok.status_code == 201 and ok.json()["email"] == "mixed.case@example.com"
            assert (ok.json()["plan"], ok.json()["admin"]) == ("trial", False), "plan and admin default to trial and no"

    run(root, scenario())


def test_inviting_is_off_without_an_invite_grant_and_the_list_still_shows_the_file(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp, grant=None)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            listing = (await api.client.get(PEOPLE, headers=OPS)).json()
            assert listing["invites_enabled"] is False and [p["email"] for p in listing["people"]] == [BOSS["email"], RITA["email"]]
            before = await api.written()
            refused(await api.client.post(PEOPLE, headers=OPS, json=one()), 409, "invites_off")
            refused(await api.client.post(PEOPLE, headers=OPS, json=one(email="")), 409, "invites_off")
            assert await api.written() == before
            # the file's people can still have a plan
            assert (await api.client.patch(f"{PEOPLE}/{pid(RITA['email'])}", headers=OPS, json={"plan": "paid"})).status_code == 200

    run(root, scenario())


def test_without_identity_google_the_list_is_empty_and_inviting_is_off(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            assert (await api.client.get(PEOPLE, headers=OPS)).json() == {"invites_enabled": False, "people": []}
            refused(await api.client.post(PEOPLE, headers=OPS, json=one()), 409, "invites_off")
            refused(await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json={"plan": "paid"}), 404, "not_found")
            assert (await api.client.get("/api/admin/system", headers=OPS)).json()["google_signin"] is False

    run(root, scenario())


# --- cookie changes need the host's own Origin -----------------------------------------------------------------------------


def test_a_cookie_authenticated_change_without_the_hosts_origin_is_refused_and_writes_nothing(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            before = await api.written()
            foreign = {"Origin": "https://evil.example"}
            lookalike = {"Origin": ORIGIN + ".evil.example"}
            for headers in ({}, foreign, lookalike, {"Origin": "null"}):
                for method, path, body in (("POST", PEOPLE, one()), ("PATCH", f"{PEOPLE}/{pid(RITA['email'])}", {"plan": "paid"}),
                                           ("DELETE", f"{PEOPLE}/{pid(RITA['email'])}", None)):
                    answer = await boss.request(method, path, headers=headers, **({} if body is None else {"json": body}))
                    assert answer.status_code == 401, (method, headers, answer.text)
                assert (await boss.get(PEOPLE, headers=headers)).status_code == 200, "a read needs no Origin"
            assert await api.written() == before
            assert (await boss.post(PEOPLE, headers=SAFE, json=one())).status_code == 201
            assert (await api.client.delete(f"{PEOPLE}/{pid(NEW)}", headers={**OPS, **foreign})).status_code == 204, "a token needs none"

    run(root, scenario())


# --- models and system ------------------------------------------------------------------------------------------------------


def test_models_lists_every_role_with_prices_in_usd_per_million_tokens_and_the_judge_is_the_files(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")

    def edit(deploy: dict[str, Any]) -> None:
        provider = deploy["providers"]["anthropic"]
        main = provider["models"]["claude-sonnet-4-6"]
        main.update(window=200_000, max_output=64_000,
                    prices={"currency": "USD", "input": 800_000, "output": 4_000_000, "cache_read": 80_000, "cache_write": 1_000_000})
        for name, window, output, prices in (
                ("small-model", 128_000, 1, {"currency": "USD", "input": 20_000, "output": 0, "cache_read": 0, "cache_write": 0}),
                ("euro-model", 4096, 512, {"currency": "EUR", "input": 20_000, "output": 0, "cache_read": 0, "cache_write": 0}),
                ("backup-model", 900_000, 128_000, {"currency": "USD", "input": 2_000_000, "output": 12_000_000, "cache_read": 200_000,
                                                    "cache_write": 2_500_000})):
            row = copy.deepcopy(main)
            row.update(window=window, max_output=output, prices=prices)
            provider["models"][name] = row
        deploy["roles"] = {"judge": "anthropic:euro-model"}

    root = people_client(tmp, extra=edit)

    def roles(raw: dict[str, Any]) -> None:
        raw["models"]["summarizer"] = {"model": "anthropic:small-model", "max_output_tokens": 500}
        # 02.52 / the main role's fallback chain (the brain's since the owner's order of 2026-11-18) is shown after its row
        raw["models"]["main"]["fallback"] = ["anthropic:backup-model"]

    edit_yaml(root / "agent.yaml", roles)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            shown = await api.client.get("/api/admin/models", headers=OPS)
            assert shown.status_code == 200
            body = shown.json()
            assert set(body) == {"source", "models"} and body["source"] == "deploy file"
            assert [(row["role"], row["fallback"]) for row in body["models"]] == [("main", 0), ("main", 1), ("summarizer", 0),
                                                                                    ("judge", 0)]
            for row in body["models"]:
                assert set(row) == {"role", "fallback", "provider", "model", "input_usd_per_mtok", "output_usd_per_mtok",
                                    "cache_read_usd_per_mtok", "cache_write_usd_per_mtok", "window", "max_output"}
            main, backup, summarizer, judge = body["models"]
            # micro-USD per million tokens -> USD per million tokens
            assert main == {"role": "main", "fallback": 0, "provider": "anthropic", "model": "claude-sonnet-4-6",
                            "input_usd_per_mtok": 0.8, "output_usd_per_mtok": 4.0, "cache_read_usd_per_mtok": 0.08,
                            "cache_write_usd_per_mtok": 1.0, "window": 200_000, "max_output": 64_000}
            # the fallback: its own row's prices and limits, never the main model's
            assert backup == {"role": "main", "fallback": 1, "provider": "anthropic", "model": "backup-model",
                              "input_usd_per_mtok": 2.0, "output_usd_per_mtok": 12.0, "cache_read_usd_per_mtok": 0.2,
                              "cache_write_usd_per_mtok": 2.5, "window": 900_000, "max_output": 128_000}
            assert (summarizer["model"], summarizer["input_usd_per_mtok"], summarizer["output_usd_per_mtok"],
                    summarizer["window"], summarizer["max_output"]) == ("small-model", 0.02, 0.0, 128_000, 1)
            # the judge is the deploy file's `roles.judge`; a price in another currency is null, never a wrong USD figure
            assert (judge["provider"], judge["model"], judge["window"], judge["max_output"]) == ("anthropic", "euro-model", 4096, 512)
            assert [judge[k] for k in ("input_usd_per_mtok", "output_usd_per_mtok", "cache_read_usd_per_mtok",
                                       "cache_write_usd_per_mtok")] == [None] * 4

    run(root, scenario())


def test_models_without_a_judge_role_in_the_file_shows_the_main_model_as_the_judge(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            rows = (await api.client.get("/api/admin/models", headers=OPS)).json()["models"]
            assert [(r["role"], r["model"]) for r in rows] == [("main", "claude-sonnet-4-6"), ("judge", "claude-sonnet-4-6")]
            assert (rows[0]["input_usd_per_mtok"], rows[0]["output_usd_per_mtok"]) == (0.4, 2.0)

    run(root, scenario())


def test_system_reports_versions_health_and_configured_yes_or_no_never_a_secret(api_db, tmp_path_factory, monkeypatch) -> None:
    tmp = tmp_path_factory.mktemp("people")
    sha = "0123456789abcdef0123456789abcdef01234567"
    monkeypatch.setenv("AGENTOGAMI_ENGINE_COMMIT", sha)

    def edit(deploy: dict[str, Any]) -> None:
        deploy["capabilities"] = {"web": {"api_key": {"secret": "web_key"}, "base_url": {"secret": "web_url"}}}

    root = people_client(tmp, extra=edit)

    async def scenario() -> None:
        from agentogami import __version__
        from agentogami.contracts import CONTRACTS_VERSION
        async with served(api_db, tmp, root) as api:
            shown = await api.client.get("/api/admin/system", headers=OPS)
            assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
            body = shown.json()
            assert set(body) == {"version", "contracts_version", "healthy", "google_signin", "web_search", "knowledge_embeddings", "brain_skills",
                                 "keys_missing"}
            assert body["version"] == sha[:8] and __version__ not in body["version"] and body["contracts_version"] == CONTRACTS_VERSION
            assert body["healthy"] is True and body["google_signin"] is True
            assert body["web_search"] is True, "both web secrets resolve"
            assert all(isinstance(body[k], bool) for k in ("healthy", "google_signin", "web_search", "knowledge_embeddings"))
            raw = shown.text
            for secret in (*PLANTED.values(), GOOGLE_ID, GOOGLE_SECRET[:8], "GOCSPX", "planted"):
                assert secret not in raw, "a secret value, or a piece of one, is in the response"
            for secret in PLANTED.values():   # nor a length or any number derived from one
                assert str(len(secret)) not in json.dumps({k: v for k, v in body.items() if isinstance(v, (int, float))
                                                          and not isinstance(v, bool)})

    run(root, scenario())


def test_system_says_no_for_a_secret_that_does_not_resolve_or_is_a_placeholder(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")

    def edit(deploy: dict[str, Any]) -> None:
        deploy["capabilities"] = {"web": {"api_key": {"secret": "web_key"}, "base_url": {"secret": "web_url"}}}

    root = people_client(tmp, extra=edit)

    async def scenario() -> None:
        values = {token_variable(name): value for name, value in TOKENS.items()}
        values[variable_for(SecretRef(secret="google_client_id"))] = GOOGLE_ID
        values[variable_for(SecretRef(secret="google_client_secret"))] = GOOGLE_SECRET
        values[variable_for(SecretRef(secret="web_key"))] = "changeme"   # a placeholder is not configured
        # `web_url` is not set at all: the resolver's not-configured answer
        async with served(api_db, tmp, root, secrets=key_secrets(**values)) as api:
            body = (await api.client.get("/api/admin/system", headers=OPS)).json()
            assert body["web_search"] is False and body["google_signin"] is True
            assert "changeme" not in json.dumps(body)

    run(root, scenario())


# --- review of the admin batch, round 1 ----------------------------------------------------------------------------------------


def test_a_person_is_addressed_by_an_opaque_id_never_by_the_address_and_no_log_line_holds_an_email(
        api_db, tmp_path_factory, caplog) -> None:
    import logging

    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)
    caplog.set_level(logging.DEBUG)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            made = (await api.client.post(PEOPLE, headers=OPS, json=one())).json()
            listed = {p["email"]: p for p in (await api.client.get(PEOPLE, headers=OPS)).json()["people"]}
            for email, person in listed.items():
                assert person["id"] == person_id(email) and re.fullmatch(r"[0-9a-f]{16}", person["id"]), email
                assert person["shadowed"] is False
            assert made["id"] == pid(NEW) and NEW not in made["id"]
            # the address is not a path: PATCH and DELETE by email are a plain 404, nothing written
            before = await api.written()
            for path in (NEW, RITA["email"], NEW.upper()):
                refused(await api.client.patch(f"{PEOPLE}/{path}", headers=OPS, json={"plan": "paid"}), 404, "not_found")
                assert (await api.client.delete(f"{PEOPLE}/{path}", headers=OPS)).status_code == 404
            assert (await api.client.delete(f"{PEOPLE}/x%2Fy@example.com", headers=OPS)).status_code == 404
            assert await api.written() == before
            # the failing paths: no credential (401), a non-operator (404), an unknown id (404), a bad id
            boss = await api.browser(BOSS["email"])
            noise = [await api.client.patch(f"{PEOPLE}/{made['id']}", json={"plan": "paid"}),
                     await api.client.delete(f"{PEOPLE}/{made['id']}", headers=ALICE),
                     await api.client.delete(f"{PEOPLE}/{pid('nobody@example.com')}", headers=OPS),
                     await boss.delete(f"{PEOPLE}/{made['id']}", headers={"Origin": "https://evil.example"})]
            assert [r.status_code for r in noise] == [401, 404, 404, 401]
            assert (await api.client.delete(f"{PEOPLE}/{made['id']}", headers=OPS)).status_code == 204
            ours = [r for r in caplog.records if r.name.startswith("agentogami")]
            assert any("API request refused" in r.getMessage() for r in ours), "the 401 lines are in the log to be checked"
            for line in ours:   # the 401/404 lines, the writer's lines, the registry's: not one holds an address
                text = line.getMessage()
                assert "@" not in text and "example.com" not in text, text
                assert not any(name in text for name in ("newbie", "rita", "boss")), text
            # control: an address in the path IS what the 401 line would log, so the check above can see one
            caplog.clear()
            assert (await api.client.patch(f"{PEOPLE}/{NEW}", json={"plan": "paid"})).status_code == 401
            assert any(NEW in r.getMessage() for r in caplog.records if r.name.startswith("agentogami")), \
                "the control line holds the address: the check above would have caught one"

    run(root, scenario())


def test_an_address_with_a_slash_or_other_unsafe_character_is_refused_at_invite(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            before = await api.written()
            for email in ("a/b@example.com", "a?b@example.com", "a#b@example.com", "a b@example.com", "a\tb@example.com",
                          "a'b@example.com", 'a"b@example.com', "a;b@example.com", "a\\b@example.com", "a@exa mple.com",
                          "a@localhost", "a@example..", "a@-.", "<a>@example.com"):
                refused(await api.client.post(PEOPLE, headers=OPS, json=one(email=email)), 422, "invalid")
            assert await api.written() == before
            for email in ("first.last+tag@example.co.uk", "a_b%c-d@sub-domain.example.com"):
                assert (await api.client.post(PEOPLE, headers=OPS, json=one(email=email))).status_code == 201, email

    run(root, scenario())


def test_a_revision_without_a_plan_is_refused_and_writes_nothing(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            assert (await api.client.post(PEOPLE, headers=OPS, json=one())).status_code == 201
            before = await api.written()
            for body in ({"revision": 0}, {"revision": 7, "admin": True}):
                refused(await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json=body), 422, "invalid")
            assert await api.written() == before
            assert (await api.client.patch(f"{PEOPLE}/{pid(NEW)}", headers=OPS, json={"plan": "paid", "revision": 0})).status_code == 200

    run(root, scenario())


def test_a_panel_row_the_file_shadows_is_listed_marked_logged_once_and_removable_and_never_comes_back_unlisted(
        api_db, tmp_path_factory, caplog) -> None:
    import logging

    tmp = tmp_path_factory.mktemp("people")
    bob = {"email": "bob@example.com", "account": "t1", "user": "bob", "scopes": ["text.read"], "roles": [], "client_staff": False}
    root = people_client(tmp)
    shadowed_id, account = pid(bob["email"]), invite_account(bob["email"])
    caplog.set_level(logging.WARNING)

    def with_bob(deploy: dict[str, Any]) -> None:
        deploy["identity"]["google"]["allow"].append(bob)

    async def first_run() -> None:   # the panel invites bob (admin), the file does not name him yet
        async with served(api_db, tmp, root) as api:
            assert (await api.client.post(PEOPLE, headers=OPS, json=one(email=bob["email"], admin=True, plan="paid"))).status_code == 201

    async def second_run() -> None:   # DevOps adds bob to the file; the old panel row is still in the table
        async with served(api_db, tmp, root, clean=False) as api:
            listed = (await api.client.get(PEOPLE, headers=OPS)).json()["people"]
            rows = [p for p in listed if p["id"] == shadowed_id]
            assert [(p["source"], p["shadowed"], p["admin"], p["account"]) for p in rows] == [
                ("deployment", False, False, "t1"), ("panel", True, True, account)], rows
            assert all(set(p) == PERSON_KEYS for p in rows) and rows[1]["plan"] == "paid" and rows[1]["invited_by"] == "u9"
            assert len([r for r in caplog.records if "shadowed" in r.getMessage()]) == 1, "one warning per shadowed row"
            warning = [r.getMessage() for r in caplog.records if "shadowed" in r.getMessage()][0]
            assert account in warning and bob["email"] not in warning and "bob" not in warning
            # he is the FILE's bob: signed in he is the file's principal (not admin), the row grants nothing
            bobs = await api.browser(bob["email"])
            assert (await bobs.get("/api/admin/system")).status_code == 404
            # the file's person cannot be removed or changed (admin), but the stale row can be deleted by the same id
            refused(await api.client.patch(f"{PEOPLE}/{shadowed_id}", headers=OPS, json={"admin": True}), 409, "set_by_deployment")
            assert (await api.client.delete(f"{PEOPLE}/{shadowed_id}", headers=OPS)).status_code == 204
            again = (await api.client.get(PEOPLE, headers=OPS)).json()["people"]
            assert [(p["source"], p["shadowed"]) for p in again if p["id"] == shadowed_id] == [("deployment", False)]
            assert await api.rows("SELECT email FROM google_invites WHERE email = 'bob@example.com' AND removed_at IS NULL") == []
            assert (await api.client.get("/api/admin/budget-caps", headers=OPS)).json()["paid_accounts"] == ["acme"], "off the paid list"
            assert (await bobs.get("/api/auth/session")).json()["signed_in"] is True, "the file's person keeps their session"
            assert (await api.client.delete(f"{PEOPLE}/{shadowed_id}", headers=OPS)).status_code == 409, "now only the file's person"

    async def third_run() -> None:   # the same, but the file entry is removed BEFORE the row is deleted: the row is visible, not silent
        async with served(api_db, tmp, root, clean=False) as api:
            listed = {p["id"]: p for p in (await api.client.get(PEOPLE, headers=OPS)).json()["people"]}
            assert shadowed_id in listed and listed[shadowed_id]["source"] == "panel" and listed[shadowed_id]["admin"] is True
            assert listed[shadowed_id]["shadowed"] is False, "no longer shadowed: a normal panel person, and listed"
            assert (await api.client.delete(f"{PEOPLE}/{shadowed_id}", headers=OPS)).status_code == 204
            assert shadowed_id not in {p["id"] for p in (await api.client.get(PEOPLE, headers=OPS)).json()["people"]}

    run(root, first_run())
    edit_yaml(root / "deploy" / "dev.yaml", with_bob)
    run(root, second_run())
    # the row came back as a hidden admin in the scenario the review described: put it back, drop bob from the file, restart
    async def reseed() -> None:
        async with served(api_db, tmp, root, clean=False) as api:
            async with api.host.engine.begin() as conn:
                await conn.execute(text("INSERT INTO google_invites (client_id, tenant_id, email, account, admin, invited_by, "
                                        "invited_at) VALUES ('t1', '*', :e, :a, true, 'u9', now()) "
                                        "ON CONFLICT (client_id, email) DO UPDATE SET removed_at = NULL, admin = true"),
                                   {"e": bob["email"], "a": account})   # (the removal above keeps its row, marked)
    run(root, reseed())
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["identity"]["google"].update(
        allow=[p for p in deploy["identity"]["google"]["allow"] if p["email"] != bob["email"]]))
    run(root, third_run())


def test_two_concurrent_admin_changes_to_one_person_leave_the_registry_equal_to_the_database(api_db, tmp_path_factory) -> None:
    import asyncio

    tmp = tmp_path_factory.mktemp("people")
    root = people_client(tmp)

    class SlowAfterCommit:
        """Wraps the host's unit of work: the FIRST unit's commit is followed by a pause before its caller goes on, so that
        without a lock the second change commits AND reaches the registry before the first one does."""

        def __init__(self, real: Any) -> None:
            self.real, self.armed = real, False

        def __call__(self, scope: Any) -> Any:
            unit, slow = self.real(scope), self.armed
            self.armed = False
            outer = self

            class Wrapped:
                async def __aenter__(self_inner) -> Any:
                    return await unit.__aenter__()

                async def __aexit__(self_inner, *exc: Any) -> Any:
                    result = await unit.__aexit__(*exc)
                    if slow:
                        await asyncio.sleep(0.4)
                    return result

            return Wrapped()

        def __getattr__(self, name: str) -> Any:
            return getattr(self.real, name)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            made = (await api.client.post(PEOPLE, headers=OPS, json=one())).json()
            path = f"{PEOPLE}/{made['id']}"
            slow = SlowAfterCommit(api.host.units)
            object.__setattr__(api.host, "units", slow)
            try:
                slow.armed = True   # the next unit (the first change's) is the slow one
                first = asyncio.create_task(api.client.patch(path, headers=OPS, json={"admin": True}))
                await asyncio.sleep(0.15)   # the first change has committed and is paused
                middle = await api.client.patch(path, headers=OPS, json={"admin": True})
                second = await api.client.patch(path, headers=OPS, json={"admin": False})
                done = await first
            finally:
                object.__setattr__(api.host, "units", slow.real)
            assert done.status_code == middle.status_code == second.status_code == 200, (done.text, middle.text, second.text)
            in_db = (await api.rows("SELECT admin FROM google_invites"))[0][0]
            in_registry = api.kernel.identity.member(NEW).admin
            assert in_registry == in_db, "the registry equals the database after two concurrent changes"
            # and a burst of alternating changes
            results = await asyncio.gather(*(api.client.patch(path, headers=OPS, json={"admin": i % 2 == 0}) for i in range(12)))
            assert all(r.status_code == 200 for r in results)
            assert api.kernel.identity.member(NEW).admin == (await api.rows("SELECT admin FROM google_invites"))[0][0]
            account = invite_account(NEW)
            operator = await api.kernel.composer._authority.current("t1", "t1", account)
            assert (operator is not None) == in_registry or (operator is not None) == api.kernel.identity.member(NEW).admin

    run(root, scenario())
