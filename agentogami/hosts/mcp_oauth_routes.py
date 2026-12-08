"""Item C2: the routes of a client's "Sign in" to an MCP server, on the platform and on a delivered host.

- `POST /api/mcp-oauth/{name}/start`: the card's button. The signed-in person's own OAuth server, found by the discovery of
  `mcp_oauth.begin`, becomes an address to send the browser to (`{authorize_url}`), a pending grant in the person's custody,
  and a signed flow cookie.
- `GET /api/mcp-oauth/callback`: where the server sends the browser back. It has NO bearer: the session cookie is
  `SameSite=Strict` and a cross-site navigation does not carry it. The person is the one the flow cookie names, and the flow
  cookie is only good in the browser that started the flow (a link sent to someone else carries their own cookie, or none).
  Every refusal is a 302 to `/?mcp_signin=<code>&server=<name>`; the page shows a plain sentence for the code.
- `GET /api/mcp-oauth/client-metadata.json` (C3): the platform's Client ID Metadata Document, public, for a server that
  supports CIMD (its address is our `client_id` there). Only when the operator sets `AGENTOGAMI_MCP_CIMD=1` (beside
  `AGENTOGAMI_PUBLIC_ORIGIN`: "this public origin can be reached from the internet") and the origin is https; otherwise 404 and the
  start registers (DCR), exactly as in C2. With CIMD on, a CIMD sign-in that never calls back before the next start means the server
  turned the browser away on its own page (RFC 6749 4.1.2.1: no redirect for an invalid client): that start, and every later one,
  registers.
- `GET /api/mcp-oauth/{name}`: the card's status (`signed_out`, `pending`, `ready`, `needs_sign_in`), never a token.

The flow cookie is the pattern of `hosts/google_signin.py`: HMAC-signed with a key made at process start (a restart
only voids sign-ins under way), `HttpOnly`, `SameSite=Lax` (the callback is a cross-site navigation), `Secure` on https, ten
minutes (`FLOW_SECONDS`, OBSERVED), and a state that works once (`FlowGuard`). The PKCE verifier and the state travel in it;
the custody keeps only the state's hash. The redirect address is the host's `public_origin` plus `CALLBACK_PATH`, never built
from a request's `Host`. A host with no public address (`origin` None) cannot sign in and says to use a key.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from agentogami import client_mcp
from agentogami.hosts import mcp_oauth as oauth
from agentogami.hosts.delivery_limits import RateLimiter
from agentogami.hosts.google_signin import FLOW_SECONDS, HITS_PER_ADDRESS, HITS_WINDOW_S, FlowGuard, SignInRefused, safe_return

__all__ = ["CIMD_VAR", "FLOW_COOKIE", "ORIGIN_VAR", "cimd_allowed", "mcp_oauth_router", "public_origin_of"]

logger = logging.getLogger(__name__)

FLOW_COOKIE = "agentogami_mcp_flow"
FLOW_PATH = "/api/mcp-oauth"
CODE_MAX_CHARS = 2048        # OBSERVED: hosts/google_signin.py CODE_MAX_CHARS
STATE_MAX_CHARS = 512        # OBSERVED: hosts/google_signin.py STATE_MAX_CHARS
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_NO_ORIGIN = ("This address cannot be signed in to from here: the platform has no public address set for sign-in "
              "callbacks. Connect the server with a key instead.")


ORIGIN_VAR = "AGENTOGAMI_PUBLIC_ORIGIN"


def public_origin_of(authenticator, environ=None) -> str | None:
    """The address people reach this host at, for the callback: Studio's Google sign-in setting when the host has one, else
    `AGENTOGAMI_PUBLIC_ORIGIN` (a delivered host's operator). One plain origin: https, or http for a loopback host (a developer's
    machine); no user, path or query. None: this host cannot be signed in to from, and the card says to use a key."""
    import os
    from urllib.parse import urlsplit
    google = getattr(authenticator, "google", None)
    value = getattr(google, "public_origin", None) if google is not None else (os.environ if environ is None else environ).get(ORIGIN_VAR)
    try:
        parts = urlsplit(value or "")
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if (not host or parts.username is not None or parts.password is not None or parts.query or parts.fragment or parts.path not in ("", "/")
            or not (parts.scheme == "https" or (parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")))):
        return None
    return f"{parts.scheme}://{host if ':' not in host else '[' + host + ']'}{'' if port is None else ':' + str(port)}"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


CIMD_VAR = "AGENTOGAMI_MCP_CIMD"


def cimd_allowed(environ=None) -> bool:
    """Whether the operator says this host's public origin (`AGENTOGAMI_PUBLIC_ORIGIN`) can be reached from the internet, so a server
    may fetch our Client ID Metadata Document there: `AGENTOGAMI_MCP_CIMD=1` and nothing else. NET-NEW: the authorization server, not
    the person's browser, fetches the document, so a host on a tailnet or a private https address cannot be seen by it; and a server
    that cannot fetch it turns the browser away on its own error page, with no redirect back to us (RFC 6749 4.1.2.1), so we could
    not tell. Off by default: dynamic registration, exactly as before C3."""
    import os
    return (os.environ if environ is None else environ).get(CIMD_VAR) == "1"


def mcp_oauth_router(authenticator, *, service, find, origin: str | None, allow_private: bool, client_factory,
                     clock=time.time, key: bytes | None = None, cimd: bool = False) -> APIRouter:
    """`service` has `grant_get` / `grant_update` (CredentialService); `find(owner, name)` gives `(module, declaration)` of the
    person's server or None; `origin` is the host's public address (`https://host[:port]`) or None; `client_factory` makes the
    guarded `httpx` client."""
    from agentogami.hosts.api import bearer
    actor = Annotated[Any, Depends(bearer(authenticator))]
    name_type = Annotated[str, Path(pattern=_NAME.pattern)]
    router = APIRouter(prefix=FLOW_PATH)
    signing = hmac.new(key or secrets.token_bytes(32), b"agentogami mcp oauth flow v1", hashlib.sha256).digest()
    guard = FlowGuard()
    # a person starts at most as many sign-ins as Google sign-in allows an address (OBSERVED: hosts/google_signin.py
    # HITS_PER_ADDRESS per HITS_WINDOW_S); each start registers a client at someone else's server
    limiter = RateLimiter(window_seconds=HITS_WINDOW_S, max_requests=HITS_PER_ADDRESS, clock=clock)
    secure = bool(origin and origin.startswith("https://"))
    redirect_uri = None if origin is None else origin.rstrip("/") + oauth.CALLBACK_PATH
    document = oauth.client_metadata(origin) if cimd else None     # C3: None unless the operator allows CIMD and the origin is https

    def sign(body: str) -> str:
        return _b64(hmac.new(signing, body.encode(), hashlib.sha256).digest())

    def owner_of(principal) -> tuple[str, str, str]:
        return (principal.client_id, principal.tenant_id, principal.subject_id)

    async def declaration_of(owner, name):
        found = await asyncio.to_thread(find, owner, name)
        if found is None or client_mcp.auth_of(found[1])[0] != "oauth":
            return None
        return found[1]

    def vault_for(principal, declaration):
        return oauth.ServiceVault(service, principal, client_mcp.ref_of(declaration))

    def back(name: str, code: str, to: str = "/", *, genuine: bool = False) -> Response:
        """The redirect to the page. The flow cookie is cleared only when the callback was genuine (its cookie is ours and its
        state is this browser's flow): a link from any other site must not be able to end a sign-in that is under way."""
        answer = RedirectResponse(f"{to}{'&' if '?' in to else '?'}mcp_signin={code}&server={name}", status_code=302)
        answer.headers["Cache-Control"] = "no-store"
        if genuine:
            answer.delete_cookie(FLOW_COOKIE, path=FLOW_PATH)
        return answer

    @router.get("/client-metadata.json", include_in_schema=False)
    async def client_metadata():
        """Our Client ID Metadata Document: public on purpose (the authorization server fetches it, with no sign-in), static, and it
        holds no secret. Declared before `/{name}`; `.json` is not a server name."""
        if document is None:
            return JSONResponse({"code": "no_public_origin"}, 404)
        return JSONResponse(document, headers={"Cache-Control": "public, max-age=3600"})

    @router.post("/{name}/start")
    async def start(name: name_type, request: Request, principal: actor):
        # a request the browser's cookie authenticates must come from our own page (a token in a header cannot be forged by a site)
        if origin is not None and "authorization" not in request.headers and request.headers.get("origin", "").rstrip("/") != origin.rstrip("/"):
            return JSONResponse({"code": "origin", "message": "This request did not come from the platform's own page."}, 403)
        owner = owner_of(principal)
        declaration = await declaration_of(owner, name)
        if declaration is None:
            return JSONResponse({"code": "unknown_server"}, 404)
        key = "\x1f".join(owner)
        if not limiter.allow(key):
            return JSONResponse({"code": "rate_limited", "message": "Too many sign-in attempts. Wait a little and try again."}, 429,
                                headers={"Retry-After": str(limiter.retry_after(key))})
        if redirect_uri is None:
            return JSONResponse({"code": "no_public_origin", "message": _NO_ORIGIN}, 409)
        scope = declaration["auth"].get("scope")
        try:
            sent = await request.json() if request.headers.get("content-type", "").startswith("application/json") else None
        except ValueError:
            sent = None
        return_to = safe_return(sent.get("return_to") if isinstance(sent, dict) and isinstance(sent.get("return_to"), str) else None)
        try:
            before = oauth.parse((await vault_for(principal, declaration).get())[1])
            # C3: a server that once turned our document away is registered by DCR from then on (never the same refusal twice)
            earlier = oauth.open_flow(before)
            refused = (before is not None and before["url"] == declaration["url"]
                       and (before.get("cimd_refused") is True
                            # with CIMD allowed: a CIMD sign-in still open that never called back means the server turned the browser away
                            # on its own page (RFC 6749 4.1.2.1 forbids a redirect to us then): this one registers, and so does every later one
                            or (earlier is not None and earlier["client"].get("registration") == "cimd" and not earlier.get("returned"))))
            async with client_factory() as client:
                address, pending, state = await oauth.begin(url=declaration["url"], scope=scope, redirect_uri=redirect_uri,
                                                            client=client, allow_private=allow_private,
                                                            client_metadata_url=None if document is None or refused else document["client_id"])
            if refused:
                pending["cimd_refused"] = True              # (not in the binding) kept through the new grant, so the next one registers too

            async def keep(revision, text):
                # a grant the person already has keeps working: the new flow is its own field until it finishes
                return None, oauth.attach(text, pending)
            await oauth.ServiceVault(service, principal, client_mcp.ref_of(declaration)).update(keep)
        except oauth.OAuthRefused as refused:
            logger.warning("MCP sign-in not started (%s): %s", refused.code, name)
            return JSONResponse({"code": refused.code, "message": refused.plain}, 422)
        flow = {"state": state, "owner": list(owner), "name": name, "return_to": return_to,
                "exp": int(clock() + FLOW_SECONDS)}
        body = _b64(json.dumps(flow, separators=(",", ":")).encode())
        response = JSONResponse({"authorize_url": address})
        response.set_cookie(FLOW_COOKIE, body + "." + sign(body), max_age=FLOW_SECONDS, path=FLOW_PATH, httponly=True,
                            samesite="lax", secure=secure)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def error_returned(name: str, owner: tuple, state: str, error: str, issuer: str | None) -> str:
        """The server sent the browser back with an `error`. The flow is marked as returned (so a later start does not read it as one
        that never came back). If the error was `invalid_client` / `unauthorized_client` at our CIMD document, from the issuer the
        sign-in began with, remember that (`oauth.refuse_cimd`) and say so; any other is an ordinary cancel."""
        current = await authenticator.current(*owner)
        declaration = None if current is None else await declaration_of(owner, name)
        if declaration is None:
            return "cancelled"

        async def change(revision, text):
            state_hash = hashlib.sha256(state.encode()).hexdigest()
            new = oauth.refuse_cimd(text, state_hash, issuer_param=issuer, check_issuer=True) if error in oauth.CLIENT_REFUSED else None
            return new is not None, new if new is not None else oauth.note_return(text, state_hash)
        return "cimd_refused" if await vault_for(current.principal, declaration).update(change) else "cancelled"

    @router.get("/callback", include_in_schema=False)
    async def callback(request: Request):
        query = request.query_params
        flow = None
        try:
            cookie, state = request.cookies.get(FLOW_COOKIE), query.get("state")
            if not cookie or "." not in cookie or not state or len(state) > STATE_MAX_CHARS:
                raise SignInRefused("google_flow")
            body, signature = cookie.rsplit(".", 1)
            if not _same(signature, sign(body)):
                raise SignInRefused("google_flow")
            flow = json.loads(_unb64(body))
            name, owner = flow["name"], tuple(flow["owner"])
            if (not isinstance(name, str) or not _NAME.fullmatch(name) or len(owner) != 3 or not all(isinstance(x, str) for x in owner)
                    or flow["exp"] < clock() or not _same(flow["state"], state)):
                raise SignInRefused("google_flow")
            guard.consume(flow, clock())       # a flow's state works once
        except (SignInRefused, ValueError, KeyError, TypeError):
            logger.warning("MCP sign-in refused (flow)")
            return back("unknown" if flow is None or not isinstance(flow.get("name"), str) or not _NAME.fullmatch(flow["name"])
                        else flow["name"], "flow")
        to = safe_return(flow.get("return_to") if isinstance(flow.get("return_to"), str) else None)
        if query.get("error") is not None:
            answer = "cancelled"
            try:
                answer = await error_returned(name, tuple(flow["owner"]), state, query.get("error"),
                                              query.get("iss") if len(query.get("iss") or "") <= 2048 else "")
            except Exception:   # noqa: BLE001 - nothing is remembered; the person sees an ordinary cancel
                answer = "cancelled"
            logger.warning("MCP sign-in ended by the server (%s): %s", answer, name)
            return back(name, answer, to, genuine=True)
        code, issuer = query.get("code"), query.get("iss")
        if not code or len(code) > CODE_MAX_CHARS or (issuer is not None and len(issuer) > 2048):
            return back(name, "flow", to, genuine=True)
        try:
            current = await authenticator.current(*owner)
            principal = None if current is None else current.principal
            declaration = None if principal is None else await declaration_of(owner, name)
            if principal is None or declaration is None:
                return back(name, "refused", to, genuine=True)
            scope = declaration["auth"].get("scope")

            async def exchange(revision, text):
                pending = oauth.open_flow(oauth.parse(text))      # the flow beside a working grant, or the grant while only pending
                if (pending is None
                        or not _same(pending.get("state_hash", ""), hashlib.sha256(state.encode()).hexdigest())):
                    raise oauth.OAuthRefused("flow", "this sign-in was replaced by a newer one")
                if pending["url"] != declaration["url"] or pending.get("scope") != scope:
                    raise oauth.OAuthRefused("changed", "the server was changed while you were signing in: sign in again")
                try:
                    async with client_factory() as client:
                        ready = await oauth.finish(pending=pending, code=code, issuer_param=issuer,
                                                   client=client, now=clock(), allow_private=allow_private)
                except oauth.OAuthRefused as refused:
                    # the server turned our document away: remember it (the flow ends; a working grant keeps working). Any other
                    # refusal leaves the flow, marked as returned (the server did call back)
                    return refused, (oauth.refuse_cimd(text, pending["state_hash"]) if refused.code == "cimd_refused"
                                     else oauth.note_return(text, pending["state_hash"]))
                return None, oauth.dump(ready)
            outcome = await vault_for(principal, declaration).update(exchange)
            if outcome is not None:
                raise outcome
        except oauth.OAuthRefused as refused:
            logger.warning("MCP sign-in refused (%s): %s", refused.code, name)
            return back(name, refused.code, to, genuine=True)
        except Exception:   # noqa: BLE001 - a failure here could quote a value: the log says the server's name only
            logger.warning("MCP sign-in failed: %s", name)
            return back(name, "unavailable", to, genuine=True)
        return back(name, "ok", to, genuine=True)

    @router.get("/{name}")
    async def status(name: name_type, principal: actor):
        declaration = await declaration_of(owner_of(principal), name)
        if declaration is None:
            return JSONResponse({"code": "unknown_server"}, 404)
        try:
            grants = oauth.Grants(vault_for(principal, declaration), ref=client_mcp.ref_of(declaration), url=declaration["url"],
                                  scope=declaration["auth"].get("scope"), client_factory=client_factory, allow_private=allow_private,
                                  clock=clock)
            state = await grants.status()
        except Exception:   # noqa: BLE001
            state = "signed_out"
        response = JSONResponse({"state": state, "host": client_mcp.host_of(declaration), "can_sign_in": redirect_uri is not None,
                                 "scope": declaration["auth"].get("scope")})
        response.headers["Cache-Control"] = "no-store"
        return response

    return router


def mount_for(kernel, authenticator, service, *, platform: bool) -> APIRouter:
    """The router for a host: the client's root finds the person's servers, the address comes from `public_origin_of`, and the
    guard is the one `hosts/client_mcp.for_host` gives the host's runtime (a platform host reaches public addresses only; a
    delivered host's operator may allow its private network)."""
    from agentogami.adapters.http.mcp_guard import mcp_client_factory
    from agentogami.hosts import client_mcp as host_mcp
    allow_private = host_mcp.PLATFORM_ALLOW_PRIVATE if platform else host_mcp.private_network_allowed(platform=False)

    def find(owner, name):
        return host_mcp.find(kernel.client.root, owner, name=name)

    def client_factory():
        return mcp_client_factory(allow_private_network=allow_private, limit=oauth.RESPONSE_LIMIT)()
    return mcp_oauth_router(authenticator, service=service, find=find, origin=public_origin_of(authenticator),
                            allow_private=allow_private, client_factory=client_factory, clock=lambda: kernel.clock().timestamp(),
                            cimd=cimd_allowed())
