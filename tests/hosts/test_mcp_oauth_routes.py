"""Item C2: the sign-in routes of a client-added MCP server: start (a card button), the callback (the server's redirect) and
the card's status. Contract-first and offline: the OAuth world is `tests/hosts/mcp_oauth_fakes.py`; the app is a small FastAPI
app over the real router, a fake authenticator and a fake custody that locks like a row.

Each refusal is an attack case: a state or PKCE mismatch, a replay, an expired or forged flow, another person's browser, a second
start that voids the first, a changed declaration, a private address, a cross-origin start, and a token anywhere it must not be."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI

from agentogami import client_mcp
from agentogami.hosts import mcp_oauth as oauth
from agentogami.hosts.mcp_oauth_routes import FLOW_COOKIE, mcp_oauth_router
from tests.hosts.mcp_oauth_fakes import MCP, Authenticator, Clock, Service, World

ORIGIN = "https://studio.example"
from tests.hosts.mcp_oauth_fakes import ALICE, BOB


def declaration(name="crm", owner="alice", **kw):
    return client_mcp.declaration_of(name=name, url=MCP, owner={"client_id": "c1", "tenant_id": "t1", "subject_id": owner},
                                     auth_kind="oauth", **kw)


class Rig:
    def __init__(self, *, world=None, declarations=None, origin=ORIGIN, allow_private=False, cimd=True):
        self.world, self.auth, self.service, self.clock = world or World(), Authenticator(), Service(), Clock()
        self.declarations = {("alice", "crm"): declaration()} if declarations is None else declarations

        def find(owner, name):
            found = self.declarations.get((owner[2], name))
            return None if found is None else ("module", found)
        self.app = FastAPI()
        self.app.include_router(mcp_oauth_router(self.auth, service=self.service, find=find, origin=origin, allow_private=allow_private,
                                                 client_factory=self.world.client, clock=self.clock,
                                                 **({} if cimd is None else {"cimd": cimd})))        # None: the router's own default
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://studio.example",
                                      follow_redirects=False)

    async def start(self, who="alice", name="crm", return_to=None, **headers):
        return await self.http.post(f"/api/mcp-oauth/{name}/start", headers={"x-user": who, "origin": ORIGIN, **headers},
                                    **({} if return_to is None else {"json": {"return_to": return_to}}))

    async def callback(self, query, cookies=None):
        # cookies are sent by hand: the jar of one browser is the dict a test passes
        return await self.http.get("/api/mcp-oauth/callback", params=query,
                                   headers={"cookie": "; ".join(f"{k}={v}" for k, v in (cookies or {}).items())})

    async def sign_in_start(self, who="alice", name="crm", return_to=None):
        """Start, then play the browser: the authorization server issues a code for the challenge. -> (query, cookies)"""
        response = await self.start(who, name, return_to)
        assert response.status_code == 200, response.text
        address = urlparse(response.json()["authorize_url"])
        query = {k: v[0] for k, v in parse_qs(address.query).items()}
        code = self.world.new_code(query["code_challenge"])
        return {"code": code, "state": query["state"]}, {FLOW_COOKIE: response.cookies[FLOW_COOKIE]}, response


def go(coro):
    return asyncio.run(coro)


def test_a_signed_in_person_starts_a_sign_in_and_the_callback_finishes_it_without_a_token_in_any_response(caplog):
    async def scenario():
        rig = Rig()
        caplog.set_level(logging.DEBUG)
        query, cookies, started = await rig.sign_in_start()
        assert started.json()["authorize_url"].startswith("https://auth.example/authorize?")
        cookie = started.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=lax" in cookie and "secure" in cookie and "path=/api/mcp-oauth" in cookie
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()["state"] == "pending"
        done = await rig.callback(query, cookies)
        assert done.status_code == 302 and done.headers["location"] == "/?mcp_signin=ok&server=crm"
        status = (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()
        assert status["state"] == "ready" and status["can_sign_in"] is True
        everything = json.dumps([started.text, started.headers.items().__repr__(), done.headers.items().__repr__(), status])
        grant = json.loads(rig.service.vault(ALICE, "mcp_crm_oauth").text)
        assert grant["access"].startswith("access-") and grant["refresh"].startswith("refresh-")
        for secret in (grant["access"], grant["refresh"]):
            assert secret not in everything and secret not in caplog.text
        assert query["code"] not in everything       # (the one-time code is in the test client's own request log, which is not ours)
        assert "verifier" not in caplog.text
    go(scenario())


def test_a_callback_whose_state_is_not_the_one_in_the_browsers_flow_is_refused_and_exchanges_nothing():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        answer = await rig.callback({**query, "state": "another-state"}, cookies)
        assert answer.headers["location"] == "/?mcp_signin=flow&server=crm" or answer.headers["location"].startswith("/?mcp_signin=flow")
        assert not [f for f in rig.world.token_forms if f["grant_type"] == "authorization_code"]
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()["state"] == "pending"
    go(scenario())


@pytest.mark.parametrize("break_cookie", [
    lambda c: {},                                                    # no flow cookie at all (a link sent to someone else)
    lambda c: {FLOW_COOKIE: c[FLOW_COOKIE][:-3] + "AAA"},           # a forged signature
    lambda c: {FLOW_COOKIE: "x." + c[FLOW_COOKIE].split(".", 1)[1]},   # a tampered body
    lambda c: {FLOW_COOKIE: "garbage"}])
def test_a_callback_without_a_genuine_flow_cookie_is_refused(break_cookie):
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        answer = await rig.callback(query, break_cookie(cookies))
        assert "mcp_signin=flow" in answer.headers["location"]
        assert not [f for f in rig.world.token_forms if f["grant_type"] == "authorization_code"]
    go(scenario())


def test_another_persons_browser_cannot_finish_a_sign_in_it_did_not_start():
    async def scenario():
        rig = Rig(declarations={("alice", "crm"): declaration(), ("bob", "crm"): declaration(owner="bob")})
        a_query, a_cookies, _ = await rig.sign_in_start("alice")
        b_query, b_cookies, _ = await rig.sign_in_start("bob")
        # Bob is sent Alice's link: his browser carries HIS flow cookie, whose state is not the link's
        answer = await rig.callback(a_query, b_cookies)
        assert "mcp_signin=flow" in answer.headers["location"]
        assert oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)["status"] == "pending"
        assert rig.service.vaults.get(("bob", "mcp_crm_oauth")) is not None and oauth.parse(rig.service.vault(BOB, "mcp_crm_oauth").text)["status"] == "pending"
        # each finishes only their own
        assert "mcp_signin=ok" in (await rig.callback(a_query, a_cookies)).headers["location"]
        assert oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)["status"] == "ready"
        assert oauth.parse(rig.service.vault(BOB, "mcp_crm_oauth").text)["status"] == "pending"
        assert "mcp_signin=ok" in (await rig.callback(b_query, b_cookies)).headers["location"]
    go(scenario())


def test_a_person_cannot_sign_in_to_a_server_that_is_another_persons_or_not_oauth():
    async def scenario():
        rig = Rig(declarations={("alice", "crm"): declaration(),
                                ("alice", "keyed"): client_mcp.declaration_of(name="keyed", url=MCP, owner={"client_id": "c1", "tenant_id": "t1", "subject_id": "alice"})})
        assert (await rig.start("bob", "crm")).status_code == 404                    # Alice's server: Bob does not see it
        assert (await rig.start("alice", "keyed")).status_code == 404               # a key server has no sign-in
        assert (await rig.start("alice", "nothing")).status_code == 404
        assert (await rig.http.post("/api/mcp-oauth/crm/start", headers={"origin": ORIGIN})).status_code == 401   # nobody
        assert rig.world.log == []                                                  # nothing was contacted
    go(scenario())


def test_a_start_from_another_site_is_refused():
    async def scenario():
        rig = Rig()
        assert (await rig.start(origin="https://evil.example")).status_code == 403
        assert (await rig.http.post("/api/mcp-oauth/crm/start", headers={"x-user": "alice"})).status_code == 403    # no Origin
        assert rig.world.log == []
    go(scenario())


def test_a_flow_state_works_once_and_a_replayed_callback_is_refused():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        assert "mcp_signin=ok" in (await rig.callback(query, cookies)).headers["location"]
        before = len(rig.world.token_forms)
        assert "mcp_signin=flow" in (await rig.callback(query, cookies)).headers["location"]
        assert len(rig.world.token_forms) == before
    go(scenario())


def test_an_expired_flow_is_refused():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        rig.clock.now += 601
        assert "mcp_signin=flow" in (await rig.callback(query, cookies)).headers["location"]
        assert not [f for f in rig.world.token_forms if f["grant_type"] == "authorization_code"]
    go(scenario())


def test_a_second_start_voids_the_first_flow():
    async def scenario():
        rig = Rig()
        first, first_cookies, _ = await rig.sign_in_start()
        second, second_cookies, _ = await rig.sign_in_start()
        assert "mcp_signin=flow" in (await rig.callback(first, first_cookies)).headers["location"]
        assert "mcp_signin=ok" in (await rig.callback(second, second_cookies)).headers["location"]
    go(scenario())


def test_a_person_who_lost_access_during_the_sign_in_gets_no_grant():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        rig.auth.removed.add("alice")
        assert "mcp_signin=" in (await rig.callback(query, cookies)).headers["location"]
        assert oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)["status"] == "pending"
        assert not [f for f in rig.world.token_forms if f["grant_type"] == "authorization_code"]
    go(scenario())


def test_a_server_changed_during_the_sign_in_does_not_get_the_old_servers_grant():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        rig.declarations[("alice", "crm")] = declaration(scope="read write")      # the server's scope changed meanwhile
        answer = await rig.callback(query, cookies)
        assert "mcp_signin=changed" in answer.headers["location"]
        assert not [f for f in rig.world.token_forms if f["grant_type"] == "authorization_code"]
    go(scenario())


def test_the_servers_own_refusal_or_cancel_ends_the_sign_in_in_plain_words_and_never_echoes_the_query():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        answer = await rig.callback({"state": query["state"], "error": "access_denied", "error_description": "<script>x</script>"}, cookies)
        assert answer.headers["location"] == "/?mcp_signin=cancelled&server=crm" and "script" not in answer.headers["location"]
        assert not [f for f in rig.world.token_forms if f["grant_type"] == "authorization_code"]
        query, cookies, _ = await rig.sign_in_start()
        assert "mcp_signin=" in (await rig.callback({"state": query["state"]}, cookies)).headers["location"]       # no code
        assert "mcp_signin=" in (await rig.callback({"code": "x" * 5000, "state": query["state"]}, cookies)).headers["location"]
    go(scenario())


def test_a_private_address_metadata_is_refused_on_the_platform_at_start_and_nothing_is_stored():
    async def scenario():
        rig = Rig(world=World(token_endpoint="https://10.0.0.5/token"))
        answer = await rig.start()
        assert answer.status_code == 422 and answer.json()["code"] == "insecure" and "10.0.0.5" not in answer.text
        assert FLOW_COOKIE not in answer.cookies and ("alice", "mcp_crm_oauth") not in rig.service.vaults
        assert not any("10.0.0.5" in u for _, u in rig.world.log)
    go(scenario())


def test_a_server_that_offers_no_registration_is_told_to_use_a_key():
    async def scenario():
        rig = Rig(world=World(registration=False))
        answer = await rig.start()
        assert answer.status_code == 422 and answer.json()["code"] == "no_registration" and "key" in answer.json()["message"]
    go(scenario())


def test_a_host_without_a_public_address_cannot_sign_in_and_says_to_use_a_key():
    async def scenario():
        rig = Rig(origin=None)
        answer = await rig.start()
        assert answer.status_code == 409 and answer.json()["code"] == "no_public_origin" and "key" in answer.json()["message"]
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()["can_sign_in"] is False
        assert rig.world.log == []
    go(scenario())


def test_the_status_is_the_persons_own_and_never_holds_a_token():
    async def scenario():
        rig = Rig()
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()["state"] == "signed_out"
        query, cookies, _ = await rig.sign_in_start()
        await rig.callback(query, cookies)
        status = await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})
        assert set(status.json()) == {"state", "host", "can_sign_in", "scope"} and status.json()["host"] == "mcp.example"
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "bob"})).status_code == 404
        rig.service.vault(ALICE, "mcp_crm_oauth").text = rig.service.vault(ALICE, "mcp_crm_oauth").text.replace('"bind"', '"bnd"')   # a damaged grant
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()["state"] == "signed_out"
    go(scenario())


@pytest.mark.parametrize("value,expected", [
    ("https://app.example", "https://app.example"), ("https://app.example:8443", "https://app.example:8443"),
    ("http://127.0.0.1:8080", "http://127.0.0.1:8080"), ("http://localhost:3000", "http://localhost:3000"),
    ("http://app.example", None), ("https://app.example/path", None), ("https://user@app.example", None),
    ("https://app.example?x=1", None), ("ftp://app.example", None), ("", None), (None, None), ("app.example", None),
    ("https://app.example/", "https://app.example")])
def test_a_delivered_hosts_public_address_is_one_plain_origin_or_none(value, expected):
    from agentogami.hosts.mcp_oauth_routes import public_origin_of
    google = SimpleNamespace(public_origin="https://studio.example")
    assert public_origin_of(SimpleNamespace(google=google), {"AGENTOGAMI_PUBLIC_ORIGIN": "https://other.example"}) == "https://studio.example"
    environ = {} if value is None else {"AGENTOGAMI_PUBLIC_ORIGIN": value}
    assert public_origin_of(SimpleNamespace(google=None), environ) == expected


def test_the_person_comes_back_to_the_page_they_started_from_and_never_to_another_site():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start(return_to="/workspaces/ws_1?tab=chat")
        assert (await rig.callback(query, cookies)).headers["location"] == "/workspaces/ws_1?tab=chat&mcp_signin=ok&server=crm"
        for bad in ("//evil.example/x", "https://evil.example", "/\\evil.example", "/api/credentials", "javascript:alert(1)", "/a\r\nb"):
            query, cookies, _ = await rig.sign_in_start(return_to=bad)
            assert (await rig.callback(query, cookies)).headers["location"] == "/?mcp_signin=ok&server=crm", bad
        rig2 = Rig()
        query, cookies, _ = await rig2.sign_in_start(return_to="/workspaces/ws_1")
        query["state"] = "wrong"
        assert (await rig2.callback(query, cookies)).headers["location"].startswith("/?mcp_signin=flow")    # a refused flow trusts no return_to
    go(scenario())


# ---- review round --------------------------------------------------------------------------------------------------------------

def _cookie_body(cookie):
    import base64
    body = cookie.split(".", 1)[0]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def test_the_pkce_verifier_is_in_custody_and_never_in_the_flow_cookie():
    async def scenario():
        rig = Rig()
        query, cookies, started = await rig.sign_in_start()
        cookie = cookies[FLOW_COOKIE]
        verifier = oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)["verifier"]
        assert len(verifier) >= 43 and verifier not in cookie and verifier not in json.dumps(_cookie_body(cookie))
        assert set(_cookie_body(cookie)) == {"state", "owner", "name", "return_to", "exp"}
        assert verifier not in started.text and verifier not in str(started.headers.items())
        assert "mcp_signin=ok" in (await rig.callback(query, cookies)).headers["location"]
        assert "verifier" not in oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)       # gone with the finished flow
    go(scenario())


def test_signing_in_again_and_abandoning_it_leaves_the_working_grant_working():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        await rig.callback(query, cookies)
        working = oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)
        await rig.sign_in_start()                                                  # "Sign in again", then the person walks away
        status = (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()
        assert status["state"] == "ready"
        kept = oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)
        assert kept["access"] == working["access"] and kept["refresh"] == working["refresh"] and kept["next"]["status"] == "pending"
        # finishing the new flow replaces the tokens, and only then
        query, cookies, _ = await rig.sign_in_start()
        await rig.callback(query, cookies)
        done = oauth.parse(rig.service.vault(ALICE, "mcp_crm_oauth").text)
        assert done["access"] != working["access"] and "next" not in done and working["refresh"] not in rig.service.vault(ALICE, "mcp_crm_oauth").text
    go(scenario())


def test_a_link_from_another_site_cannot_clear_a_sign_in_that_is_under_way():
    async def scenario():
        rig = Rig()
        query, cookies, _ = await rig.sign_in_start()
        for bad_cookies, bad_query in (({}, query), ({FLOW_COOKIE: "garbage"}, query), (cookies, {**query, "state": "not-ours"}),
                                       ({FLOW_COOKIE: cookies[FLOW_COOKIE][:-3] + "AAA"}, query)):
            answer = await rig.callback(bad_query, bad_cookies)
            assert "mcp_signin=flow" in answer.headers["location"] and "set-cookie" not in answer.headers   # nothing is cleared
        done = await rig.callback(query, cookies)                                  # the real answer still works afterwards
        assert "mcp_signin=ok" in done.headers["location"] and "max-age=0" in done.headers["set-cookie"].lower()
    go(scenario())


def test_start_is_limited_per_person_with_google_sign_ins_numbers():
    from agentogami.hosts import google_signin
    async def scenario():
        rig = Rig(declarations={("alice", "crm"): declaration(), ("bob", "crm"): declaration(owner="bob")})
        for _ in range(google_signin.HITS_PER_ADDRESS):
            assert (await rig.start("alice")).status_code == 200
        limited = await rig.start("alice")
        assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1 and limited.json()["code"] == "rate_limited"
        assert (await rig.start("bob")).status_code == 200                           # another person has their own allowance
        rig.clock.now += google_signin.HITS_WINDOW_S + 1
        assert (await rig.start("alice")).status_code == 200
    go(scenario())


# ---- item C3: Client ID Metadata Documents ------------------------------------------------------------------------------

DOCUMENT = "/api/mcp-oauth/client-metadata.json"


def test_the_client_metadata_document_is_served_without_a_sign_in_and_names_itself_and_holds_no_secret():
    async def scenario():
        rig = Rig()
        answer = await rig.http.get(DOCUMENT)                                   # no x-user header: nobody is signed in
        assert answer.status_code == 200 and answer.headers["content-type"].startswith("application/json")
        assert answer.json() == {"client_id": ORIGIN + DOCUMENT, "client_name": "agentogami", "redirect_uris": [ORIGIN + "/api/mcp-oauth/callback"],
                                 "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                                 "token_endpoint_auth_method": "none"}
        assert str(rig.http.base_url).rstrip("/") + DOCUMENT == answer.json()["client_id"]
        assert "set-cookie" not in answer.headers and "secret" not in answer.text.lower().replace("client_secret_", "")
        assert rig.world.log == []
    go(scenario())


@pytest.mark.parametrize("origin", [None, "http://localhost:8000"])
def test_there_is_no_client_metadata_document_on_a_platform_without_an_https_public_address(origin):
    async def scenario():
        assert (await Rig(origin=origin).http.get(DOCUMENT)).status_code == 404
    go(scenario())


def test_a_cimd_server_is_signed_in_to_with_our_document_as_the_client_and_no_registration_call():
    async def scenario():
        rig = Rig(world=World(cimd=True))
        query, cookies, started = await rig.sign_in_start()
        assert parse_qs(urlparse(started.json()["authorize_url"]).query)["client_id"] == [ORIGIN + DOCUMENT]
        assert rig.world.registrations == []
        assert (await rig.callback(query, cookies)).headers["location"] == "/?mcp_signin=ok&server=crm"
        grant = json.loads(rig.service.vault(ALICE, "mcp_crm_oauth").text)
        assert grant["client"]["id"] == ORIGIN + DOCUMENT and grant["client"]["registration"] == "cimd"
        assert rig.world.token_forms[0]["client_id"] == ORIGIN + DOCUMENT
    go(scenario())


def test_a_server_without_cimd_is_still_registered_by_dcr_through_the_route():
    async def scenario():
        rig = Rig(world=World(cimd=False))
        query, cookies, started = await rig.sign_in_start()
        assert len(rig.world.registrations) == 1
        assert parse_qs(urlparse(started.json()["authorize_url"]).query)["client_id"] == ["client-1"]
    go(scenario())


def test_over_http_on_the_platform_a_cimd_server_gets_dcr_not_a_document():
    async def scenario():
        rig = Rig(world=World(cimd=True), origin="http://localhost:8000")
        answer = await rig.start(origin="http://localhost:8000")
        assert answer.status_code == 200
        assert len(rig.world.registrations) == 1
        assert parse_qs(urlparse(answer.json()["authorize_url"]).query)["client_id"] == ["client-1"]
    go(scenario())


# ---- item C3: a server that refuses our document is registered by DCR on the next sign-in, and never looped on ----------

def _grant(rig):
    return json.loads(rig.service.vault(ALICE, "mcp_crm_oauth").text)


async def _refused_start(rig):
    """A CIMD start, then the token exchange refuses our client. -> the callback's answer"""
    query, cookies, started = await rig.sign_in_start()
    assert parse_qs(urlparse(started.json()["authorize_url"]).query)["client_id"] == [ORIGIN + DOCUMENT]
    return await rig.callback(query, cookies)


def test_a_cimd_refusal_at_the_token_exchange_is_remembered_and_the_next_sign_in_registers_by_dcr():
    async def scenario():
        rig = Rig(world=World(cimd=True, refuse_cimd="invalid_client"))
        answer = await _refused_start(rig)
        assert answer.headers["location"] == "/?mcp_signin=cimd_refused&server=crm"
        text = rig.service.vault(ALICE, "mcp_crm_oauth").text
        assert _grant(rig)["cimd_refused"] is True and "verifier" not in text and "state_hash" not in text and "access" not in text
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()["state"] == "needs_sign_in"
        assert rig.world.registrations == []
        query, cookies, started = await rig.sign_in_start()                 # the person clicks Sign in again
        assert parse_qs(urlparse(started.json()["authorize_url"]).query)["client_id"] == ["client-1"] and len(rig.world.registrations) == 1
        assert (await rig.callback(query, cookies)).headers["location"] == "/?mcp_signin=ok&server=crm"
        ready = _grant(rig)
        assert ready["status"] == "ready" and ready["client"]["registration"] == "dcr" and ready["cimd_refused"] is True
        query, cookies, started = await rig.sign_in_start()                 # and every later one: never back to the refused document
        assert parse_qs(urlparse(started.json()["authorize_url"]).query)["client_id"] == ["client-1"] and len(rig.world.registrations) == 2
    go(scenario())


def test_a_cimd_refusal_leaves_a_working_grant_working():
    async def scenario():
        rig = Rig(world=World(cimd=True))
        query, cookies, _ = await rig.sign_in_start()
        await rig.callback(query, cookies)
        working = _grant(rig)["access"]
        rig.world.options["refuse_cimd"] = "unauthorized_client"
        assert (await _refused_start(rig)).headers["location"] == "/?mcp_signin=cimd_refused&server=crm"
        after = _grant(rig)
        assert after["access"] == working and after["cimd_refused"] is True and "next" not in after
        assert (await rig.http.get("/api/mcp-oauth/crm", headers={"x-user": "alice"})).json()["state"] == "ready"
    go(scenario())


@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client"])
def test_a_server_that_turns_our_document_away_at_the_authorization_page_is_remembered_too(error):
    async def scenario():
        rig = Rig(world=World(cimd=True))
        query, cookies, _ = await rig.sign_in_start()
        answer = await rig.callback({"state": query["state"], "error": error}, cookies)
        assert answer.headers["location"] == "/?mcp_signin=cimd_refused&server=crm"
        assert _grant(rig)["cimd_refused"] is True and "verifier" not in rig.service.vault(ALICE, "mcp_crm_oauth").text
        _, _, started = await rig.sign_in_start()
        assert parse_qs(urlparse(started.json()["authorize_url"]).query)["client_id"] == ["client-1"]
    go(scenario())


def test_an_ordinary_cancel_or_a_refusal_of_a_registered_client_is_not_remembered_as_a_cimd_refusal():
    async def scenario():
        rig = Rig(world=World(cimd=True))
        query, cookies, _ = await rig.sign_in_start()
        assert (await rig.callback({"state": query["state"], "error": "access_denied"}, cookies)).headers["location"] == "/?mcp_signin=cancelled&server=crm"
        assert "cimd_refused" not in _grant(rig)
        rig = Rig(world=World(cimd=False))
        query, cookies, _ = await rig.sign_in_start()                       # registered by DCR: invalid_client is not about a document
        assert (await rig.callback({"state": query["state"], "error": "invalid_client"}, cookies)).headers["location"] == "/?mcp_signin=cancelled&server=crm"
        assert "cimd_refused" not in _grant(rig)
    go(scenario())


def test_a_forged_callback_cannot_plant_a_cimd_refusal():
    async def scenario():
        rig = Rig(world=World(cimd=True))
        await rig.sign_in_start()
        answer = await rig.callback({"state": "not-the-state", "error": "invalid_client"}, {})
        assert answer.headers["location"].startswith("/?mcp_signin=flow")
        assert "cimd_refused" not in _grant(rig)
    go(scenario())


# ---- item C3, review: CIMD only when the operator says the origin is reachable; a flow that never came back; iss; refresh ----

def test_by_default_cimd_is_never_used_and_no_document_is_served():
    async def scenario():
        rig = Rig(world=World(cimd=True), cimd=None)                            # the router with no setting given
        assert (await rig.http.get(DOCUMENT)).status_code == 404
        _, _, started = await rig.sign_in_start()
        assert parse_qs(urlparse(started.json()["authorize_url"]).query)["client_id"] == ["client-1"] and len(rig.world.registrations) == 1
        rig = Rig(world=World(cimd=True), cimd=False)
        assert (await rig.http.get(DOCUMENT)).status_code == 404 and (await rig.sign_in_start())[2].status_code == 200
        assert len(rig.world.registrations) == 1
    go(scenario())


@pytest.mark.parametrize("environ,expected", [({}, False), ({"AGENTOGAMI_MCP_CIMD": "1"}, True), ({"AGENTOGAMI_MCP_CIMD": "0"}, False),
                                              ({"AGENTOGAMI_MCP_CIMD": "true"}, False), ({"AGENTOGAMI_MCP_CIMD": ""}, False)])
def test_the_operator_setting_that_allows_cimd_is_exactly_one(environ, expected):
    from agentogami.hosts.mcp_oauth_routes import cimd_allowed
    assert cimd_allowed(environ) is expected


def test_a_cimd_sign_in_that_never_comes_back_is_followed_by_a_dcr_sign_in_and_every_one_after_it():
    async def scenario():
        rig = Rig(world=World(cimd=True))
        first = await rig.start()                                              # the browser lands on the server's error page: no callback
        assert parse_qs(urlparse(first.json()["authorize_url"]).query)["client_id"] == [ORIGIN + DOCUMENT] and rig.world.registrations == []
        query, cookies, second = await rig.sign_in_start()                     # the person clicks Sign in again
        assert parse_qs(urlparse(second.json()["authorize_url"]).query)["client_id"] == ["client-1"] and len(rig.world.registrations) == 1
        assert _grant(rig)["cimd_refused"] is True and "verifier" not in json.dumps({k: v for k, v in _grant(rig).items() if k != "verifier"})
        assert (await rig.callback(query, cookies)).headers["location"] == "/?mcp_signin=ok&server=crm"
        ready = _grant(rig)
        assert ready["status"] == "ready" and ready["client"]["registration"] == "dcr" and ready["cimd_refused"] is True
        _, _, third = await rig.sign_in_start()
        assert parse_qs(urlparse(third.json()["authorize_url"]).query)["client_id"] == ["client-1"] and len(rig.world.registrations) == 2
    go(scenario())


def test_a_cimd_flow_that_never_came_back_beside_a_working_grant_is_remembered_too():
    async def scenario():
        rig = Rig(world=World(cimd=True))
        query, cookies, _ = await rig.sign_in_start()
        await rig.callback(query, cookies)                                      # signed in with the document
        await rig.start()                                                       # signing in again: never comes back
        await rig.start()                                                       # and again
        assert len(rig.world.registrations) == 1
        grant = _grant(rig)
        assert grant["status"] == "ready" and grant["cimd_refused"] is True and grant["next"]["client"]["registration"] == "dcr"
        await rig.start()
        assert len(rig.world.registrations) == 2
    go(scenario())


def test_the_error_callback_applies_the_issuer_check_before_it_remembers_anything():
    async def scenario():
        rig = Rig(world=World(cimd=True, iss_param=True))
        for issuer in (None, "https://evil.example", {"iss": "https://auth.example/"}):
            query, cookies, _ = await rig.sign_in_start()
            extra = issuer if isinstance(issuer, dict) else ({} if issuer is None else {"iss": issuer})
            answer = await rig.callback({"state": query["state"], "error": "invalid_client", **extra}, cookies)
            if extra.get("iss", "").rstrip("/") == "https://auth.example":
                assert answer.headers["location"] == "/?mcp_signin=cimd_refused&server=crm"
                assert _grant(rig)["cimd_refused"] is True
            else:
                assert answer.headers["location"] == "/?mcp_signin=cancelled&server=crm"
                assert "cimd_refused" not in _grant(rig)
    go(scenario())


def test_a_cimd_sign_in_the_person_cancelled_on_the_servers_page_is_not_read_as_one_that_never_came_back():
    async def scenario():
        rig = Rig(world=World(cimd=True))
        query, cookies, _ = await rig.sign_in_start()
        assert (await rig.callback({"state": query["state"], "error": "access_denied"}, cookies)).headers["location"].endswith("cancelled&server=crm")
        _, _, again = await rig.sign_in_start()                                  # the server did call back: the document is not blamed
        assert parse_qs(urlparse(again.json()["authorize_url"]).query)["client_id"] == [ORIGIN + DOCUMENT] and rig.world.registrations == []
        assert "cimd_refused" not in _grant(rig)
    go(scenario())
