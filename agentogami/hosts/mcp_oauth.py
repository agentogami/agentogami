"""Item C2 (design 10.5, 8.1): OAuth 2.1 sign-in to a client-added MCP server, and its refresh.
Item C3: the platform publishes one Client ID Metadata Document (CIMD) and uses its address as the `client_id` at a
server that advertises `client_id_metadata_document_supported`; dynamic registration stays the fallback (see below).

The client never sees a token. They click "Sign in" on a card; the platform finds the server's authorization server
(RFC 9728 protected-resource metadata, RFC 8414 authorization-server metadata), registers itself there (RFC 7591, when the
server offers it), sends the browser to sign in with PKCE `S256` and the `resource` parameter (RFC 7636, RFC 8707), and
exchanges the code that comes back to our callback. What it gets, the *grant*, is one JSON text kept in the client's credential
custody (kind `mcp_oauth`, which no connector or HTTP route can read or write). It holds the access and refresh tokens, so it
is never in chat, a log, a transcript or an export.

This module is the protocol and the grant, nothing else: it takes an `httpx` client (the guarded one of `adapters/http/
mcp_guard.py` in production, so every metadata, registration and token URL is checked at connection time too) and a vault
(`get` / `update` under the credential's row lock). The routes are `mcp_oauth_routes.py`; the run-time token is `Grants`.

What it refuses, in plain words (`OAuthRefused.plain`): a URL that is not https (or, on a delivered host with the operator's
flag, a private address), a server that offers no PKCE `S256`, no dynamic registration (the client uses a key instead), a
resource that is not the server's own, a response that is not a bearer token, and any redirect. A grant is bound to the
server's address, the requested scope and the issuer: a changed one is "sign in again", never a reuse of an old token.

Client identity (C3, MCP authorization spec 2026-07-28 deprecates DCR for CIMD): when the operator allows it (`AGENTOGAMI_MCP_CIMD=1`,
routes) and the authorization server's metadata says
`client_id_metadata_document_supported: true` and the platform's public origin is https, the `client_id` is the address of
`client_metadata(origin)` (served by the routes, no secret in it, `token_endpoint_auth_method` none) and nothing is registered.
Otherwise the client registers as before (RFC 7591). A server with neither still gets "use a key". The grant records which
(`client.registration`: `cimd` or `dcr`); a refresh sends the grant's own `client.id`, so it is the same client as the sign-in.

Refresh: 120 s before expiry, once per credential at a time (an in-process lock, then the row lock with a second look at
the grant, so two processes use a refresh token once). A refresh whose answer was lost after it was sent may have used the
token up (they rotate): it is never sent again, and the grant asks for a new sign-in (I7). A refusal (`invalid_grant` and the
like) asks for a new sign-in; a refresh that could not be sent, or an answer of 429 or 5xx, changes nothing and is tried later.

Benchmark: OpenCode opencode@aec0b9a packages/opencode/src/mcp/oauth-provider.ts (client information and tokens kept per
server URL and dropped when the URL differs; `needs_auth`; dynamic registration; a state per flow) and mcp/auth.ts
(`getForUrl`); Hermes hermes-agent@89a6e05d tools/mcp_oauth_provider.py (`_RefreshCompletedByPeer`, the refresh fence,
`enforce_refresh_token_issuer`, a token endpoint that answers `invalid_grant`) and mcp_oauth_manager.py (`handle_401`: one
recovery per failed token, `needs_reauth`); the `mcp` SDK 1.28.1 `mcp.client.auth` (discovery URL builders, the metadata and
registration models). Their providers block on an interactive callback and keep tokens in a file; neither fits a server that
serves many people, so the flow, the vault and the single flight are ours.

Benchmark (C3): CIMD -> the `mcp` SDK 1.28.1 `mcp.client.auth.utils` (`is_valid_client_metadata_url`: https and a non-root path;
`should_use_client_metadata_url`: the server advertises it and the client has a URL; `create_client_info_from_metadata_url`: the
URL is the client_id, method none) and oauth2.py step 4 (CIMD first, else DCR); Hermes hermes-agent@89a6e05d tools/mcp_oauth.py
`_is_valid_cimd_url` (also no userinfo, fragment or dot segment), `_maybe_use_cimd` (CIMD only for a public client with no secret),
website/static/oauth/client-metadata.json (client_id = its own URL, no secret) and tests/tools/test_mcp_cimd.py (the document names
itself, holds no secret, redirect URIs are the ones used); OpenCode opencode@aec0b9a has no CIMD (DCR only). Hermes is a local
tool and publishes a loopback document; ours is one https document for the platform's one callback. Adopted with changes:
Hermes's durable "server rejected our document, use DCR" mark (`mark_cimd_rejected`, a file per server): ours is
`cimd_refused` on the person's grant for that server's address (`refuse_cimd`), set when the token endpoint or the authorization
page answers `invalid_client` / `unauthorized_client` to a CIMD client; the next sign-in registers (DCR) and so does every later one. No reference contradicts the SDK's reading of the spec's CIMD rule.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

import httpcore
import httpx
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls, build_protected_resource_metadata_discovery_urls,
    extract_resource_metadata_from_www_auth, is_valid_client_metadata_url)
from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata
from mcp.shared.auth_utils import check_resource_allowed, resource_url_from_server_url

from agentogami.adapters.http.mcp_guard import checked_mcp_url
from agentogami.adapters.http.web import WebAddressRefused, WebRequestRefused
from agentogami.contracts import Secret, SecretErrorKind, SecretUnavailable

__all__ = ["GRANT_KIND", "CALLBACK_PATH", "Grants", "NeedsSignIn", "OAuthRefused", "ServiceVault", "Vault", "begin", "bind_of",
           "CIMD_REFUSED", "CLIENT_METADATA_PATH", "CLIENT_REFUSED", "client_metadata", "client_metadata_url", "dump", "finish", "fingerprint", "note_return", "parse", "refuse_cimd"]

GRANT_KIND = "mcp_oauth"                       # the credential kind of a grant: no connector, no HTTP route reads or writes it
CALLBACK_PATH = "/api/mcp-oauth/callback"
CLIENT_METADATA_PATH = "/api/mcp-oauth/client-metadata.json"     # C3: where the platform publishes its CIMD document
SKEW_S = 120.0            # OBSERVED: adapters/http/connector.py TOKEN_SKEW_S (Hermes DEFAULT_TOKEN_SKEW_SECONDS): renew 120 s early
TIMEOUT_S = 20.0          # OBSERVED: adapters/http/connector.py TOKEN_TIMEOUT_S (Hermes MicrosoftGraphTokenProvider timeout=20.0)
RESPONSE_LIMIT = 64 * 1024   # OBSERVED: hosts/google_signin.py RESPONSE_LIMIT: a metadata, registration or token answer is small
MAX_GRANT_BYTES = 16 * 1024  # NET-NEW: a grant is two tokens and a few URLs; more is refused
MAX_TOKEN_CHARS = 8 * 1024   # NET-NEW: a token longer than this is not one we keep (JWTs are about 1-2 KiB)
MAX_LIFETIME_S = 366 * 86400.0   # NET-NEW: an `expires_in` beyond a year is read as a year
FRESH_REJECT_S = 60.0     # NET-NEW: a token the server refuses within 60 s of being issued means the server does not accept this grant
CLIENT_REFUSED = frozenset({"invalid_client", "unauthorized_client"})   # a server turning our app away (RFC 6749 5.2, 4.1.2.1)
CIMD_REFUSED = "the server did not accept our app: click Sign in again"
CLIENT_NAME = "agentogami"  # NET-NEW: the name shown on the sign-in page of the server
_DEAD = frozenset({"invalid_grant", "invalid_client", "unauthorized_client", "invalid_token", "access_denied"})
_PROBE = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
          "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": CLIENT_NAME, "version": "0"}}}
SIGN_IN_AGAIN = "the sign-in to this MCP server expired or was taken back: ask the client to sign in again on its card"


class OAuthRefused(Exception):
    """A sign-in step that cannot go on. `code` is a word for the card; `plain` is a sentence for the client (never a URL
    with a secret, a code or a token)."""

    def __init__(self, code: str, plain: str):
        self.code, self.plain = code, plain
        super().__init__(code)


class NeedsSignIn(SecretUnavailable):
    """The grant is missing, expired beyond refresh, taken back or for another address or scope. The adapter shows `plain`."""

    plain = SIGN_IN_AGAIN

    def __init__(self, ref: str):
        super().__init__(ref, SecretErrorKind.NOT_CONFIGURED)


class _CimdGone(NeedsSignIn):
    """The refresh was turned away as `invalid_client` / `unauthorized_client` for a client that is our CIMD document (C3)."""


class _Transient(Exception):
    """The refresh could not be sent or the server was busy: nothing changed, try later."""


class Vault(Protocol):
    """Where a grant is kept: one credential's text, with its revision. `update` runs `change(revision, text)` under the row
    lock (and may await a network call inside); it returns what `change` returns as `(result, new_text_or_None)`."""

    async def get(self) -> tuple[int | None, str | None]: ...
    async def update(self, change: Callable[[int | None, str | None], Awaitable[tuple[Any, str | None]]]) -> Any: ...


class ServiceVault:
    """A person's one grant in the credential service's custody (`CredentialService.grant_get` / `grant_update`)."""

    def __init__(self, service: Any, actor: Any, ref: str):
        self._service, self._actor, self._ref = service, actor, ref

    async def get(self) -> tuple[int | None, str | None]:
        return await self._service.grant_get(self._actor, self._ref)

    async def update(self, change: Callable[[int | None, str | None], Awaitable[tuple[Any, str | None]]]) -> Any:
        return await self._service.grant_update(self._actor, self._ref, change)


# ---- the shape of a grant ---------------------------------------------------------------------------------------------------

def fingerprint(url: str, scope: str | None, issuer: str, resource: str) -> str:
    """What a grant is for: the server's address, the scope asked for, the issuer and the resource. Any change is a new sign-in."""
    return hashlib.sha256(json.dumps(["agentogami.mcp-oauth.v1", url, scope, issuer, resource],
                                     separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def bind_of(grant: dict) -> str:
    return fingerprint(grant["url"], grant.get("scope"), grant["issuer"], grant["resource"])


def parse(text: str | None) -> dict | None:
    """The grant in `text`, or None when there is none or it is not one of ours (never an error, never a partial grant)."""
    if not isinstance(text, str) or len(text.encode()) > MAX_GRANT_BYTES:
        return None
    try:
        grant = json.loads(text)
        if (not isinstance(grant, dict) or grant.get("v") != 1 or grant.get("status") not in ("pending", "ready", "needs_sign_in")
                or not all(isinstance(grant.get(key), str) for key in ("url", "issuer", "resource", "token_endpoint", "bind"))
                or not isinstance(grant.get("client"), dict) or not isinstance(grant["client"].get("id"), str)
                or grant["bind"] != bind_of(grant)):
            return None
        following = grant.get("next")
        if following is not None and not _flow_ok(following):
            del grant["next"]               # a damaged flow beside a grant is dropped; the grant itself stands
        return grant
    except (ValueError, TypeError, KeyError):
        return None


def _flow_ok(flow: Any) -> bool:
    try:
        return (isinstance(flow, dict) and flow.get("status") == "pending" and isinstance(flow.get("state_hash"), str)
                and isinstance(flow.get("verifier"), str) and isinstance(flow.get("client"), dict)
                and all(isinstance(flow.get(key), str) for key in ("url", "issuer", "resource", "token_endpoint", "bind"))
                and flow["bind"] == bind_of(flow))
    except (KeyError, TypeError):
        return False


def attach(text: str | None, pending: dict) -> str:
    """The vault text with `pending` as the open sign-in. A grant the person already has (working, or asking to sign in again)
    keeps its tokens and carries the flow in its own field `next`; only `finish` replaces tokens. With no grant, the pending
    flow is the whole text."""
    existing = parse(text)
    if existing is not None and existing["status"] in ("ready", "needs_sign_in"):
        return dump({**existing, **({"cimd_refused": True} if pending.get("cimd_refused") else {}), "next": pending})
    return dump(pending)


def open_flow(grant: dict | None) -> dict | None:
    """The sign-in waiting for its callback: the grant itself while it is only pending, else its `next`."""
    if grant is None:
        return None
    return grant if grant["status"] == "pending" else grant.get("next")


def refuse_cimd(text: str | None, state_hash: str, *, issuer_param: str | None = None, check_issuer: bool = False) -> str | None:
    """The vault text after the server turned our CIMD document away in the sign-in whose state hash is `state_hash`: the open flow is
    over (its PKCE verifier and state are gone), `cimd_refused` is on the grant so the next sign-in registers by DCR, and a working
    grant keeps its tokens. None when there is no such CIMD flow (nothing to remember). With `check_issuer` (the answer came to the
    callback as an `error`), the `iss` of the callback must pass the check `finish` applies (RFC 9207): the answer of another
    sign-in server remembers nothing."""
    grant = parse(text)
    flow = open_flow(grant)
    if flow is None or flow.get("state_hash") != state_hash or flow["client"].get("registration") != "cimd":
        return None
    if check_issuer and not (issuer_param.rstrip("/") == flow["issuer"].rstrip("/") if issuer_param is not None else not flow.get("iss_param")):
        return None
    kept = {k: v for k, v in grant.items() if k not in ("next", "verifier", "state_hash")}
    if kept["status"] == "pending":
        kept["status"] = "needs_sign_in"
    return dump({**kept, "cimd_refused": True})


def note_return(text: str | None, state_hash: str) -> str | None:
    """The vault text with the open flow of `state_hash` marked `returned`: the server did send the browser back to our callback
    (a cancel, a refusal), so a later start does not read it as a sign-in that never came back. None when there is no such flow."""
    grant = parse(text)
    flow = open_flow(grant)
    if flow is None or flow.get("state_hash") != state_hash:
        return None
    return dump({**grant, "returned": True} if grant is flow else {**grant, "next": {**flow, "returned": True}})


def dump(grant: dict) -> str:
    """The vault text of a grant (bounded)."""
    text = json.dumps(grant, separators=(",", ":"), sort_keys=True)
    if len(text.encode()) > MAX_GRANT_BYTES:
        raise OAuthRefused("token", "the server sent more than a sign-in can keep")
    return text


# ---- the client's own identity document (CIMD, C3) --------------------------------------------------------------------------

def client_metadata_url(origin: str | None) -> str | None:
    """The address of our CIMD document, which is also our `client_id` there; None unless the public origin is https (a server
    fetches the document itself, so an http or missing origin cannot publish one). The origin is `public_origin_of`'s plain one."""
    if not isinstance(origin, str) or not origin.startswith("https://"):
        return None
    url = origin.rstrip("/") + CLIENT_METADATA_PATH
    return url if is_valid_client_metadata_url(url) and urlsplit(url).hostname else None


def client_metadata(origin: str | None) -> dict | None:
    """The Client ID Metadata Document of this platform (public, static, no secret), or None without an https origin. Its
    `client_id` is its own address; the scope is not in it (each sign-in asks for its server's scope)."""
    url = client_metadata_url(origin)
    if url is None:
        return None
    return {"client_id": url, "client_name": CLIENT_NAME, "redirect_uris": [origin.rstrip("/") + CALLBACK_PATH],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "token_endpoint_auth_method": "none"}


# ---- the requests -----------------------------------------------------------------------------------------------------------

def _same_issuer(a: str, b: str) -> bool:
    """Whether two issuer identifiers are the same address (case of scheme and host and a trailing slash do not count)."""
    left, right = urlsplit(a), urlsplit(b)
    return ((left.scheme.lower(), (left.hostname or "").lower(), left.port, left.path.rstrip("/"), left.query)
            == (right.scheme.lower(), (right.hostname or "").lower(), right.port, right.path.rstrip("/"), right.query))


def _url(value: Any, allow_private: bool, what: str) -> str:
    """An address the server named (untrusted): https (or, with the operator's flag, http on a private network), no password,
    key or query, and not a private or metadata address on our platform. The guarded client checks again at connection time."""
    refusal = OAuthRefused("insecure", f"the server named an address for {what} that this platform will not use")
    if not isinstance(value, str) or (not value.startswith("https://") and not (allow_private and value.startswith("http://"))):
        raise refusal
    try:
        checked_mcp_url(value, allow_private)
    except (WebAddressRefused, WebRequestRefused, ValueError):
        raise refusal from None
    return value


_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpcore.ConnectError, httpcore.ConnectTimeout,
             WebAddressRefused, WebRequestRefused)


class _NotSent(Exception):
    pass


async def _send(client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
    """One request, bounded. A 3xx is an answer, never followed (a redirect would carry the credentials elsewhere)."""
    try:
        response = await asyncio.wait_for(client.send(request, follow_redirects=False), TIMEOUT_S)
        await response.aread()
    except _NOT_SENT as error:
        raise _NotSent from error
    if len(response.content) > RESPONSE_LIMIT:
        raise OAuthRefused("refused", "the server's answer was too large")
    return response


def _json(response: httpx.Response) -> dict | None:
    try:
        value = response.json()
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


async def _discover(url: str, client: httpx.AsyncClient, allow_private: bool) -> tuple[OAuthMetadata, str, str, bool]:
    """(authorization-server metadata, the resource, the issuer, whether it sends `iss` back, RFC 9207), or `OAuthRefused`."""
    unreachable = OAuthRefused("discovery", "the server could not be reached to start the sign-in")
    _url(url, allow_private, "the server")
    try:
        probe = await _send(client, httpx.Request("POST", url, json=_PROBE, headers={
            "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": _PROBE["params"]["protocolVersion"]}))
    except (_NotSent, httpx.HTTPError, httpcore.NetworkError, asyncio.TimeoutError):
        raise unreachable from None
    if probe.status_code != 401:
        raise OAuthRefused("not_oauth", "this server does not ask for a sign-in: connect it with a key, or without one")
    hint = extract_resource_metadata_from_www_auth(probe)
    resource_url = resource_url_from_server_url(url)
    prm: ProtectedResourceMetadata | None = None
    for candidate in build_protected_resource_metadata_discovery_urls(hint, url):
        try:
            _url(candidate, allow_private, "its sign-in description")
            found = await _send(client, httpx.Request("GET", candidate))
        except OAuthRefused:
            continue                        # a hint that points somewhere we will not go: the well-known address is next
        except (_NotSent, httpx.HTTPError, httpcore.NetworkError, asyncio.TimeoutError):
            continue
        try:
            prm = ProtectedResourceMetadata.model_validate_json(found.content) if found.status_code == 200 else None
        except ValueError:
            prm = None
        if prm is not None:
            break
    if prm is not None:
        if not check_resource_allowed(requested_resource=resource_url, configured_resource=str(prm.resource)):
            raise OAuthRefused("discovery", "the server's sign-in description is for another address")
        auth_base = str(prm.authorization_servers[0]) if prm.authorization_servers else None
        resource = str(prm.resource)
    else:
        auth_base, resource = None, resource_url
    if auth_base is not None:
        _url(auth_base, allow_private, "its sign-in server")
    metadata: OAuthMetadata | None = None
    sends_iss = False
    for candidate in build_oauth_authorization_server_metadata_discovery_urls(auth_base, url):
        try:
            _url(candidate, allow_private, "its sign-in server")
            found = await _send(client, httpx.Request("GET", candidate, headers={"MCP-Protocol-Version": _PROBE["params"]["protocolVersion"]}))
        except OAuthRefused:
            continue
        except (_NotSent, httpx.HTTPError, httpcore.NetworkError, asyncio.TimeoutError):
            continue
        if found.status_code == 200:
            try:
                metadata = OAuthMetadata.model_validate_json(found.content)
            except ValueError:
                metadata = None
            if metadata is not None:
                sends_iss = (_json(found) or {}).get("authorization_response_iss_parameter_supported") is True
                break
        elif 300 <= found.status_code < 400 or found.status_code >= 500:
            break
    if metadata is None:
        raise OAuthRefused("discovery", "the server did not describe where to sign in")
    # RFC 8414 section 3.3: the issuer in the document is the authorization server it was fetched for. Without this a server
    # could name another server as its issuer and keep its own token endpoint: it would be sent the code and our PKCE verifier
    # and could redeem them at the real one. (Fallback with no protected-resource description: the server's own origin.)
    expected = auth_base if auth_base is not None else f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
    if not _same_issuer(str(metadata.issuer), expected):
        raise OAuthRefused("discovery", "the server's sign-in description names a different sign-in server than the one it was "
                                        "found at, so it is not used")
    for what, value in (("signing in", metadata.authorization_endpoint), ("the token exchange", metadata.token_endpoint),
                        ("registering", metadata.registration_endpoint)):
        if value is not None:
            _url(str(value), allow_private, what)
    if "S256" not in (metadata.code_challenge_methods_supported or []):
        raise OAuthRefused("pkce", "the server's sign-in does not support the safe (PKCE) method this platform requires: "
                                   "connect it with a key instead")
    return metadata, resource, str(metadata.issuer).rstrip("/"), sends_iss


async def begin(*, url: str, scope: str | None, redirect_uri: str, client: httpx.AsyncClient, allow_private: bool = False,
                client_metadata_url: str | None = None) -> tuple[str, dict, str]:
    """Start one sign-in. Returns (the address to send the browser to, the pending flow to keep, the state). The state goes in the
    signed flow cookie and the vault keeps its hash only; the PKCE verifier stays in the pending flow, sealed in custody, and
    never reaches the browser or the cookie. `client_metadata_url` is our CIMD document's address (None: no document, register)."""
    metadata, resource, issuer, sends_iss = await _discover(url, client, allow_private)
    secret = None
    if client_metadata_url is not None and metadata.client_id_metadata_document_supported is True:
        client_id, method, how = client_metadata_url, "none", "cimd"          # C3: the address is the client; nothing to register
    elif metadata.registration_endpoint is None:
        raise OAuthRefused("no_registration", "this server needs an app registered by hand, which this platform cannot do: "
                                              "connect it with a key instead")
    else:
        registration = {"redirect_uris": [redirect_uri], "client_name": CLIENT_NAME, "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"], "token_endpoint_auth_method": "none", **({} if scope is None else {"scope": scope})}
        try:
            response = await _send(client, httpx.Request("POST", str(metadata.registration_endpoint), json=registration))
        except (_NotSent, httpx.HTTPError, httpcore.NetworkError, asyncio.TimeoutError):
            raise OAuthRefused("registration", "the server did not accept this platform's registration") from None
        info = _json(response) if response.status_code in (200, 201) else None
        client_id = None if info is None else info.get("client_id")
        secret = None if info is None else info.get("client_secret")
        if (not isinstance(client_id, str) or not client_id or len(client_id) > 1024 or not (secret is None or (isinstance(secret, str) and len(secret) < 1024))):
            raise OAuthRefused("registration", "the server did not accept this platform's registration")
        method, how = "client_secret_post" if secret else "none", "dcr"
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
             "code_challenge": challenge, "code_challenge_method": "S256", "resource": resource,
             **({} if scope is None else {"scope": scope})}
    grant = {"v": 1, "status": "pending", "url": url, "scope": scope, "issuer": issuer, "resource": resource,
             "token_endpoint": str(metadata.token_endpoint), "redirect_uri": redirect_uri,
             "iss_param": sends_iss,
             "client": {"id": client_id, "secret": secret, "method": method, "registration": how}, "verifier": verifier,
             "state_hash": hashlib.sha256(state.encode()).hexdigest()}
    grant["bind"] = bind_of(grant)
    separator = "&" if urlsplit(str(metadata.authorization_endpoint)).query else "?"
    return str(metadata.authorization_endpoint) + separator + urlencode(query), grant, state


def _tokens(response: httpx.Response, now: float, previous_refresh: str | None) -> dict:
    """The access and refresh tokens of a token answer, or `OAuthRefused`."""
    body = _json(response) if response.status_code == 200 else None
    access = None if body is None else body.get("access_token")
    kind = None if body is None else body.get("token_type")
    refresh = None if body is None else body.get("refresh_token", previous_refresh)
    lifetime = None if body is None else body.get("expires_in")
    scope = None if body is None else body.get("scope")
    if (not isinstance(access, str) or not access or len(access) > MAX_TOKEN_CHARS or not isinstance(kind, str) or kind.lower() != "bearer"
            or not (refresh is None or (isinstance(refresh, str) and 0 < len(refresh) <= MAX_TOKEN_CHARS))
            or not (lifetime is None or (isinstance(lifetime, (int, float)) and not isinstance(lifetime, bool)
                                         and math.isfinite(lifetime) and lifetime > 0))
            or not (scope is None or isinstance(scope, str))):
        raise OAuthRefused("token", "the server's answer to the sign-in was not a usable token")
    return {"access": access, "refresh": refresh, "scope_granted": scope, "issued_at": now,
            "expires_at": None if lifetime is None else now + min(float(lifetime), MAX_LIFETIME_S)}


def _form(grant: dict, fields: dict[str, str]) -> httpx.Request:
    client = grant["client"]
    data = {**fields, "client_id": client["id"], "resource": grant["resource"]}
    if client["method"] == "client_secret_post" and client.get("secret"):
        data["client_secret"] = client["secret"]
    return httpx.Request("POST", grant["token_endpoint"], data=data, headers={"Accept": "application/json"})


async def finish(*, pending: dict, code: str, issuer_param: str | None, client: httpx.AsyncClient, now: float,
                 allow_private: bool = False) -> dict:
    """Exchange the code that came back to the callback for the grant. `issuer_param` is the `iss` of the callback (RFC 9207):
    when the server uses it, it must be the issuer this sign-in began with. Returns the ready grant (the vault text)."""
    if pending.get("status") != "pending":
        raise OAuthRefused("flow", "this sign-in is not waiting for an answer")
    if issuer_param is not None and issuer_param.rstrip("/") != pending["issuer"].rstrip("/"):
        raise OAuthRefused("flow", "the answer came from another sign-in server than the one this sign-in started with")
    # DECISION-NEEDED: a server that does not send `iss` in the callback (RFC 9207, most today) leaves the authorization-server
    # mix-up risk open beyond the issuer check at discovery: should such a server be refused, or accepted with a plain warning
    # on the card? - see docs/refactor/hermes-class/PLAN.md decision 5
    if pending.get("iss_param") and issuer_param is None:
        raise OAuthRefused("flow", "the answer did not say which sign-in server it came from")
    _url(pending["token_endpoint"], allow_private, "the token exchange")
    try:
        response = await _send(client, _form(pending, {"grant_type": "authorization_code", "code": code, "code_verifier": pending["verifier"],
                                                       "redirect_uri": pending["redirect_uri"]}))
    except (_NotSent, httpx.HTTPError, httpcore.NetworkError, asyncio.TimeoutError):
        raise OAuthRefused("token", "the server could not be reached to finish the sign-in") from None
    if (pending["client"].get("registration") == "cimd" and response.status_code in (400, 401)
            and (_json(response) or {}).get("error") in CLIENT_REFUSED):
        raise OAuthRefused("cimd_refused", CIMD_REFUSED)
    tokens = _tokens(response, now, None)
    ready = {key: value for key, value in pending.items() if key not in ("state_hash", "verifier")}
    ready.update(status="ready", **tokens)
    return ready


async def _refresh(grant: dict, client: httpx.AsyncClient, now: float, allow_private: bool) -> dict:
    """The grant with fresh tokens; `NeedsSignIn` when it is gone; `_Transient` when nothing was used up."""
    ref = grant.get("ref", "")
    _url(grant["token_endpoint"], allow_private, "the token exchange")
    try:
        response = await _send(client, _form(grant, {"grant_type": "refresh_token", "refresh_token": grant["refresh"]}))
    except _NotSent:
        raise _Transient from None
    except Exception:     # noqa: BLE001 - whatever it was, it was sent
        # sent, and the answer is lost: the refresh token may be used up, and is never sent again (I7)
        raise NeedsSignIn(ref) from None
    if response.status_code == 200:
        try:
            tokens = _tokens(response, now, grant["refresh"])
        except OAuthRefused:
            raise NeedsSignIn(ref) from None       # an answer we cannot read after the token was spent
        return {**grant, **tokens}
    if response.status_code in (400, 401):
        body = _json(response)
        if body is not None and body.get("error") in _DEAD:
            if body.get("error") in CLIENT_REFUSED and grant["client"].get("registration") == "cimd":
                raise _CimdGone(ref)
            raise NeedsSignIn(ref)
        raise _Transient
    raise _Transient          # 429, 5xx, anything else: the server did not take the token


# ---- the run-time token ------------------------------------------------------------------------------------------------------

_LOCKS: dict[Any, asyncio.Lock] = {}
_LOCK_LIMIT = 4096        # NET-NEW: bounded; an idle lock is dropped, never one that is held


def _lock_for(key: Any) -> asyncio.Lock:
    lock = _LOCKS.get(key)
    if lock is None:
        for stale in [k for k, held in _LOCKS.items() if not held.locked()][:max(0, len(_LOCKS) - _LOCK_LIMIT + 1)]:
            del _LOCKS[stale]
        lock = _LOCKS[key] = asyncio.Lock()
    return lock


_TOKEN_KEYS = ("access", "refresh", "scope_granted", "issued_at", "expires_at")
INFLIGHT_S = TIMEOUT_S + 10.0   # NET-NEW: a refresh marker younger than this may still be answered (the request's 20 s and the writes around it)
POLL_S = 0.25                   # NET-NEW: how often another process looks again while a refresh is in flight


class Grants:
    """The access token of one grant, for one server, at the moment a request is made. One per (vault, declaration)."""

    def __init__(self, vault: Vault, *, ref: str, url: str, scope: str | None, client_factory: Callable[[], httpx.AsyncClient],
                 allow_private: bool = False, clock: Callable[[], float] = time.time, key: Any = None):
        self._vault, self._ref, self._url, self._scope = vault, ref, url, scope
        self._factory, self._allow_private, self._clock = client_factory, allow_private, clock
        self._key = (key, ref)

    def _usable(self, grant: dict | None) -> bool:
        return (grant is not None and grant["status"] == "ready" and grant["url"] == self._url and grant.get("scope") == self._scope
                and grant.get("access") is not None)

    def _fresh(self, grant: dict) -> bool:
        expiry = grant.get("expires_at")
        return expiry is None or self._clock() < expiry - SKEW_S

    async def status(self) -> str:
        """`ready`, `pending`, `needs_sign_in` or `signed_out`: for the card; never a token."""
        grant = parse((await self._vault.get())[1])
        if grant is None:
            return "signed_out"
        if self._usable(grant):
            return "ready"
        return "pending" if open_flow(grant) is not None else "needs_sign_in"

    async def access_token(self) -> Secret:
        grant = parse((await self._vault.get())[1])
        if self._usable(grant) and self._fresh(grant) and "refreshing" not in grant:
            return Secret(grant["access"])
        if not self._usable(grant):
            raise NeedsSignIn(self._ref)               # none, pending, another address or scope, or taken back: never an old token
        async with _lock_for(self._key):               # one refresh at a time in this process ...
            return await self._refreshed()

    async def _refreshed(self) -> Secret:
        """Three short commits around one request, so a refresh token is never sent twice (I7): (1) under the row lock, a second look
        and a marker; (2) the request, outside any lock; (3) under the row lock, the new tokens, or the grant ended. A marker that
        is never completed (a crash, a cancellation, a commit that failed after the answer) means the token may be used up: after
        `INFLIGHT_S` the grant asks to sign in again and the token is not sent."""
        mark = secrets.token_hex(8)

        async def begin(revision: int | None, text: str | None):
            grant = parse(text)
            if not self._usable(grant):
                raise NeedsSignIn(self._ref)
            marker = grant.get("refreshing")
            if marker is None and self._fresh(grant):
                return ("token", Secret(grant["access"])), None      # another process renewed it while we waited for the lock
            if marker is not None:
                if self._clock() - float(marker.get("since", 0)) < INFLIGHT_S:
                    return ("wait", None), None                        # another process is answering it now
                return ("gone", NeedsSignIn(self._ref)), dump(_ended(grant))
            if not grant.get("refresh"):
                return ("gone", NeedsSignIn(self._ref)), dump(_ended(grant))
            return ("go", grant), dump({**grant, "refreshing": {"id": mark, "since": self._clock()}})

        decision = None
        for _ in range(int(INFLIGHT_S / POLL_S) + 1):
            decision = await self._vault.update(begin)
            if decision[0] != "wait":
                break
            await asyncio.sleep(POLL_S)
        kind, value = decision
        if kind == "token":
            return value
        if kind == "gone":
            raise value
        if kind == "wait":
            raise SecretUnavailable(self._ref, SecretErrorKind.INTERNAL)
        grant = value

        async def settle(new: dict | None):
            """Commit the end of our refresh: the new tokens (`new`), or (`None`) the marker cleared, or the grant ended."""
            async def change(revision: int | None, text: str | None):
                current = parse(text)
                if current is None or (current.get("refreshing") or {}).get("id") != mark:
                    return None, None                                    # replaced by someone else (a new sign-in): not ours to write
                if new is None:
                    return None, dump({k: v for k, v in current.items() if k != "refreshing"})
                if new.get("status") == "needs_sign_in":
                    return None, dump({**_ended(current), **({"cimd_refused": True} if new.get("cimd_refused") else {})})
                # only the tokens go onto the grant as it is NOW (a sign-in started meanwhile keeps its `next`)
                merged = {**current, **{key: new[key] for key in _TOKEN_KEYS if key in new}}
                merged.pop("refreshing", None)
                return None, dump(merged)
            await self._vault.update(change)

        try:
            async with self._factory() as client:
                renewed = await _refresh({**grant, "ref": self._ref}, client, self._clock(), self._allow_private)
        except NeedsSignIn as gone:
            await settle({"status": "needs_sign_in", **({"cimd_refused": True} if isinstance(gone, _CimdGone) else {})})
            raise NeedsSignIn(self._ref) from None
        except _Transient:
            await settle(None)
            raise SecretUnavailable(self._ref, SecretErrorKind.INTERNAL) from None
        except asyncio.CancelledError:
            # cancelled after the request may have gone out: the token may be used up. End the grant, even though we are being
            # cancelled (a marker left behind does the same after the window).
            try:
                await asyncio.shield(settle({"status": "needs_sign_in"}))
            except BaseException:   # noqa: BLE001 - best effort; the marker is the backstop
                pass
            raise
        renewed.pop("ref", None)
        renewed.pop("refreshing", None)
        await settle(renewed)            # if this commit fails, the marker stays and the token is never sent again
        return Secret(renewed["access"])

    async def rejected(self, secret: Secret) -> None:
        """The server answered 401 to this access token. A token it refuses soon after it was issued means it does not accept this
        grant at all (another issuer, taken back): sign in again. An older one is renewed at the next request."""
        async with _lock_for(self._key):
            async def change(revision: int | None, text: str | None):
                grant = parse(text)
                if not self._usable(grant) or grant.get("access") != secret.reveal():
                    return None, None                  # already renewed or ended by someone else
                if self._clock() - float(grant.get("issued_at") or 0) < FRESH_REJECT_S or not grant.get("refresh"):
                    return None, dump(_ended(grant))
                return None, dump({**grant, "expires_at": 0})
            await self._vault.update(change)


def _ended(grant: dict) -> dict:
    """The grant with its tokens dropped: it keeps what it was for, so the card can say which server to sign in to again."""
    return {**{k: v for k, v in grant.items() if k not in ("access", "refresh", "expires_at", "issued_at", "scope_granted", "refreshing")},
            "status": "needs_sign_in"}
