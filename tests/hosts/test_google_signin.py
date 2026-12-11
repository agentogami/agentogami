"""Studio's invite-only "Continue with Google" (`hosts/google_signin.py`, `hosts/auth.py`, `compose/deploy.py`).

Contract-first and offline: Google's token endpoint is an `httpx.MockTransport`; the app is a small FastAPI app over the real
`Authenticator` and the real Google router, so what is proved is the sign-in's own behaviour, not a kernel's. Each refusal
of is an attack case here: a forged, replayed, expired or foreign flow; a bad token or claims; a verified email that
was not invited; an open redirect; a cross-site change under the session cookie; a removed invitation.

"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import PolicySpec, Principal, SecretErrorKind, SecretRef, SecretUnavailable, SpecRejected
from agentogami.hosts import google_signin
from agentogami.hosts.api import bearer, session_off_router
from agentogami.hosts.auth import Authenticator, GoogleRefused, TokenRefused, Unauthorized
from agentogami.hosts.delivery_limits import RateLimiter
from agentogami.hosts.google_signin import (FLOW_COOKIE, FLOW_SECONDS, MAX_SESSIONS_PER_PERSON, SESSION_COOKIE, auth_router,
                                            safe_return)
from agentogami.hosts.owner_access import SESSION_TTL_S
from agentogami.kernel.compose import GoogleSpec, IdentitySpec, TokenSpec, load_deploy
from agentogami.kernel.policy.consume import SELF_TEST_ACTOR_PREFIX
from wiring_harness import copy_client, edit_yaml

CLIENT_ID = "test-client-0123456789.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-test-secret-0001-abcdefghij"
ORIGIN = "https://app.example.test"
LOCAL = "http://127.0.0.1:8080"
OWNER = "owner@example.com"
TOKEN = "akt-owner-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4"
CODE = "auth-code-secret-1234"
ACCESS = "google-access-token-secret"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeGoogle:
    """The token endpoint: answers with an ID token whose claims a test chooses."""

    def __init__(self) -> None:
        self.claims: dict[str, Any] = {}
        self.status = 200
        self.body: Any = None  # a raw reply that replaces the ID token's
        self.raises: Exception | None = None
        self.requests: list[dict[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.raises is not None:
            raise self.raises
        assert str(request.url) == "https://oauth2.googleapis.com/token"
        form = parse_qs(request.content.decode())
        self.requests.append({k: v[0] for k, v in form.items()})
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "invalid_grant"})
        if self.body is not None:
            return httpx.Response(200, content=self.body)

        def part(data: Any) -> str:
            return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

        token = part({"alg": "RS256"}) + "." + part(self.claims) + ".c2ln"
        return httpx.Response(200, json={"id_token": token, "access_token": ACCESS})


class _Secrets:
    def __init__(self, **values: str) -> None:
        self.values = {"google_client_id": CLIENT_ID, "google_client_secret": CLIENT_SECRET, **values}

    async def resolve(self, ref: SecretRef) -> Any:
        return SimpleNamespace(reveal=lambda: self.values[ref.secret])


def allow_entry(email: str = OWNER, account: str = "owner", user: str = "owner", **more: Any) -> dict[str, Any]:
    return {"email": email, "account": account, "user": user, "scopes": ["text.read", "tasks.write"],
            "roles": ["client"], "client_staff": True, **more}


def google_spec(*allow: dict[str, Any], origin: str = ORIGIN, **more: Any) -> GoogleSpec:
    return GoogleSpec.model_validate({
        "client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
        "public_origin": origin, "allow": list(allow or [allow_entry()]), **more})


def policy() -> PolicySpec:
    return PolicySpec()


def authenticator(spec: GoogleSpec | None, google: FakeGoogle, clock: Clock, tokens: tuple[TokenSpec, ...] = (),
                  secrets: Any = None) -> Authenticator:
    return asyncio.run(Authenticator.resolve(
        tokens, secrets=secrets or _Secrets(owner_token=TOKEN), client_id="c1", policy=policy(), google=spec,
        google_transport=httpx.MockTransport(google.handler), google_clock=clock))


def owner_token() -> TokenSpec:
    return TokenSpec(token=SecretRef(secret="owner_token"), account="owner", user="owner",
                     scopes=("text.read", "tasks.write"), roles=("client",), client_staff=True)


def app_for(auth: Authenticator, calls: list[str] | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(session_off_router() if auth.google is None else auth_router(auth.google))
    calls = [] if calls is None else calls

    @app.get("/api/whoami")
    async def whoami(principal: Principal = Depends(bearer(auth))):
        return {"tenant": principal.tenant_id, "subject": principal.subject_id, "scopes": sorted(principal.scopes)}

    @app.post("/api/change")
    async def change(principal: Principal = Depends(bearer(auth))):
        calls.append(principal.subject_id)
        return {"subject": principal.subject_id}

    @app.get("/api/events")
    async def events(principal: Principal = Depends(bearer(auth, allow_query_token=True))):
        return {"subject": principal.subject_id}

    return app


class Setup:
    """One host: the fake Google, the clock, the authenticator, the app and a client at `origin`."""

    def __init__(self, spec: GoogleSpec | None = None, tokens: tuple[TokenSpec, ...] = (),
                 origin: str = ORIGIN) -> None:
        self.google = FakeGoogle()
        self.clock = Clock()
        self.spec = spec if spec is not None else google_spec(origin=origin)
        self.auth = authenticator(self.spec, self.google, self.clock, tokens)
        self.calls: list[str] = []
        self.app = app_for(self.auth, self.calls)
        self.origin = origin
        self.client = self.new_client()

    def new_client(self) -> TestClient:
        return TestClient(self.app, base_url=self.origin, follow_redirects=False)

    @property
    def cookie_name(self) -> str:
        return f"__Host-{SESSION_COOKIE}" if self.origin.startswith("https") else SESSION_COOKIE

    def begin(self, return_to: str | None = "/projects", client: TestClient | None = None) -> dict[str, str]:
        client = client or self.client
        response = client.get("/api/auth/google/start", params={} if return_to is None else {"return_to": return_to})
        assert response.status_code == 302, response.status_code
        return {k: v[0] for k, v in parse_qs(urlparse(response.headers["location"]).query).items()}

    def finish(self, query: dict[str, str], client: TestClient | None = None, *, state: str | None = None,
               **claims: Any) -> httpx.Response:
        client = client or self.client
        self.google.claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "exp": self.clock.now + 300,
                              "iat": self.clock.now - 5, "nonce": query["nonce"], "sub": "google-sub-1", "email": OWNER, "email_verified": True,
                              "name": "Olive Owner"} | claims
        self.google.claims = {k: v for k, v in self.google.claims.items() if v is not ...}  # `...` drops a claim
        return client.get("/api/auth/google/callback",
                          params={"code": CODE, "state": query["state"] if state is None else state})

    def sign_in(self, client: TestClient | None = None, **claims: Any) -> httpx.Response:
        return self.finish(self.begin(client=client), client, **claims)


def refused_with(response: httpx.Response, code: str) -> None:
    assert response.status_code == 302 and response.headers["location"] == f"/?signin_error={code}"
    assert not any(SESSION_COOKIE in header for header in response.headers.get_list("set-cookie")), "a session was made"
    flow = [h for h in response.headers.get_list("set-cookie") if h.startswith(FLOW_COOKIE)]
    assert flow and "Max-Age=0" in flow[0], "the flow cookie was not cleared"


@pytest.fixture
def host() -> Setup:
    return Setup()


# --- the start ----------------------------------------------------------------------------------------------------------


def test_start_sends_the_browser_to_google_with_pkce_state_and_nonce(host: Setup) -> None:
    response = host.client.get("/api/auth/google/start", params={"return_to": "/projects"})
    location = urlparse(response.headers["location"])
    query = {k: v[0] for k, v in parse_qs(location.query).items()}
    assert response.status_code == 302 and (location.scheme, location.netloc) == ("https", "accounts.google.com")
    assert query["client_id"] == CLIENT_ID and query["redirect_uri"] == ORIGIN + "/api/auth/google/callback"
    assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) == 43
    assert query["scope"] == "openid email profile" and query["prompt"] == "select_account"
    assert query["response_type"] == "code" and query["state"] and query["nonce"]
    assert CLIENT_SECRET not in response.headers["location"]
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{FLOW_COOKIE}=") and "HttpOnly" in cookie and f"Max-Age={FLOW_SECONDS}" in cookie
    assert "SameSite=lax" in cookie and "Path=/api/auth/google" in cookie and "Secure" in cookie
    assert response.headers["cache-control"] == "no-store"


def test_the_redirect_uri_is_the_configured_origin_never_the_request_host(host: Setup) -> None:
    response = host.client.get("/api/auth/google/start", headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"})
    assert parse_qs(urlparse(response.headers["location"]).query)["redirect_uri"] == [ORIGIN + "/api/auth/google/callback"]


def test_a_local_http_origin_sets_no_secure_flag_and_the_bare_session_name() -> None:
    local = Setup(origin=LOCAL)
    assert "Secure" not in local.client.get("/api/auth/google/start").headers["set-cookie"]
    response = local.sign_in()
    session = [h for h in response.headers.get_list("set-cookie") if h.startswith(f"{SESSION_COOKIE}=")]
    assert len(session) == 1 and "Secure" not in session[0] and "HttpOnly" in session[0] and "SameSite=strict" in session[0]


# --- the callback ---------------------------------------------------------------------------------------------------------


def test_a_good_sign_in_makes_a_session_for_the_invited_person_and_clears_the_flow(host: Setup) -> None:
    response = host.sign_in()
    assert response.status_code == 302 and response.headers["location"] == "/projects"
    jar = response.headers.get_list("set-cookie")
    session = next(h for h in jar if h.startswith(f"__Host-{SESSION_COOKIE}="))
    for part in ("HttpOnly", "SameSite=strict", "Path=/", "Secure", f"Max-Age={SESSION_TTL_S}"):
        assert part in session, part
    assert "Domain" not in session
    assert any(h.startswith(FLOW_COOKIE) and "Max-Age=0" in h for h in jar)
    sent = host.google.requests[0]
    assert sent["grant_type"] == "authorization_code" and sent["code"] == CODE and sent["client_secret"] == CLIENT_SECRET
    assert sent["code_verifier"] and sent["redirect_uri"] == ORIGIN + "/api/auth/google/callback"
    assert sent["client_id"] == CLIENT_ID
    who = host.client.get("/api/whoami")
    assert who.status_code == 200 and (who.json()["tenant"], who.json()["subject"]) == ("owner", "owner")
    assert who.json()["scopes"]  # the grant is the entry's
    info = host.client.get("/api/auth/session")
    assert info.json() == {"google": True, "signed_in": True, "email": OWNER, "name": "Olive Owner", "team": False, "role": "owner",
                           "team_owner_email": None, "operator": False}   # Additive fields
    assert info.headers["cache-control"] == "no-store"


def test_the_email_is_matched_in_lowercase(host: Setup) -> None:
    assert host.sign_in(email="Owner@Example.COM").headers["location"] == "/projects"


def test_a_session_token_is_random_and_only_its_digest_is_held(host: Setup) -> None:
    host.sign_in()
    token = host.client.cookies.get(f"__Host-{SESSION_COOKIE}")
    other = host.new_client()
    host.sign_in(client=other)
    assert token != other.cookies.get(f"__Host-{SESSION_COOKIE}") and len(token) >= 43
    assert token not in repr(host.auth.google._sessions) and token not in repr(host.auth.google.__dict__)


def test_a_verified_email_that_was_not_invited_gets_no_session(host: Setup, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        response = host.sign_in(email="stranger@example.com", sub="stranger")
    refused_with(response, "not_invited")
    assert host.client.get("/api/whoami").status_code == 401
    assert host.client.get("/api/auth/session").json()["signed_in"] is False
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("agentogami"))
    assert "not_invited" in ours and "stranger" not in ours


def test_a_wrong_state_or_a_missing_flow_cookie_is_refused_before_google_is_asked(host: Setup) -> None:
    query = host.begin()
    refused_with(host.finish(query, state="forged-state"), "google_flow")
    host.client.cookies.clear()
    refused_with(host.finish(query), "google_flow")
    assert host.google.requests == []


def test_a_replayed_flow_is_refused_and_google_is_not_asked_twice(host: Setup) -> None:
    query = host.begin()
    cookie = host.client.cookies.get(FLOW_COOKIE, path="/api/auth/google")
    assert host.finish(query).headers["location"] == "/projects"
    host.client.cookies.clear()
    host.client.cookies.set(FLOW_COOKIE, cookie, path="/api/auth/google")  # the same cookie, replayed
    refused_with(host.finish(query), "google_flow")
    assert len(host.google.requests) == 1
    assert host.client.get("/api/whoami").status_code == 401


def test_a_flow_that_took_too_long_is_refused(host: Setup) -> None:
    query = host.begin()
    host.clock.now += FLOW_SECONDS + 1
    refused_with(host.finish(query), "google_flow")
    assert host.google.requests == []


def test_a_flow_cookie_with_a_tampered_signature_or_body_is_refused(host: Setup) -> None:
    query = host.begin()
    cookie = host.client.cookies.get(FLOW_COOKIE, path="/api/auth/google")
    body, signature = cookie.rsplit(".", 1)
    forged_body = base64.urlsafe_b64encode(json.dumps(
        {**json.loads(base64.urlsafe_b64decode(body + "==")), "return_to": "/admin", "exp": 9_999_999_999}
    ).encode()).rstrip(b"=").decode()
    for forged in (body + "." + signature[:-2] + ("AA" if signature[-2:] != "AA" else "BB"), forged_body + "." + signature,
                   body + ".", "." + signature):
        host.client.cookies.clear()
        host.client.cookies.set(FLOW_COOKIE, forged, path="/api/auth/google")
        refused_with(host.finish(query), "google_flow")
    assert host.google.requests == []


def test_another_process_cannot_use_a_flow_cookie_signed_with_another_key() -> None:
    first, second = Setup(), Setup()
    query = first.begin()
    cookie = first.client.cookies.get(FLOW_COOKIE, path="/api/auth/google")
    second.client.cookies.set(FLOW_COOKIE, cookie, path="/api/auth/google")
    refused_with(second.finish(query), "google_flow")  # a restart voids the flows under way


@pytest.mark.parametrize("state", ["café", "☃☃", "\U0001f600"])
def test_a_non_ascii_state_is_refused_without_a_500(host: Setup, state: str) -> None:
    host.begin()
    response = host.client.get("/api/auth/google/callback", params={"code": "c", "state": state})
    refused_with(response, "google_flow")
    assert host.google.requests == []


@pytest.mark.parametrize("cookie", ["café.café", "☃", "abc.☃", ".", "a.b.c", "bad"])
def test_an_odd_flow_cookie_is_refused_without_a_500(host: Setup, cookie: str) -> None:
    query = host.begin()
    host.client.cookies.clear()
    raw = [(b"cookie", FLOW_COOKIE.encode() + b"=" + cookie.encode("utf-8"))]  # raw bytes: the client would refuse to encode
    response = host.client.get("/api/auth/google/callback", params={"code": "c", "state": query["state"]}, headers=raw)
    refused_with(response, "google_flow")


def test_an_oversize_code_or_state_is_refused(host: Setup) -> None:
    query = host.begin()
    refused_with(host.client.get("/api/auth/google/callback", params={"code": "c" * 5000, "state": query["state"]}),
                 "google_refused")
    refused_with(host.client.get("/api/auth/google/callback", params={"code": "c", "state": "s" * 5000}), "google_flow")
    assert host.google.requests == []


@pytest.mark.parametrize("claims,code", [
    ({"nonce": "not-the-nonce"}, "google_flow"),
    ({"nonce": ...}, "google_flow"),
    ({"nonce": 12345}, "google_flow"),
    ({"nonce": "café"}, "google_flow"),
    ({"iss": "https://evil.example"}, "google_refused"),
    ({"iss": ...}, "google_refused"),
    ({"iss": ["https://accounts.google.com"]}, "google_refused"),
    ({"aud": "someone-else.apps.googleusercontent.com"}, "google_refused"),
    ({"aud": ["someone-else", "another"]}, "google_refused"),
    ({"aud": [CLIENT_ID, "another"]}, "google_refused"),  # several audiences and no `azp` naming us
    ({"aud": [CLIENT_ID, "another"], "azp": "another"}, "google_refused"),
    ({"azp": "another"}, "google_refused"),  # `azp` names a client that is not this one
    ({"iat": ...}, "google_flow"),
    ({"iat": "now"}, "google_flow"),
    ({"iat": 4_000_000_000}, "google_flow"),  # issued far ahead of our clock
    ({"aud": ...}, "google_refused"),
    ({"exp": -1}, "google_flow"),
    ({"exp": "9999999999"}, "google_flow"),
    ({"exp": True}, "google_flow"),
    ({"exp": float("nan")}, "google_flow"),
    ({"exp": ...}, "google_flow"),
    ({"email_verified": False}, "google_unverified"),
    ({"email_verified": "true"}, "google_unverified"),
    ({"email_verified": 1}, "google_unverified"),
    ({"email_verified": ...}, "google_unverified"),
    ({"email": ...}, "google_unverified"),
    ({"email": ["owner@example.com"]}, "google_unverified"),
    ({"sub": ...}, "google_refused"),
    ({"sub": ""}, "google_refused"),
])
def test_bad_claims_are_refused_without_a_session(host: Setup, claims: dict[str, Any], code: str) -> None:
    if "exp" in claims and claims["exp"] == -1:
        claims = {"exp": host.clock.now - 3600}
    refused_with(host.sign_in(**claims), code)
    assert host.client.get("/api/whoami").status_code == 401


def test_a_token_for_several_audiences_that_names_this_client_in_azp_is_accepted(host: Setup) -> None:
    assert host.sign_in(aud=[CLIENT_ID, "another"], azp=CLIENT_ID).headers["location"] == "/projects"


def test_the_variants_the_standard_allows_pass(host: Setup) -> None:
    assert host.sign_in(aud=[CLIENT_ID]).headers["location"] == "/projects"
    assert host.sign_in(azp=CLIENT_ID).headers["location"] == "/projects"
    assert host.sign_in(iat=host.clock.now + 240).headers["location"] == "/projects"  # a little ahead of our clock


KELVIN = "\u212a"  # lowercases to the ASCII `k`


def test_a_unicode_lookalike_of_an_invited_address_is_not_invited() -> None:
    """`"\u212aate@x".lower() == "kate@x"`: matching after lowercasing would sign a lookalike in as the invited person."""
    assert KELVIN.lower() == "k"
    host = Setup(google_spec(allow_entry("kate@example.com", "acme", "kate")))
    refused_with(host.sign_in(email=f"{KELVIN}ate@example.com", sub="lookalike"), "not_invited")
    refused_with(host.sign_in(email="kate@exämple.com"), "not_invited")
    assert host.client.get("/api/whoami").status_code == 401
    assert host.sign_in(email="Kate@Example.com").headers["location"] == "/projects"  # the real address still signs in


@pytest.mark.parametrize("email", [f"{KELVIN}ate@example.com", "kate@exämple.com", "ka\u0131te@example.com", "kate@example.com\u200b"])
def test_a_non_ascii_allow_email_is_refused_at_load(email: str) -> None:
    with pytest.raises(ValidationError) as refused:
        identity(allow=[allow_entry(email)])
    assert "ASCII" in str(refused.value)


def test_both_issuer_spellings_are_accepted(host: Setup) -> None:
    assert host.sign_in(iss="accounts.google.com").headers["location"] == "/projects"


def test_a_token_that_expired_a_few_seconds_ago_is_accepted_within_the_skew(host: Setup) -> None:
    assert host.sign_in(exp=host.clock.now - 30).headers["location"] == "/projects"


@pytest.mark.parametrize("reply", [
    {"status": 400},
    {"status": 500},
    {"body": b"not json at all"},
    {"body": b"[]"},
    {"body": b'{"id_token": "' + b"a" * 70_000 + b'"}'},  # over the 64 KB read limit
    {"body": b'{"access_token": "x"}'},
    {"body": b'{"id_token": 12}'},
    {"body": b'{"id_token": "one-part"}'},
    {"body": b'{"id_token": "a.!!!!.c"}'},
    {"body": b'{"id_token": "a.W10.c"}'},  # claims that are a JSON list
    {"body": b'{"id_token": "a.bm90IGpzb24.c"}'},  # claims that are not JSON
])
def test_a_token_endpoint_that_does_not_answer_a_usable_id_token_is_google_refused(host: Setup, reply: dict[str, Any]) -> None:
    host.google.status = reply.get("status", 200)
    host.google.body = reply.get("body")
    refused_with(host.sign_in(), "google_refused")
    assert host.client.get("/api/whoami").status_code == 401


def test_a_transport_error_or_a_timeout_is_google_unavailable(host: Setup) -> None:
    for error in (httpx.ConnectError("down"), httpx.ReadTimeout("slow")):
        host.google.raises = error
        refused_with(host.sign_in(), "google_unavailable")


def test_the_user_cancelling_at_google_is_google_cancelled(host: Setup) -> None:
    host.begin()
    refused_with(host.client.get("/api/auth/google/callback", params={"error": "access_denied", "state": "s"}),
                 "google_cancelled")
    refused_with(host.client.get("/api/auth/google/callback"), "google_cancelled")
    assert host.google.requests == []


# --- return_to ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["//evil.example/x", "https://evil.example/", "/\\evil.example", "/api/x", "/api", "/API/x",
                                    "/api?x=1", "/ok\r\nSet-Cookie: x=1", "/ok\x00", "/ok\x7f", "javascript:alert(1)", "",
                                    "evil.example", "///evil.example"])
def test_an_open_redirect_target_goes_home(host: Setup, target: str) -> None:
    assert safe_return(target) == "/"
    query = host.begin(target)
    assert host.finish(query).headers["location"] == "/"


@pytest.mark.parametrize("target", ["/projects", "/projects/a b?tab=1#x", "/"])
def test_a_path_on_this_site_is_kept(host: Setup, target: str) -> None:
    assert safe_return(target) == target
    assert host.finish(host.begin(target)).headers["location"].startswith(target.split(" ")[0])


def test_no_return_to_goes_home_and_a_long_one_is_cut(host: Setup) -> None:
    assert host.finish(host.begin(None)).headers["location"] == "/"
    assert len(safe_return("/" + "a" * 9000)) == google_signin.RETURN_CHARS


# --- the rate limit and the log --------------------------------------------------------------------------------------------


def callback(client: TestClient, **headers: str) -> httpx.Response:
    return client.get("/api/auth/google/callback", params={"code": "c", "state": "s"}, headers=headers)


def test_the_callback_is_limited_per_address_and_a_refusal_is_a_redirect_and_start_is_not(host: Setup) -> None:
    codes = [callback(host.client).status_code for _ in range(google_signin.HITS_PER_ADDRESS)]
    assert codes == [302] * google_signin.HITS_PER_ADDRESS
    blocked = callback(host.client)
    assert blocked.status_code == 302 and blocked.headers["location"] == "/?signin_error=rate_limited"
    assert host.google.requests == []
    # /start only builds a URL: a script cannot use the callback's limit up through it, and still gets a flow
    for _ in range(google_signin.HITS_PER_ADDRESS + 5):
        assert "accounts.google.com" in host.client.get("/api/auth/google/start").headers["location"]
    host.clock.now += google_signin.HITS_WINDOW_S + 1
    assert callback(host.client).headers["location"] == "/?signin_error=google_flow"  # room again


def test_two_addresses_are_counted_separately(host: Setup) -> None:
    owner = TestClient(host.app, base_url=ORIGIN, follow_redirects=False, client=("203.0.113.7", 40000))
    script = TestClient(host.app, base_url=ORIGIN, follow_redirects=False, client=("198.51.100.9", 40000))
    for _ in range(google_signin.HITS_PER_ADDRESS + 1):
        callback(script)
    assert callback(script).headers["location"] == "/?signin_error=rate_limited"
    assert callback(owner).headers["location"] == "/?signin_error=google_flow"  # the owner's own bucket is untouched


def test_a_spoofed_forwarded_for_is_ignored_unless_the_proxy_is_trusted(host: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTOGAMI_TRUST_PROXY", raising=False)
    for n in range(google_signin.HITS_PER_ADDRESS + 1):
        callback(host.client, **{"X-Forwarded-For": f"203.0.113.{n}"})  # a new "address" each time
    assert callback(host.client, **{"X-Forwarded-For": "203.0.113.250"}).headers["location"] == "/?signin_error=rate_limited"
    monkeypatch.setenv("AGENTOGAMI_TRUST_PROXY", "1")  # behind nginx the right-most entry is the visitor's
    assert callback(host.client, **{"X-Forwarded-For": "203.0.113.251"}).headers["location"] == "/?signin_error=google_flow"


def test_https_without_a_trusted_proxy_logs_one_clear_warning(monkeypatch: pytest.MonkeyPatch,
                                                              caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv("AGENTOGAMI_TRUST_PROXY", raising=False)
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.google_signin"):
        Setup()
    warned = [r.getMessage() for r in caplog.records if r.name == "agentogami.hosts.google_signin"]
    assert len(warned) == 1 and "AGENTOGAMI_TRUST_PROXY" in warned[0] and "one bucket" in warned[0]
    caplog.clear()
    monkeypatch.setenv("AGENTOGAMI_TRUST_PROXY", "1")
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.google_signin"):
        Setup()
        Setup(origin=LOCAL)  # a loopback http host (development) has no proxy to trust
    assert not [r for r in caplog.records if r.name == "agentogami.hosts.google_signin"]
    monkeypatch.delenv("AGENTOGAMI_TRUST_PROXY")
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.google_signin"):
        Setup(origin=LOCAL)
    assert not [r for r in caplog.records if r.name == "agentogami.hosts.google_signin"]


def test_nothing_secret_reaches_the_log(host: Setup, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        query = host.begin()
        flow_cookie = host.client.cookies.get(FLOW_COOKIE, path="/api/auth/google")
        host.finish(query, email="stranger@example.com")  # not invited
        host.google.status = 400
        host.sign_in()  # refused by Google
        host.google.status = 200
        host.sign_in()  # a good one
        session = host.client.cookies.get(f"__Host-{SESSION_COOKIE}")
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("agentogami"))  # not the test client's own
    for secret in (CODE, ACCESS, CLIENT_SECRET, flow_cookie, session, query["state"], query["nonce"], OWNER,
                   "stranger@example.com", "Olive"):
        assert secret not in ours, secret
    assert "google_refused" in ours and "not_invited" in ours


def test_the_access_log_does_not_print_the_callbacks_query() -> None:
    def record(path: str) -> logging.LogRecord:
        return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                                 ("1.2.3.4:5", "GET", path, "1.1", 302), None)

    secret = record("/api/auth/google/callback?code=auth-code-secret&state=s1")
    assert google_signin.RedactAuthQuery().filter(secret) is True
    assert "auth-code-secret" not in secret.getMessage() and "/api/auth/google/callback?…" in secret.getMessage()
    other = record("/api/catalog?q=x")
    google_signin.RedactAuthQuery().filter(other)
    assert "/api/catalog?q=x" in other.getMessage()
    auth_router(Setup().auth.google)  # mounting installs it once
    assert sum(isinstance(f, google_signin.RedactAuthQuery) for f in logging.getLogger("uvicorn.access").filters) == 1


# --- the session under the cookie ------------------------------------------------------------------------------------------


def test_a_cookie_session_reads_but_a_change_needs_a_same_host_origin(host: Setup) -> None:
    host.sign_in()
    assert host.client.get("/api/whoami").status_code == 200
    assert host.client.post("/api/change").status_code == 401  # no Origin
    assert host.client.post("/api/change", headers={"Origin": "https://evil.example"}).status_code == 401
    assert host.client.post("/api/change", headers={"Origin": "null"}).status_code == 401
    assert host.client.post("/api/change", headers={"Origin": "https://evil.example", "Host": ORIGIN[8:]}).status_code == 401
    assert host.calls == []  # none of them ran
    assert host.client.post("/api/change", headers={"Origin": ORIGIN}).status_code == 200
    assert host.calls == ["owner"]


@pytest.mark.parametrize("origin,ok", [
    (ORIGIN, True),
    ("HTTPS://APP.EXAMPLE.TEST", True),  # scheme and host are case-insensitive
    ("https://app.example.test:443", True),  # the default port is the same origin
    ("https://app.example.test:8443", False),  # the right host, another port
    ("http://app.example.test", False),  # http against https
    ("https://app.example.test.evil.example", False),
    ("https://evil.example", False),
    ("https://app.example.test/", False),  # an Origin is never a URL with a path
    ("null", False),
    ("", False),
])
def test_a_change_under_the_cookie_needs_exactly_the_configured_public_origin(host: Setup, origin: str, ok: bool) -> None:
    """The request's own Host header (set here to match the Origin each time, as a proxy that forwards another port would)
    decides nothing: the check is against `identity.google.public_origin`."""
    host.sign_in()
    forwarded_host = origin.split("://", 1)[-1] or ORIGIN[8:]
    response = host.client.post("/api/change", headers={"Origin": origin, "Host": forwarded_host})
    assert response.status_code == (200 if ok else 401), origin
    assert host.calls == (["owner"] if ok else [])
    host.calls.clear()
    out = host.client.post("/api/auth/logout", headers={"Origin": origin, "Host": forwarded_host})
    assert out.status_code == (204 if ok else 403), origin


def test_an_http_loopback_public_origin_is_matched_with_its_port() -> None:
    local = Setup(origin=LOCAL)
    local.sign_in()
    assert local.client.post("/api/change", headers={"Origin": LOCAL}).status_code == 200
    assert local.client.post("/api/change", headers={"Origin": "http://127.0.0.1:9090"}).status_code == 401
    assert local.client.post("/api/change", headers={"Origin": "http://127.0.0.1"}).status_code == 401


def test_the_cookie_works_on_the_events_route_with_no_query_token_and_a_query_token_is_still_refused_elsewhere(
        host: Setup) -> None:
    host.sign_in()
    assert host.client.get("/api/events").status_code == 200  # EventSource sends the cookie, same origin
    assert host.client.get("/api/whoami", params={"access_token": "x"}).status_code == 401  # only the events route reads it
    assert host.client.get("/api/events", params={"access_token": "not-a-token"}).status_code == 401


def test_no_cookie_and_a_forged_cookie_are_401(host: Setup) -> None:
    assert host.client.get("/api/whoami").status_code == 401
    host.client.cookies.set(f"__Host-{SESSION_COOKIE}", "A" * 43, domain="app.example.test", path="/")
    assert host.client.get("/api/whoami").status_code == 401
    host.client.cookies.set(SESSION_COOKIE, "A" * 43, domain="app.example.test", path="/")
    assert host.client.get("/api/whoami").status_code == 401


def test_the_bare_cookie_name_is_not_read_on_an_https_host(host: Setup) -> None:
    """A sibling subdomain can set a bare cookie for the whole site; only `__Host-` (path / and no Domain) is ours."""
    host.sign_in()
    token = host.client.cookies.get(f"__Host-{SESSION_COOKIE}")
    other = host.new_client()
    other.cookies.set(SESSION_COOKIE, token, domain="app.example.test", path="/")
    assert other.get("/api/whoami").status_code == 401


def test_a_session_ends_when_its_time_is_up(host: Setup) -> None:
    host.sign_in()
    host.clock.now += SESSION_TTL_S - 1
    assert host.client.get("/api/whoami").status_code == 200
    host.clock.now += 2
    assert host.client.get("/api/whoami").status_code == 401
    assert host.client.get("/api/auth/session").json()["signed_in"] is False


def test_sessions_are_bounded_and_the_oldest_goes_first(host: Setup) -> None:
    # One person's sessions: their own figure (`MAX_SESSIONS_PER_PERSON`), no longer the host-wide one (tests/hosts/test_google_sessions.py)
    host.auth.google._limiter = RateLimiter(window_seconds=900, max_requests=1000, clock=host.clock)  # 2 hits a sign-in
    clients = []
    for _ in range(MAX_SESSIONS_PER_PERSON + 1):
        client = host.new_client()
        host.sign_in(client=client)
        host.clock.now += 1
        clients.append(client)
    assert len(host.auth.google._sessions) == MAX_SESSIONS_PER_PERSON
    assert clients[0].get("/api/whoami").status_code == 401
    assert clients[-1].get("/api/whoami").status_code == 200


def test_logout_needs_a_same_host_origin_and_leaves_the_session_alone_without_it(host: Setup) -> None:
    host.sign_in()
    assert host.client.post("/api/auth/logout").status_code == 403
    assert host.client.post("/api/auth/logout", headers={"Origin": "https://evil.example"}).status_code == 403
    assert host.client.get("/api/whoami").status_code == 200


def test_logout_ends_the_session_and_clears_the_cookie_under_both_names(host: Setup) -> None:
    host.sign_in()
    token = host.client.cookies.get(f"__Host-{SESSION_COOKIE}")
    response = host.client.post("/api/auth/logout", headers={"Origin": ORIGIN})
    assert response.status_code == 204
    cleared = response.headers.get_list("set-cookie")
    assert any(h.startswith(f"__Host-{SESSION_COOKIE}=") and "Max-Age=0" in h and "Secure" in h for h in cleared)
    assert any(h.startswith(f"{SESSION_COOKIE}=") and "Max-Age=0" in h for h in cleared)
    stolen = host.new_client()
    stolen.cookies.set(f"__Host-{SESSION_COOKIE}", token, domain="app.example.test", path="/")  # the old value, replayed
    assert stolen.get("/api/whoami").status_code == 401
    assert host.client.post("/api/auth/logout", headers={"Origin": ORIGIN}).status_code == 204  # and with none: still 204


def test_an_email_taken_off_the_list_loses_the_session_at_its_next_request(host: Setup) -> None:
    host.sign_in()
    # The principal is read from the live list on each request. (The file's people are fixed at start, moved the list into
    # the registry: this empties it as a removal from the panel does; the panel's own removal is tests/hosts/test_admin_people.py.)
    host.auth.registry._file = ()
    host.auth.registry._swap()
    assert host.client.get("/api/whoami").status_code == 401
    assert host.client.get("/api/auth/session").json()["signed_in"] is False


def test_a_restart_with_the_entry_removed_does_not_know_the_old_cookie(host: Setup) -> None:
    host.sign_in()
    token = host.client.cookies.get(f"__Host-{SESSION_COOKIE}")
    restarted = Setup(google_spec(allow_entry("someone.else@example.com", "x", "x")))
    restarted.client.cookies.set(f"__Host-{SESSION_COOKIE}", token, domain="app.example.test", path="/")
    assert restarted.client.get("/api/whoami").status_code == 401
    assert Setup().client.get("/api/auth/session").json()["signed_in"] is False


def test_the_appliance_owners_cookie_comes_before_the_google_cookie_on_one_host(host: Setup, tmp_path: Any) -> None:
    """One browser can hold both sessions (the appliance owner's and a Google one). The enforced order is the owner's cookie
    first (`Authenticator.authenticate`), then Google's; the bearer table is before both."""
    from agentogami.hosts import owner_access
    from agentogami.hosts.owner_access import OwnerAccess

    host.auth.owner = OwnerAccess(
        tmp_path / "owner.json",
        owner_access._State(sessions={owner_access._digest("owner-session-token"): host.clock.now + 3600}),
        client_id="c1", policy=policy(), clock=host.clock)
    host.sign_in()  # the Google session of `owner@example.com`: tenant "owner", user "owner"
    google_only = host.client.get("/api/whoami").json()
    assert (google_only["tenant"], google_only["subject"]) == ("owner", "owner")
    host.client.cookies.set(f"__Host-{owner_access.SESSION_COOKIE}", "owner-session-token", domain="app.example.test", path="/")
    both = host.client.get("/api/whoami").json()
    assert (both["tenant"], both["subject"]) == ("c1", "owner"), "the appliance owner's principal (tenant = the client) wins"
    assert both["scopes"] != google_only["scopes"]
    # a change: the owner's own rule (a same-host Origin) applies to its cookie; the Google rule to Google's
    assert host.client.post("/api/change", headers={"Origin": ORIGIN}).status_code == 200
    assert host.client.post("/api/change").status_code == 401  # neither cookie counts without an Origin
    # the owner's cookie alone, and the Google cookie alone, each still work
    only_owner = host.new_client()
    only_owner.cookies.set(f"__Host-{owner_access.SESSION_COOKIE}", "owner-session-token", domain="app.example.test", path="/")
    assert only_owner.get("/api/whoami").json()["tenant"] == "c1"


def test_a_bearer_token_still_wins_and_is_unchanged() -> None:
    host = Setup(tokens=(owner_token(),))
    host.sign_in()
    assert host.client.get("/api/whoami", headers={"Authorization": f"Bearer {TOKEN}"}).json()["subject"] == "owner"
    # with a header present the cookie is not a second chance: a wrong bearer is a 401 whatever the cookie says
    assert host.client.get("/api/whoami", headers={"Authorization": "Bearer wrong-token-0123456789"}).status_code == 401
    assert host.client.get("/api/whoami", headers={"Authorization": "Basic abc"}).status_code == 401
    assert Setup(tokens=(owner_token(),)).client.get("/api/whoami", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_the_google_principal_is_the_one_a_token_would_have_and_current_says_so() -> None:
    host = Setup(tokens=(owner_token(),))
    host.sign_in()
    request = SimpleNamespace(headers={}, query_params={}, cookies={host.cookie_name: host.client.cookies.get(host.cookie_name)},
                              method="GET")
    by_cookie = host.auth.authenticate(request)
    by_token = host.auth.authenticate(SimpleNamespace(headers={"authorization": f"Bearer {TOKEN}"}, query_params={},
                                                      cookies={}, method="GET"))
    assert by_cookie == by_token
    current = asyncio.run(host.auth.current(by_cookie.client_id, by_cookie.tenant_id, by_cookie.subject_id))
    assert current is not None and current.principal == by_cookie
    assert current.roles == frozenset({"client"}) and current.client_staff is True


def test_a_google_only_person_has_their_entrys_roles_and_client_staff() -> None:
    entry = allow_entry("reviewer@example.com", "acme", "rita", roles=["reviewer", "client"], client_staff=True)
    plain = allow_entry("visitor@example.com", "acme", "vic", roles=[], client_staff=False)
    host = Setup(google_spec(entry, plain))
    for email, user, roles, staff in (("reviewer@example.com", "rita", {"reviewer", "client"}, True),
                                      ("visitor@example.com", "vic", set(), False)):
        current = asyncio.run(host.auth.current("c1", "acme", user))
        assert current is not None and current.roles == frozenset(roles) and current.client_staff is staff, email
    assert asyncio.run(host.auth.current("c1", "acme", "nobody")) is None
    assert asyncio.run(host.auth.current("c1", "other", "rita")) is None


@pytest.mark.parametrize("kind", ["service", "trigger", "admin", ""])
def test_an_allow_entry_of_a_kind_other_than_user_is_refused_at_load(kind: str) -> None:
    with pytest.raises(ValidationError) as refused:
        identity(allow=[allow_entry(kind=kind)])
    assert "kind" in str(refused.value)
    assert identity(allow=[allow_entry(kind="user")]).google.allow[0].kind.value == "user"


# --- the session route and Google off ------------------------------------------------------------------------------------


def test_the_session_route_answers_without_google_and_never_401s() -> None:
    google, clock = FakeGoogle(), Clock()
    off = authenticator(None, google, clock, tokens=(owner_token(),))
    client = TestClient(app_for(off), base_url=ORIGIN, follow_redirects=False)
    response = client.get("/api/auth/session")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"google": False, "signed_in": False, "email": None, "name": None, "team": False, "role": None, "team_owner_email": None, "operator": False}
    with_bearer = client.get("/api/auth/session", headers={"Authorization": "Bearer nonsense-nonsense-1"})
    assert with_bearer.status_code == 200 and with_bearer.json()["signed_in"] is False
    assert client.get("/api/auth/google/start").status_code == 404  # not mounted at all
    assert client.get("/api/auth/google/callback", params={"code": "c", "state": "s"}).status_code == 404
    assert client.post("/api/auth/logout", headers={"Origin": ORIGIN}).status_code in (404, 405)
    assert client.get("/api/whoami", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200  # as today
    assert off.google is None and repr(off) == "Authenticator(1 tokens)"


def test_the_session_route_with_google_on_and_nobody_signed_in(host: Setup) -> None:
    response = host.client.get("/api/auth/session")
    assert response.status_code == 200
    assert response.json() == {"google": True, "signed_in": False, "email": None, "name": None, "team": False, "role": None, "team_owner_email": None, "operator": False}
    host.client.cookies.set(f"__Host-{SESSION_COOKIE}", "junk", domain="app.example.test", path="/")
    assert host.client.get("/api/auth/session").status_code == 200


def test_a_bearer_on_the_session_route_is_not_a_google_session() -> None:
    host = Setup(tokens=(owner_token(),))
    info = host.client.get("/api/auth/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert info["signed_in"] is False  # `signed_in` is a Google session cookie only


# --- the deploy file ---------------------------------------------------------------------------------------------------------


def identity(**google: Any) -> IdentitySpec:
    base = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
            "public_origin": ORIGIN, "allow": [allow_entry()]}
    return IdentitySpec.model_validate({"google": {**base, **google}})


def test_google_is_off_when_absent_and_emails_are_lowercased() -> None:
    assert IdentitySpec().google is None and IdentitySpec.model_validate({"tokens": []}).google is None
    entry = identity(allow=[allow_entry("  Owner@Example.COM ")]).google.allow[0]
    assert entry.email == OWNER


@pytest.mark.parametrize("email", ["owner", "owner@", "@example.com", "a@b@c.com", "a@@b.com", "", "own er@example.com",
                                   "ow\x00ner@example.com"])
def test_an_email_without_exactly_one_at_is_refused_at_load(email: str) -> None:
    with pytest.raises(ValidationError) as refused:
        identity(allow=[allow_entry(email)])
    assert "exactly one @" in str(refused.value)
    assert email.strip() == "" or email.strip() not in str(refused.value)  # never the value back


def test_one_email_twice_is_refused_naming_the_entries() -> None:
    with pytest.raises(ValidationError) as refused:
        identity(allow=[allow_entry(), allow_entry("OWNER@example.com", "o2", "o2")])
    assert "identity.google.allow[1]" in str(refused.value) and "identity.google.allow[0]" in str(refused.value)


def test_the_same_person_with_another_grant_than_their_token_is_refused() -> None:
    token = {"token": {"secret": "owner_token"}, "account": "owner", "user": "owner", "scopes": ["text.read"]}
    google = {"client_id": {"secret": "a"}, "client_secret": {"secret": "b"}, "public_origin": ORIGIN,
              "allow": [allow_entry(scopes=["text.read", "tasks.write"])]}
    with pytest.raises(ValidationError) as refused:
        IdentitySpec.model_validate({"tokens": [token], "google": google})
    assert "identity.tokens[owner/owner]" in str(refused.value) and "another grant" in str(refused.value)
    same = {**token, "scopes": ["tasks.write", "text.read"], "roles": ["client"], "client_staff": True}  # order does not matter
    assert IdentitySpec.model_validate({"tokens": [same], "google": google}).google is not None
    for change in ({"roles": ["other"]}, {"client_staff": False}):
        with pytest.raises(ValidationError):
            IdentitySpec.model_validate({"tokens": [same], "google": {**google, "allow": [allow_entry(**change)]}})


def test_a_token_of_a_machines_kind_and_a_person_of_the_same_ids_have_another_grant() -> None:
    token = {"token": {"secret": "owner_token"}, "account": "owner", "user": "owner", "scopes": ["text.read", "tasks.write"],
             "roles": ["client"], "client_staff": True, "kind": "service"}
    google = {"client_id": {"secret": "a"}, "client_secret": {"secret": "b"}, "public_origin": ORIGIN, "allow": [allow_entry()]}
    with pytest.raises(ValidationError) as refused:
        IdentitySpec.model_validate({"tokens": [token], "google": google})
    assert "another grant" in str(refused.value)


def test_two_emails_for_one_person_need_one_grant() -> None:
    with pytest.raises(ValidationError) as refused:
        identity(allow=[allow_entry(), allow_entry("alt@example.com", client_staff=False)])
    assert "another grant" in str(refused.value)
    assert len(identity(allow=[allow_entry(), allow_entry("alt@example.com")]).google.allow) == 2


def test_the_reserved_account_star_is_refused() -> None:
    with pytest.raises(ValidationError) as refused:
        identity(allow=[allow_entry(account="*")])
    assert "reserved" in str(refused.value)


@pytest.mark.parametrize("origin", [
    "http://app.example.test", "http://evil.example:8080", "ftp://app.example.test", "app.example.test", "//app.example.test",
    "https://app.example.test/", "https://app.example.test/app", "https://app.example.test?x=1", "https://app.example.test#f",
    "https://user@app.example.test", "https://user:pw@app.example.test", "https://app.example.test:99999",
    "https://app.example.test:0", "https://", "https://exa mple.test", "http://127.0.0.1.evil.example", "http://localhost.evil.example",
    "http://127.0.0.1/", "https://app.example.test\n", "HTTP://127.0.0.1",
])
def test_a_public_origin_that_is_not_an_origin_is_refused(origin: str) -> None:
    with pytest.raises(ValidationError) as refused:
        identity(public_origin=origin)
    assert "public_origin" in str(refused.value) and "no path, query or fragment" in str(refused.value)


@pytest.mark.parametrize("origin", ["https://app.example.test", "https://app.example.test:8443", "http://127.0.0.1:8080",
                                    "http://localhost", "http://localhost:3000"])
def test_a_plain_https_origin_or_a_loopback_http_one_is_accepted(origin: str) -> None:
    assert identity(public_origin=origin).google.public_origin == origin


@pytest.mark.parametrize("key", ["oidc_issuer", "audience"])
def test_oidc_issuer_and_audience_are_still_refused_beside_google(key: str) -> None:
    with pytest.raises(ValidationError) as refused:
        IdentitySpec.model_validate({key: "x", "google": identity().google.model_dump(mode="json")})
    assert f"identity.{key}: not in stage 2" in str(refused.value)


def test_an_unknown_google_key_is_refused_and_a_literal_secret_is_not_echoed() -> None:
    literal = "GOCSPX-literal-client-secret-value"
    with pytest.raises(ValidationError) as refused:
        identity(client_secret=literal)
    assert literal not in str(refused.value)
    with pytest.raises(ValidationError):
        identity(client_secrett={"secret": "x"})


def test_the_deploy_file_loads_the_google_section_and_a_bad_email_is_one_refusal_without_the_value(tmp_path: Any) -> None:
    root = copy_client(tmp_path)
    path = root / "deploy" / "dev.yaml"
    section = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
               "public_origin": ORIGIN, "allow": [allow_entry()]}
    edit_yaml(path, lambda deploy: deploy.update(identity={"google": section}))
    deploy = load_deploy(path)
    assert deploy.identity.google is not None and deploy.identity.google.allow[0].email == OWNER
    section["allow"] = [allow_entry("not-an-email-address-12345")]
    edit_yaml(path, lambda deploy: deploy.update(identity={"google": section}))
    with pytest.raises(SpecRejected) as refused:
        load_deploy(path)
    text = " | ".join(refused.value.report["refusals"])
    assert "identity.google.allow.0.email" in text and "not-an-email-address-12345" not in text


# --- the start refusals ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("secret", ["changeme", "your_client_secret_here", "xxxxxxxxxxxxxxxxxxxx", "tiny-sec", "your_api_key"])
def test_a_placeholder_or_short_client_secret_refuses_the_start(secret: str) -> None:
    with pytest.raises(GoogleRefused) as refused:
        authenticator(google_spec(), FakeGoogle(), Clock(), secrets=_Secrets(google_client_secret=secret))
    assert refused.value.variable == "identity.google.client_secret" and secret not in str(refused.value)
    assert isinstance(refused.value, TokenRefused)  # the host's start prints it in one line, as it does a token's


def test_a_placeholder_client_id_refuses_the_start() -> None:
    with pytest.raises(GoogleRefused) as refused:
        authenticator(google_spec(), FakeGoogle(), Clock(), secrets=_Secrets(google_client_id="your_client_id_here"))
    assert refused.value.variable == "identity.google.client_id"


class _Unset(_Secrets):
    """The secret resolver's answer for a reference whose variable is unset or empty: `NOT_CONFIGURED`."""

    def __init__(self, *unset: str, **values: str) -> None:
        super().__init__(**values)
        self.unset = set(unset)

    async def resolve(self, ref: SecretRef) -> Any:
        if ref.secret in self.unset:
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        return await super().resolve(ref)


OFF_LINE = "Google sign-in is off: no Google client id and secret are set; the access token is the only sign-in"


@pytest.mark.parametrize("secrets", [
    _Unset("google_client_id", "google_client_secret", owner_token=TOKEN),
    _Secrets(google_client_id="", google_client_secret="  ", owner_token=TOKEN),
    EnvSecretResolver({variable_for(SecretRef(secret="owner_token")): TOKEN,
                       variable_for(SecretRef(secret="google_client_id")): "",
                       variable_for(SecretRef(secret="google_client_secret")): ""}),
], ids=["both-unset", "both-empty", "the-compose-file's-empty-variables"])
def test_a_deployment_with_no_google_client_starts_with_google_sign_in_off_and_the_token_signs_in(
        secrets: Any, caplog: pytest.LogCaptureFixture) -> None:
    """The self-hosting compose file's default install: identity.google is in the deploy file, but neither the client id nor
    the client secret is set. Google sign-in is off (as on a host without identity.google) and the token is the only sign-in,
    so the operator token may change settings that a Google admin alone may change where Google is on."""
    with caplog.at_level(logging.INFO, logger="agentogami.hosts.auth"):
        auth = authenticator(google_spec(), FakeGoogle(), Clock(), tokens=(owner_token(),), secrets=secrets)
    assert auth.google is None and auth.registry is None
    assert [record.getMessage() for record in caplog.records if "Google sign-in is off" in record.getMessage()] == [OFF_LINE]
    client = TestClient(app_for(auth))
    assert client.get("/api/auth/session").json()["google"] is False
    assert client.get("/api/whoami", headers={"Authorization": f"Bearer {TOKEN}"}).json()["subject"] == "owner"
    assert client.get("/api/auth/google/start").status_code == 404, "no Google route exists"


@pytest.mark.parametrize("unset, given", [("google_client_id", "client_secret"), ("google_client_secret", "client_id")])
@pytest.mark.parametrize("how", ["unset", "empty"])
def test_only_one_of_the_google_client_id_and_secret_refuses_the_start(unset: str, given: str, how: str) -> None:
    """Half a Google client is a mistake, never a choice: the start refuses, naming the missing field and never the value
    given, so a production that lost one variable never silently loses Google sign-in."""
    secrets = _Unset(unset, owner_token=TOKEN) if how == "unset" else _Secrets(owner_token=TOKEN, **{unset: ""})
    with pytest.raises(GoogleRefused) as refused:
        authenticator(google_spec(), FakeGoogle(), Clock(), tokens=(owner_token(),), secrets=secrets)
    assert refused.value.variable == f"identity.google.{unset.removeprefix('google_')}"
    assert CLIENT_ID not in str(refused.value) and CLIENT_SECRET not in str(refused.value)
    assert given in str(refused.value)


def test_a_resolver_failure_other_than_not_set_still_refuses_the_start() -> None:
    """Only "not set" turns Google off: a vault that cannot be reached is an error, never a reason to drop the sign-in."""
    class Broken(_Secrets):
        async def resolve(self, ref: SecretRef) -> Any:
            if ref.secret.startswith("google_"):
                raise SecretUnavailable(ref.secret, SecretErrorKind.NETWORK)
            return await super().resolve(ref)

    with pytest.raises(SecretUnavailable):
        authenticator(google_spec(), FakeGoogle(), Clock(), tokens=(owner_token(),), secrets=Broken(owner_token=TOKEN))


def test_google_without_a_secret_resolver_refuses_the_start() -> None:
    with pytest.raises(GoogleRefused):
        asyncio.run(Authenticator.resolve((), secrets=None, client_id="c1", policy=policy(), google=google_spec()))


def test_the_self_test_actor_prefix_refuses_the_start_naming_the_entry() -> None:
    spec = google_spec(allow_entry(), allow_entry("rita@example.com", "acme", SELF_TEST_ACTOR_PREFIX + "apr_1"))
    with pytest.raises(GoogleRefused) as refused:
        authenticator(spec, FakeGoogle(), Clock())
    assert "identity.google.allow[1]" in refused.value.variable and "another user id" in str(refused.value)
    assert "rita@example.com" not in str(refused.value)


def test_no_secret_or_email_is_in_a_repr() -> None:
    host = Setup()
    for text in (repr(host.auth), repr(host.auth.google), repr(host.auth.google._client_secret), repr(host.auth.google._key)):
        assert CLIENT_SECRET not in text and CLIENT_ID not in text and OWNER not in text
    assert repr(host.auth) == "Authenticator(0 tokens, google)"


def test_an_unknown_token_is_still_the_same_unauthorized_with_google_on() -> None:
    host = Setup(tokens=(owner_token(),))
    request = SimpleNamespace(headers={}, query_params={}, cookies={}, method="GET")
    with pytest.raises(Unauthorized, match="no bearer token"):
        host.auth.authenticate(request)
