"""Studio's "Continue with Google", invite-only (design section 16's identity question, opened for Studio only).

On only when the deploy file has `identity.google` (`GoogleSpec`); absent, the host behaves as it always did. The flow is
the owner's own Skill Manifest code, ported: the OpenID
Connect authorization-code flow with PKCE (S256), `state` and `nonce`, `prompt=select_account`.

- **The flow cookie** `agentogami_google_flow` holds the state, nonce, PKCE verifier, the page to return to and an expiry,
  signed (HMAC-SHA256) with a key made at process start and never stored or sent: no new secret to keep, and a restart
  only voids the sign-ins then under way (`FLOW_SECONDS`, 10 minutes). HttpOnly, SameSite=Lax (the callback is a
  cross-site navigation from Google), path `/api/auth/google`, Secure when `public_origin` is https. A flow's state works
  once (`FlowGuard`, bounded): a replay is refused before Google is asked anything.
- **The code exchange** goes to Google's token endpoint over TLS with the verifier, through an injectable
  `httpx.AsyncBaseTransport` (a test never touches the network). The ID token's claims are checked (`iss`, `aud`, `exp`,
  `nonce`, `email_verified is True`, `sub`), its signature is not (OpenID Connect Core section 3.1.3.7 rule 6: it came
  straight from the token endpoint over TLS).
- **Invite-only.** A verified email on `identity.google.allow` signs in as that entry's `Principal`, built by
  `principal_for` as a token's is; any other verified email is `not_invited` and gets no session.
- **A session** is a random 32-byte token in the cookie `agentogami_session` (`__Host-agentogami_session` with Secure when
  `public_origin` is https, the bare name otherwise): HttpOnly, SameSite=Strict, path `/`. Only its sha256 is held, in the
  host's MEMORY, with the email and the expiry (`SESSION_TTL_S`; at most `MAX_SESSIONS_PER_PERSON` a person, their own oldest
  dropped first, and `MAX_SESSIONS_TOTAL` in all), as the appliance owner's sessions are (`hosts/owner_access.py`). A
  restart forgets them: people sign in again with one click
  (persisting sessions is an open item). The principal is looked up from the CURRENT allow entry of the
  session's email on each request, and a session never carries a grant of its own. Since the list is the host's live
  `IdentityRegistry` (the deploy file's people and the admin panel's invites, `hosts/identity_registry.py`): a person the
  admin removes loses access at their next request (no restart), and the panel's `admin` flag applies at once.
  The `admin` flag of `authenticate` is set by `/api/admin` routes only (`api.admin_bearer`): an admin's entry then
  gives the deployment's operator principal instead of their own. A request the cookie authenticates that changes
  something needs an `Origin` that is exactly `public_origin` (scheme, host and port; not the forwarded Host); without it the cookie does not count and the request
  is the same 401 as no credential.
- **Routes** (the UI codes against these): `GET /api/auth/session` (always; `{google, signed_in, email, name}`, 200, never
  401, `no-store`), and with Google on `GET /api/auth/google/start?return_to=`, `GET /api/auth/google/callback` and
  `POST /api/auth/logout`. Every refusal at the callback is a 302 to `/?signin_error=<code>`, the code one of
  `google_cancelled`, `google_flow`, `google_refused`, `google_unavailable`, `google_unverified`, `not_invited`,
  `rate_limited`; the flow cookie is cleared, no session is made and the log line names the code only (never a code, a
  token, a cookie or an email address).
- `return_to` is a path on this site only (`safe_return`): never `//`, a backslash, a control character or `/api/...`.
- The redirect URI is `public_origin` + `CALLBACK_PATH`, never built from a request's `Host`.
- **QA sign-in** (`identity.google.qa_people`, for the operator's automated checks of team roles): `POST /api/auth/qa` with an
  entry's secret as the bearer, an `Origin` that is exactly `public_origin`, under the callback's per-address limit. The secret
  stands in for Google's answer only: the person is then admitted (`admit`, the callback's own step) and gets the same session
  cookie, so the allow list, a team invitation or open sign-up decide who they are, never the request. A QA address is at a
  reserved top-level domain no Google account can have (`QaPersonSpec`). Only the secret's sha256 is held, in memory; the log
  names the person's id, never the secret, its hash or the address. Mounted only when `qa_people` is declared.

Benchmark: reference-coding-app `backend/app/identity/google.py` and `backend/app/api/auth.py` (the flow, the
callback's refusals, the per-address hit limit); OIDC token verification baseline; in this repo
`hosts/owner_access.py` (the session cookie, `same_origin`, the `__Host-` rule). Numbers: docs/REFERENCE-PARAMETERS.md,
"Studio sign-in with Google".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal, Secret
from agentogami.hosts.delivery_limits import TRUST_PROXY_VAR, RateLimiter, client_address, trust_proxy
from agentogami.hosts.owner_access import SESSION_TTL_S
from agentogami.kernel.policy.authority import CurrentIdentity

__all__ = [
    "CALLBACK_PATH",
    "ERROR_CODES",
    "FLOW_COOKIE",
    "FLOW_SECONDS",
    "SESSION_COOKIE",
    "FlowGuard",
    "GoogleSignIn",
    "GoogleUser",
    "SignInRefused",
    "auth_router",
    "check_claims",
    "safe_return",
]

logger = logging.getLogger(__name__)

# docs/REFERENCE-PARAMETERS.md, "Studio sign-in with Google".
AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
FLOW_COOKIE = "agentogami_google_flow"
FLOW_PATH = "/api/auth/google"
FLOW_SECONDS = 600
CALLBACK_PATH = "/api/auth/google/callback"
SESSION_COOKIE = "agentogami_session"
HOST_PREFIX = "__Host-"
FLOW_GUARD_LIMIT = 10_000
HITS_PER_ADDRESS = 30
HITS_WINDOW_S = 900.0
TOKEN_TIMEOUT_S = 15.0
EXP_SKEW_S = 60
IAT_SKEW_S = 300
RESPONSE_LIMIT = 64 * 1024
# Sessions held: a person's own count, their oldest ended first, and a ceiling for the whole store that a real service does not reach
# (PROPOSED, docs/REFERENCE-PARAMETERS.md "Google sign-in"). The appliance owner's `owner_access.MAX_SESSIONS` (20) is one
# person's figure: used host-wide here, the 21st person to sign in pushed the first out.
MAX_SESSIONS_PER_PERSON = 10
MAX_SESSIONS_TOTAL = 10_000
NAME_CHARS = 120
RETURN_CHARS = 2000
CODE_MAX_CHARS = 2048
STATE_MAX_CHARS = 512
SESSION_TOKEN_BYTES = 32
FLOW_KEY_BYTES = 32
_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})

ERROR_CODES = ("google_cancelled", "google_flow", "google_refused", "google_unavailable", "google_unverified",
               "not_invited", "rate_limited",
               # (B9), owner 2026-11-04: with open sign-up on, a refusal names its own reason, never the invite list's
               "signup_removed", "signup_address", "signup_closed")


class SignInRefused(Exception):
    """A sign-in that cannot finish. `code` (one of `ERROR_CODES`) becomes `?signin_error=` on the home page; the message
    is for the code reader and never holds a secret, a code, a token or an email address."""

    def __init__(self, code: str) -> None:
        assert code in ERROR_CODES, code
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class GoogleUser:
    subject: str
    email: str
    name: str


@dataclass(frozen=True)
class _Allowed:
    """What an allow entry grants: the `Principal` `principal_for` built from it and its `CurrentIdentity`. `operator` is, for an admin, the deployment's operator identity this person acts as on `/api/admin/*` only; `None` for everyone
    else. `role` is the person's role in the account they act in (`owner`, `builder` or `member`, `hosts/identity_registry.py`):
    it is read together with the principal, from the same snapshot, so a check never pairs one person's principal with another
    moment's role. It has no default: `Authenticator` refuses an entry whose role is missing or unknown."""

    principal: Principal
    identity: CurrentIdentity
    operator: CurrentIdentity | None = None
    role: str = field(kw_only=True)   # required: no default, so an entry built without a role can never pass as the owner


@dataclass(frozen=True)
class _Session:
    email: str
    name: str
    expiry: float


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _same(a: str, b: str) -> bool:
    """Constant-time comparison of two strings of any characters (`compare_digest` refuses non-ASCII text)."""
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_key(origin: str | None) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an `Origin` value or of `public_origin`, the default port made explicit; `None` for anything
    that is not exactly `scheme://host[:port]` (a path, `null`, userinfo)."""
    if not origin:
        return None
    try:
        parts = urlsplit(origin)
        scheme, host, port = parts.scheme.lower(), parts.hostname, parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host or parts.path or parts.query or parts.fragment or parts.username \
            or parts.password:
        return None
    return scheme, host.lower(), port or _DEFAULT_PORTS[scheme]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()



# (Studio's home), `/api` and `/api/...` are refused (not `/signin`), a DEL character is a control character too, and
# the check on `/api` ignores case.
def safe_return(path: str | None) -> str:
    """Only a path on this site; anything else goes home (`/`)."""
    if (not path or not path.startswith("/") or path.startswith("//") or "\\" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        return "/"
    lowered = path.lower()
    if lowered == "/api" or lowered.startswith(("/api/", "/api?", "/api#")):
        return "/"
    return path[:RETURN_CHARS]


class _FlowKey:
    """The key the flow cookie is signed with: random at process start, never stored or sent."""

    def __init__(self, key: bytes | None = None) -> None:
        self._key = hmac.new(key or secrets.token_bytes(FLOW_KEY_BYTES), b"agentogami google sign-in flow v1",
                             hashlib.sha256).digest()

    def sign(self, body: str) -> str:
        return _b64(hmac.new(self._key, body.encode("utf-8", "surrogatepass"), hashlib.sha256).digest())

    def __repr__(self) -> str:
        return "_FlowKey(...)"



# per-process key (no master key here), the redirect URI is the host's `public_origin`.
def start(client_id: str, origin: str, key: _FlowKey, return_to: str | None, now: float | None = None) -> tuple[str, str]:
    """The Google address to send the browser to, and the signed flow cookie to set beside it."""
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    flow = {"state": state, "nonce": nonce, "verifier": verifier, "return_to": safe_return(return_to),
            "exp": int((time.time() if now is None else now) + FLOW_SECONDS)}
    body = _b64(json.dumps(flow, separators=(",", ":")).encode())
    cookie = body + "." + key.sign(body)
    query = {"client_id": client_id, "redirect_uri": origin + CALLBACK_PATH, "response_type": "code",
             "scope": "openid email profile", "state": state, "nonce": nonce, "prompt": "select_account",
             "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
    return AUTHORIZE_URL + "?" + urlencode(query), cookie



# the clock.
def read_flow(cookie: str | None, state: str | None, key: _FlowKey, now: float | None = None) -> dict[str, Any]:
    """The flow this browser started, if the cookie is ours, unexpired and its state matches Google's answer.

    Anything odd in the cookie or the state, including bytes that are not ASCII, is a refused flow, never an error."""
    refused = SignInRefused("google_flow")
    if not cookie or "." not in cookie or not state:
        raise refused
    body, signature = cookie.rsplit(".", 1)
    if not _same(signature, key.sign(body)):
        raise refused
    try:
        flow = json.loads(_unb64(body))
        expired = flow["exp"] < (time.time() if now is None else now)
        matches = _same(flow["state"], state)
        for field in ("nonce", "verifier", "return_to"):
            if not isinstance(flow[field], str):
                raise TypeError
    except (ValueError, KeyError, TypeError) as error:
        raise refused from error
    if expired or not matches:
        raise refused
    return flow



class FlowGuard:
    """A Google flow's state works once: after the first callback its replays are refused.

    Kept in memory, one process; a restart forgets, which only matters inside a flow's 10 minutes. Bounded."""

    def __init__(self, limit: int = FLOW_GUARD_LIMIT) -> None:
        self.limit = limit
        self.used: dict[str, float] = {}

    def __len__(self) -> int:
        return len(self.used)

    def consume(self, flow: dict[str, Any], now: float | None = None) -> None:
        now = time.time() if now is None else now
        for state in [k for k, exp in self.used.items() if exp < now]:
            del self.used[state]
        if flow["state"] in self.used:
            raise SignInRefused("google_flow")
        while len(self.used) >= self.limit:  # the oldest go first (dicts keep insertion order)
            del self.used[next(iter(self.used))]
        self.used[flow["state"]] = float(flow["exp"])



# type is a refusal and not an error (an unhashable `iss`, a non-text `nonce` or `email`), `exp` must be finite, `azp`
# is checked and `iat` required and not ahead of our clock (OpenID Connect Core section 3.1.3.7 rules 3, 4 and 10; from
# OIDC token verification baseline:check_id_token), and the nonce comparison takes non-ASCII text.
def check_claims(claims: Any, nonce: str, client_id: str, now: float | None = None) -> GoogleUser:
    now = time.time() if now is None else now
    if not isinstance(claims, dict):
        raise SignInRefused("google_refused")
    audience = claims.get("aud")
    issuer = claims.get("iss")
    authorized = claims.get("azp")
    listed = isinstance(audience, list) and client_id in audience
    if not (isinstance(issuer, str) and issuer in ISSUERS) or not (audience == client_id or listed):
        raise SignInRefused("google_refused")
    # OpenID Connect Core section 3.1.3.7 rules 3 and 4: `azp`, when present, is this client; a token for several
    # audiences must carry it.
    if (authorized is not None and authorized != client_id) or (listed and len(audience) > 1 and authorized != client_id):
        raise SignInRefused("google_refused")
    expiry = claims.get("exp")
    if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry) \
            or expiry < now - EXP_SKEW_S:
        raise SignInRefused("google_flow")
    issued = claims.get("iat")
    if isinstance(issued, bool) or not isinstance(issued, (int, float)) or not math.isfinite(issued) \
            or issued > now + IAT_SKEW_S:
        raise SignInRefused("google_flow")
    seen = claims.get("nonce")
    if not isinstance(seen, str) or not _same(seen, nonce):
        raise SignInRefused("google_flow")
    email = claims.get("email")
    if not isinstance(email, str) or not email.strip() or claims.get("email_verified") is not True:
        raise SignInRefused("google_unverified")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise SignInRefused("google_refused")
    # The allow list holds ASCII addresses only. Checked before the lowercasing, which maps the Kelvin sign U+212A to `k`: a
    # verified address that is not ASCII is nobody we invited (review of the merged batch, finding 6).
    if not email.strip().isascii():
        raise SignInRefused("not_invited")
    email = email.strip().lower()
    raw_name = claims.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name.strip() else email.split("@")[0]
    name = "".join(c for c in name if ord(c) >= 32 and ord(c) != 127).strip()[:NAME_CHARS]
    return GoogleUser(subject=subject, email=email, name=name or email.split("@")[0])



# revealed here only, a reply of an unexpected shape (not an object, an ID token that is not text) is a refusal, and
# no redirect is followed.
async def exchange(code: str, flow: dict[str, Any], client_id: str, client_secret: Secret, origin: str,
                   transport: httpx.AsyncBaseTransport | None = None, now: float | None = None) -> GoogleUser:
    """Trade the code for an ID token at Google's token endpoint and check its claims."""
    form = {"code": code, "client_id": client_id, "client_secret": client_secret.reveal(),
            "redirect_uri": origin + CALLBACK_PATH, "grant_type": "authorization_code",
            "code_verifier": flow["verifier"]}
    try:
        async with httpx.AsyncClient(transport=transport, timeout=TOKEN_TIMEOUT_S, follow_redirects=False) as http:
            async with http.stream("POST", TOKEN_URL, data=form, headers={"Accept": "application/json"}) as response:
                status, raw = response.status_code, b""
                async for chunk in response.aiter_bytes():  # at most RESPONSE_LIMIT bytes
                    raw += chunk
                    if len(raw) > RESPONSE_LIMIT:
                        break
    except httpx.HTTPError as error:
        raise SignInRefused("google_unavailable") from error
    if status != 200 or len(raw) > RESPONSE_LIMIT:
        raise SignInRefused("google_refused")
    try:
        token = json.loads(raw)["id_token"]
        claims = json.loads(_unb64(token.split(".")[1]))
    except (KeyError, IndexError, ValueError, TypeError, AttributeError) as error:
        raise SignInRefused("google_refused") from error
    return check_claims(claims, flow["nonce"], client_id, now)


class GoogleSignIn:
    """The sign-in of one host (the module docstring): its Google client, the allow list resolved to principals, the flow
    key and guard, the address limiter, and the sessions in memory. Build it through `Authenticator.resolve`."""

    def __init__(self, *, client_id: str, client_secret: Secret, public_origin: str, allow: Mapping[str, _Allowed],
                 transport: httpx.AsyncBaseTransport | None = None, clock: Callable[[], float] = time.time,
                 flow_key: bytes | None = None, qa: Mapping[str, str] | None = None) -> None:
        # `allow` is a plain mapping (a test's) or the host's `IdentityRegistry`, which is LIVE: a person the admin
        # adds or removes is known here at once, and `allow` is read on every request, never copied.
        self._client_id = client_id
        self._client_secret = client_secret
        self.public_origin = public_origin
        self.secure = public_origin.startswith("https://")
        self._origin = _origin_key(public_origin)
        self.session_cookie = f"{HOST_PREFIX}{SESSION_COOKIE}" if self.secure else SESSION_COOKIE
        from agentogami.hosts.identity_registry import IdentityRegistry

        self.registry = allow if isinstance(allow, IdentityRegistry) else None
        self.allow = allow if self.registry is not None else dict(allow)
        self.transport = transport
        self._clock = clock
        self._key = _FlowKey(flow_key)
        self._guard = FlowGuard()
        self._limiter = RateLimiter(window_seconds=HITS_WINDOW_S, max_requests=HITS_PER_ADDRESS, clock=clock)
        if self.secure and not trust_proxy():
            # Behind the package's nginx every visitor reaches the host from the proxy's address: with one shared bucket,
            # an anonymous script could use the callback's limit up and lock everyone, the owner too, out (review finding 2).
            logger.warning("identity.google is on at %s but %s is not 1: the sign-in limit counts the proxy's address, "
                           "one bucket for every visitor; set %s=1 when nginx is in front", public_origin, TRUST_PROXY_VAR,
                           TRUST_PROXY_VAR)
        self._sessions: dict[str, _Session] = {}  # sha256 of the token -> session; in memory, a restart forgets
        self._ceiling_warned = False   # `MAX_SESSIONS_TOTAL` reached: logged once per process
        # identity.google.qa_people resolved (`Authenticator._google`): the sha256 of each secret -> its address; memory only
        self._qa: dict[str, str] = dict(qa or {})
        # Set by `authenticator_for` only with AGENTOGAMI_GOOGLE_OPEN_SIGNUP=1 (hosts/open_signup.py); `None` is today's
        # invite-only refusal.
        self.open_signup: Callable[[GoogleUser], Awaitable[bool]] | None = None
        # Set by `authenticator_for` only with AGENTOGAMI_TEAM_INVITES=1 (hosts/team_routes.py): a person not on the list who
        # holds a pending team invitation joins it by signing in, before open sign-up would give them an account of their own.
        self.team_signin: Callable[[GoogleUser], Awaitable[bool]] | None = None

    def __repr__(self) -> str:
        return f"GoogleSignIn({len(self.allow)} invited)"

    # --- who is signed in ------------------------------------------------------------------------------------------

    def _expire(self) -> None:
        now = self._clock()
        self._sessions = {digest: item for digest, item in self._sessions.items() if item.expiry > now}

    def _new_session(self, user: GoogleUser) -> str:
        """A new session for `user`. Expired sessions are pruned first; past `MAX_SESSIONS_PER_PERSON` the person's OWN oldest
        session ends, never another person's; only at `MAX_SESSIONS_TOTAL` does the oldest session of all go, so the store stays
        bounded whatever the sign-ins. "Oldest" is the order the sessions were made in, not their expiry."""
        self._expire()
        token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
        self._sessions[_digest(token)] = _Session(user.email, user.name, self._clock() + SESSION_TTL_S)
        # Oldest first by the order they were made (the dict's insertion order), never by expiry: if the wall clock steps back,
        # the new session has the soonest expiry and must not be the one trimmed (review of #44, B2)
        mine = [digest for digest, item in self._sessions.items() if item.email == user.email]
        for digest in mine[:max(0, len(mine) - MAX_SESSIONS_PER_PERSON)]:
            del self._sessions[digest]
        if len(self._sessions) > MAX_SESSIONS_TOTAL and not self._ceiling_warned:
            self._ceiling_warned = True
            logger.warning("google sign-in: %d sessions held, the store's ceiling: the oldest sessions now end first, so people "
                           "may be signed out early", MAX_SESSIONS_TOTAL)
        while len(self._sessions) > MAX_SESSIONS_TOTAL:
            del self._sessions[next(iter(self._sessions))]   # the oldest made
        return token

    def session_of(self, request: Any) -> _Session | None:
        """The live session of the request's cookie whose email is still on the allow list, or `None`."""
        # Only the cookie name this host sets is read (accepted by the root): the bare name is not read on an https host,
        # where a sibling subdomain can set it. The appliance owner's session reads both names.
        token = request.cookies.get(self.session_cookie)
        if not token:
            return None
        found = self._sessions.get(_digest(token))
        if found is None or found.expiry <= self._clock() or found.email not in self.allow:
            return None
        return found

    def same_site(self, request: Any) -> bool:
        """Whether the request's `Origin` is exactly the configured `public_origin`: scheme, host and port. Not the request's
        `Host` header, which a proxy may forward as another name or port (review of the merged batch, finding 5)."""
        return self._origin is not None and _origin_key(request.headers.get("origin")) == self._origin

    def authenticate(self, request: Any, *, admin: bool = False) -> Principal | None:
        """The `Principal` of the allow entry the request's session names, or `None`. A cookie on a request that changes
        something counts only with an `Origin` that is exactly `public_origin`.

        `admin` is true only for a route under `/api/admin` (`hosts/api.py` `admin_bearer`): then a person whose entry is an
        admin is the deployment's operator principal. Every other caller leaves it false and gets the person's
        own principal, so the operator identity never reaches a route outside the admin area."""
        found = self.who(request, admin=admin)
        return None if found is None else found[0]

    def who(self, request: Any, *, admin: bool = False) -> tuple[Principal, _Allowed, str] | None:
        """`authenticate`'s answer with what the person is: `(principal, the allow entry, email)`, the entry read ONCE, so the
        principal and its `role` come from one snapshot of the list (`Authenticator.authenticate` refuses by the role)."""
        found = self.session_of(request)
        if found is None:
            return None
        if request.method in _UNSAFE and not self.same_site(request):
            return None
        allowed = self.allow.get(found.email)
        if allowed is None:   # taken off the list between the two reads (a single process: not reachable, but fail closed)
            return None
        return (allowed.operator.principal if admin and allowed.operator is not None else allowed.principal), allowed, found.email

    def drop_sessions_of(self, email: str) -> None:
        """End every session of `email` (a person the admin removed): their cookie then authenticates nothing, and does not
        come back if the same address is invited again."""
        self._sessions = {digest: item for digest, item in self._sessions.items() if item.email != email}

    def end_session(self, request: Any) -> None:
        token = request.cookies.get(self.session_cookie)
        if token:
            self._sessions.pop(_digest(token), None)

    # --- the flow --------------------------------------------------------------------------------------------------

    def limited(self, request: Any) -> bool:
        return not self._limiter.allow(client_address(request, trusted_proxy=trust_proxy()))

    def begin(self, return_to: str | None) -> tuple[str, str]:
        return start(self._client_id, self.public_origin, self._key, return_to, self._clock())

    @property
    def qa_enabled(self) -> bool:
        return bool(self._qa)

    def qa_user(self, authorization: str | None) -> GoogleUser | None:
        """The QA person whose secret is the bearer of `authorization`, or `None`. Every entry is compared, in constant time."""
        scheme, _, value = (authorization or "").partition(" ")
        if not self._qa or scheme.lower() != "bearer" or not value.strip():
            return None
        digest = hashlib.sha256(value.strip().encode("utf-8")).hexdigest()
        found = None
        for known, email in self._qa.items():
            if hmac.compare_digest(known, digest):
                found = email
        return None if found is None else GoogleUser(subject="qa", email=found, name=found.partition("@")[0])

    async def admit(self, user: GoogleUser) -> str:
        """A new session token for `user` once they are on the list (a pending team invitation and open sign-up asked first, as
        their hooks say), or `SignInRefused("not_invited")`. The one admission step of the Google callback and the QA sign-in."""
        qa = user.email in self._qa.values()
        if user.email not in self.allow and self.team_signin is not None:
            await self.team_signin(user)
        # A QA address never gets an account of its own through open sign-up: the allow list or an invitation the registry
        # accepts (`IdentityRegistry._qa_may_join`), nothing else
        if user.email not in self.allow and (qa or self.open_signup is None or not await self.open_signup(user)):
            raise SignInRefused("not_invited")
        if self.registry is not None:
            self.registry.note_name(user.email, user.name)
        if qa:
            # One session per QA address: a check signs in again and again, and its forgotten cookies should hold neither a
            # person's ten sessions nor room under the store's ceiling (`MAX_SESSIONS_PER_PERSON`, `MAX_SESSIONS_TOTAL`)
            self.drop_sessions_of(user.email)
        return self._new_session(user)

    async def finish(self, request: Any, code: str | None, state: str | None, error: str | None) -> tuple[str, str]:
        """The callback's checks: `(session token, return_to)`, or `SignInRefused` with the code to show."""
        if error or not code or len(code) > CODE_MAX_CHARS:
            raise SignInRefused("google_cancelled" if error or not code else "google_refused")
        if state is not None and len(state) > STATE_MAX_CHARS:
            raise SignInRefused("google_flow")
        flow = read_flow(request.cookies.get(FLOW_COOKIE), state, self._key, self._clock())
        self._guard.consume(flow, self._clock())  # the state works once
        try:
            user = await exchange(code, flow, self._client_id, self._client_secret, self.public_origin, self.transport,
                                  self._clock())
        except SignInRefused as refused:
            # `check_claims` answers a verified address that is not ASCII with `not_invited`; under open sign-up that is the
            # address's fault, not the list's (owner, 2026-11-04), so it says so.
            if refused.code == "not_invited" and self.open_signup is not None:
                raise SignInRefused("signup_address") from None
            raise
        return await self.admit(user), safe_return(flow["return_to"])

    def identities(self) -> list[CurrentIdentity]:
        return [identity for item in self.allow.values()
                for identity in ((item.identity,) if item.operator is None else (item.identity, item.operator))]


class RedactAuthQuery(logging.Filter):
    """Uvicorn's access log prints each request's path with its query string, and the callback's query holds the sign-in
    code and state: for `/api/auth/` paths the query is replaced by an ellipsis.

    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str)
                and args[2].startswith("/api/auth/") and "?" in args[2]):
            record.args = (*args[:2], args[2].split("?", 1)[0] + "?…", *args[3:])
        return True


def redact_access_log() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactAuthQuery) for f in access.filters):
        access.addFilter(RedactAuthQuery())


def _error_redirect(google: GoogleSignIn, code: str) -> RedirectResponse:
    logger.info("google sign-in refused: %s", code)
    response = RedirectResponse(f"/?signin_error={code}", status_code=302, headers={"Cache-Control": "no-store"})
    _clear_flow(response, google)
    return response


def _clear_flow(response: Response, google: GoogleSignIn) -> None:
    response.set_cookie(FLOW_COOKIE, "", max_age=0, path=FLOW_PATH, httponly=True, samesite="lax", secure=google.secure)


def _clear_session(response: Response) -> None:
    # Pattern from hermes-agent@0a374d16 hermes_cli/dashboard_auth/cookies.py:_clear_cookie_variants: every name variant.
    response.set_cookie(f"{HOST_PREFIX}{SESSION_COOKIE}", "", max_age=0, path="/", httponly=True, samesite="strict",
                        secure=True)
    response.set_cookie(SESSION_COOKIE, "", max_age=0, path="/", httponly=True, samesite="strict")


def auth_router(google: GoogleSignIn, authenticator: Any = None) -> APIRouter:
    """`/api/auth/...` of a host with `identity.google`: the session, start, callback and logout routes. A host without it
    has `api.session_off_router` (the same session answer, nobody signed in) and none of the rest. `authenticator` (the host's)
    lets the session answer say whether a bearer token sent with it is an operator's (`token_operator`)."""
    router = APIRouter(prefix="/api/auth")

    @router.get("/session")
    async def session(request: Request) -> JSONResponse:
        found = google.session_of(request)
        body = {"google": True, "signed_in": found is not None,
                "email": None if found is None else found.email, "name": None if found is None else found.name}
        # Studio's shell for a team member, and whether team invites are on (additive fields; off: everyone is an owner)
        registry = google.registry
        member = None if found is None or registry is None else registry.member(found.email)
        body["team"] = registry is not None and registry.team_enabled
        body["role"] = None if member is None else member.role
        owners = [] if member is None or member.team is None else registry.owners_of(member.team)
        body["team_owner_email"] = owners[0].email if owners else None
        # whether this person is the deployment's operator (their allow entry is an admin's), so Studio asks for the admin area
        # only then; their own fact, nothing about anyone else
        allowed = None if found is None else google.allow.get(found.email)
        body["operator"] = allowed is not None and allowed.operator is not None
        # a stored token (Studio sends it here when it holds one): whether it is an operator's, so Studio asks no admin route for it
        from agentogami.hosts.auth import token_is_operator
        if (token := token_is_operator(authenticator, request)) is not None:
            body["token_operator"] = token
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    redact_access_log()  # at mount, before the first callback is logged

    @router.get("/google/start", include_in_schema=False)
    async def google_start(request: Request) -> Response:
        # Not rate limited (review finding 2): /start only builds a URL and a signed cookie, holds nothing and asks Google
        # nothing; the callback is the route that costs (a token exchange), and only it is limited.
        url, flow = google.begin(request.query_params.get("return_to"))
        response = RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
        response.set_cookie(FLOW_COOKIE, flow, max_age=FLOW_SECONDS, httponly=True, samesite="lax", secure=google.secure,
                            path=FLOW_PATH)
        return response

    @router.get("/google/callback", include_in_schema=False)
    async def google_callback(request: Request) -> Response:
        if google.limited(request):
            return _error_redirect(google, "rate_limited")
        params = request.query_params
        try:
            token, return_to = await google.finish(request, params.get("code"), params.get("state"), params.get("error"))
        except SignInRefused as refused:
            return _error_redirect(google, refused.code)
        logger.info("google sign-in: a session was started")
        response = RedirectResponse(return_to, status_code=302, headers={"Cache-Control": "no-store"})
        _clear_flow(response, google)
        response.set_cookie(google.session_cookie, token, max_age=SESSION_TTL_S, path="/", httponly=True,
                            samesite="strict", secure=google.secure)
        return response

    if google.qa_enabled:
        @router.post("/qa", include_in_schema=False)
        async def qa_signin(request: Request) -> Response:
            # The operator's automated checks (the module docstring): the secret stands in for Google's answer, nothing more
            from agentogami.hosts.identity_registry import person_id

            if not google.same_site(request):
                raise HTTPException(403, "cross-site request refused")
            headers = {"Cache-Control": "no-store"}
            if google.limited(request):
                return JSONResponse({"error": "rate_limited"}, status_code=429, headers=headers)
            user = google.qa_user(request.headers.get("authorization"))
            if user is None:
                logger.warning("qa sign-in refused: the request's secret is no identity.google.qa_people entry's")
                return JSONResponse({"error": "not_a_qa_secret"}, status_code=401, headers=headers)
            try:
                token = await google.admit(user)
            except SignInRefused as refused:
                logger.warning("qa sign-in refused for person %s: %s", person_id(user.email), refused.code)
                return JSONResponse({"error": refused.code}, status_code=403, headers=headers)
            logger.info("qa sign-in: a session was started for person %s", person_id(user.email))
            response = JSONResponse({"signed_in": True}, headers=headers)
            response.set_cookie(google.session_cookie, token, max_age=SESSION_TTL_S, path="/", httponly=True,
                                samesite="strict", secure=google.secure)
            return response

    @router.post("/logout")
    async def logout(request: Request) -> Response:
        if not google.same_site(request):
            raise HTTPException(403, "cross-site request refused")
        google.end_session(request)
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        _clear_session(response)
        return response

    return router
