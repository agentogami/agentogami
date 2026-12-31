"""The HTTP connector kit (work items 04.06/04.09; spec 04 README "Connector kit"; design section 4.4
L330, section 8.3, section 12.7 L1317-1333; (2), (2); invariants I7 and I4).

A client connector (a write tool that calls an API) is built on this and nothing else. The kit sends **one**
request per call and returns a typed `HttpResult`; it never retries, never follows a redirect, and never lets a
status family decide an outcome. What a connector may reach and what its responses mean is its
`DestinationContract`, declared once by the connector and reviewed with it.

**The destination contract** (`DestinationContract`): the one scheme and host (from the deploy binding), the
credential's `SecretRef` and the header it travels in, the header that carries dispatch's idempotency key (or
none, when the key travels as the tool's `ref_arg` in the body), the responses that prove nothing was applied
(`refusals`: a status and, optionally, an error code in the body), and the responses that can be partial
(`partials`). Nothing is inferred.

**How a call is classified** (`OutcomeKind`; the table is (2) and design section 8.4):

| What happened | Kind |
|---|---|
| a 2xx that no declared partial matches | `success`, with the parsed body |
| a response that matches a declared refusal | `no_effect_failure`, with the refusal's name |
| a response that matches a declared partial (any status, a 2xx too) | `uncertain`, with the partial's name |
| any other response: an undeclared 4xx, any 5xx, a 3xx (never followed) | `uncertain` |
| a timeout, a dropped connection, a protocol error, a `ConnectError`, any exception once the request may have left | `uncertain` |
| the kit's own refusal before any I/O (the path is not on the declared host, HTTP outside `dev`, a credential that does not resolve) | `no_effect_failure`, with `sent=False` and a `NotSentReason` |
| the guarded client refused the address before it dialled (`web.WebAddressRefused`: not public, or no DNS answer) | the same, `address_not_public` |

The last two rows are `no_effect_failure` for one reason only: the kit proves that nothing left the process. An
`httpx.ConnectError` is not in it: is kept literal, and a connect failure is `uncertain` (a lookup, 03.11,
resolves it; the kit does not guess that the connection was never made). For a read, dispatch turns
`uncertain` into a failed read (03.11); the kit does not know the effect class.

**One send per call.** There is no retry loop and no `retries` argument. Hermes's connector client
re-sends a 5xx or a transport failure once, inside the client, with the same idempotency key; that hidden
re-send leaves no attempt record, so it is dropped: a re-send is a new attempt that dispatch decides and
records (03.11, I7).

**Credentials** are resolved on every call through the injected async `secret(ref)` (the shape of
`BuildContext.secret`), never when the connector is built, and the value is used only to build the request:
it is not stored on the connector, and it appears in no log record, error, result or `repr` (every error text
goes through `sanitize_error`, which also redacts the resolved value; a 2xx body that echoes it is redacted
too).

04.09 adds tagged ``auth``: HeaderAuth (one ref), QueryAuth (one ref), BasicAuth (two refs), and
KeyPairAuth (WooCommerce's Basic key:secret pair). W7a adds OAuth2ClientCredentials: the kit posts the
client id and secret (two refs) to the token URL as RFC 6749 section 4.4's form, sends the access token as a bearer
token (or as the bare value of the one header the API reads it from), and keeps it in the injected `TokenCache` until shortly before it expires (a 401 from the destination drops it).
A token that cannot be had is a refusal before the request is sent. Legacy ``credential`` callers keep their wire shape;
mixing the legacy options and ``auth`` is refused. Injected headers and query names are reserved,
including a credential query name embedded in the path. Neither auth values nor partial resolutions
are retained by the connector.

**The HTTP client** is injected, never built per call: a test passes an `httpx.MockTransport`, and a host
passes its shared `httpx.AsyncClient`. The kit uses the client to send and nothing else: it builds the
`httpx.Request` itself (not `client.build_request`, which merges the client's cookie jar, default headers,
`base_url` and default params into every request), so the request holds only what the contract and the call
declare. Otherwise one tenant's session cookie, kept in the shared jar from an earlier response, would ride on
another tenant's call to the same host. A response's cookies may still land in the shared jar; the kit never
sends the jar. It sets `follow_redirects=False` and the call's timeout on each request (the shared client
follows redirects, as the provider SDKs' clients do), and sends with `auth=None`. Because it adds no default
headers, a request has no `User-Agent`: a destination that needs one gets it through `send(headers=...)`.

This module imports `httpx`, `agentogami.contracts` and its sibling adapters only; it never imports a kernel module (the kernel never
imports an adapter, design section 4.5).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

import httpx

from agentogami.adapters.http.sanitize import REDACTED, redact_json, redact_values, sanitize_error
from agentogami.adapters.http.web import WebAddressRefused
from agentogami.contracts import OutcomeKind, Secret, SecretRef, SecretUnavailable

__all__ = [
    "DeclaredResponse",
    "DestinationContract",
    "HttpConnector",
    "HttpResult",
    "NotSentReason",
    "HeaderAuth",
    "BasicAuth",
    "QueryAuth",
    "KeyPairAuth",
    "OAuth2ClientCredentials",
    "TokenCache",
]

logger = logging.getLogger(__name__)

_SCHEMES = ("https", "http")
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
# The shapes below are matched whole (`fullmatch`): `$` would let a trailing newline through.
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?")
_HEADER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_SCHEME_WORD = re.compile(r"[A-Za-z0-9._~+-]*")
_UNSAFE_PATH = re.compile(r"[\x00-\x20\x7f\\]")  # whitespace, control characters and backslashes
_UNSAFE_VALUE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")  # a header value: control characters, but tab
_KEY = re.compile(r"[\x20-\x7e]{1,255}")
_QUERY_NAME = re.compile(r"[A-Za-z0-9_.~-]{1,64}")
_TOKEN = re.compile(r"[\x21-\x7e]{1,16384}")   # NET-NEW: an access token is visible ASCII (a header value); 16 KiB is far above a JWT

# Hermes `ConnectorClient._request` default timeout is 30 s and its error message is cut at 500 characters
# (`parse_gateway_error` L87); an error is sanitized before it is cut, so the cut never leaves half a token.
_ERROR_CAP = 500
_SANITIZE_CAP = 4000


class _RequestLogRedactor(logging.Filter):
    """Protect only HTTPX's record for this exact request, including retained args.

    Do not relevel/mute the shared logger or alter another request's records.
    Each concurrent send owns its filter and removes it even on cancellation.
    """
    def __init__(self, request: httpx.Request, secrets: tuple[str, ...]):
        super().__init__()
        self._url, self._secrets = request.url, secrets

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(arg is self._url for arg in record.args):
            record.args = tuple(sanitize_error(str(arg), secrets=self._secrets)
                                if isinstance(arg, (str, httpx.URL)) else arg for arg in record.args)
        return True


class NotSentReason(str, Enum):
    """Why the kit refused a call before any I/O. The value is the `HttpResult.refusal` text."""

    DESTINATION = "destination_not_declared"
    INSECURE_SCHEME = "insecure_scheme"
    CREDENTIAL_UNAVAILABLE = "credential_unavailable"
    TOKEN_REFUSED = "token_refused"   # W7a: the OAuth2 token endpoint gave no usable token (the client values resolved)
    ADDRESS = "address_not_public"    # the guarded client looked the name up at connect time and refused it, before any dial


def _require_refs(*refs: SecretRef) -> None:
    if not all(isinstance(ref, SecretRef) for ref in refs):
        raise TypeError("HTTP auth credentials must be SecretRefs")



# backend/app/connectors/http_generic.py:HTTPCredentials/HTTPConnector._auth (L101, L932), with changes:
# adapter-local tagged refs, never values. WooCredentials (woocommerce.py L22) uses Basic key:secret.
@dataclass(frozen=True, kw_only=True)
class HeaderAuth:
    ref: SecretRef
    header: str = "Authorization"
    scheme: str = "Bearer"
    kind: str = field(default="header", init=False)

    def __post_init__(self) -> None:
        _require_refs(self.ref)
        if not isinstance(self.header, str) or not _HEADER_NAME.fullmatch(self.header):
            raise ValueError("auth header must be a header name")
        if not isinstance(self.scheme, str) or not _SCHEME_WORD.fullmatch(self.scheme):
            raise ValueError("auth scheme must be a bare word")


@dataclass(frozen=True, kw_only=True)
class BasicAuth:
    username: SecretRef
    password: SecretRef
    kind: str = field(default="basic", init=False)

    def __post_init__(self) -> None:
        _require_refs(self.username, self.password)


@dataclass(frozen=True, kw_only=True)
class QueryAuth:
    ref: SecretRef
    parameter: str
    kind: str = field(default="query", init=False)

    def __post_init__(self) -> None:
        _require_refs(self.ref)
        if not isinstance(self.parameter, str) or not _QUERY_NAME.fullmatch(self.parameter):
            raise ValueError("auth parameter must be a query name")


@dataclass(frozen=True, kw_only=True)
class KeyPairAuth:
    """WooCommerce-style key and secret sent using Basic authentication."""
    key: SecretRef
    secret: SecretRef
    kind: str = field(default="key_pair", init=False)

    def __post_init__(self) -> None:
        _require_refs(self.key, self.secret)


# Ported from hermes-agent@0a374d167 tools/microsoft_graph_auth.py:MicrosoftGraphTokenProvider (and its
# CachedAccessToken, DEFAULT_TOKEN_SKEW_SECONDS), with changes: any token URL the connector declares, never the
# Microsoft one; the values come from two SecretRefs at each fetch; the fetch is one request built by the kit itself (no
# cookie jar, no redirect); its answer is never quoted; `expires_in` is optional (no cache without it); a 401 from the
# destination drops the token.
TOKEN_SKEW_S = 120.0      # OBSERVED: Hermes DEFAULT_TOKEN_SKEW_SECONDS, a token is renewed 120 s before it expires
TOKEN_TIMEOUT_S = 20.0    # OBSERVED: Hermes MicrosoftGraphTokenProvider(timeout=20.0)


@dataclass(frozen=True, kw_only=True)
class OAuth2ClientCredentials:
    """OAuth2's client-credentials grant (RFC 6749 section 4.4): `token_url` is the provider's token endpoint (https,
    or http in dev), `client_id` and `client_secret` the two refs, `scope` the optional space-separated scope. The access token goes
    out as `Authorization: Bearer <token>`; for an API that reads it from a header of its own, `header` names it and the token is
    its bare value."""
    token_url: str
    client_id: SecretRef
    client_secret: SecretRef
    scope: str | None = None
    header: str = "Authorization"
    kind: str = field(default="oauth2_client_credentials", init=False)

    def __post_init__(self) -> None:
        _require_refs(self.client_id, self.client_secret)
        try:
            url = httpx.URL(self.token_url) if isinstance(self.token_url, str) else None
        except httpx.InvalidURL:
            url = None
        if (url is None or url.scheme not in _SCHEMES or not url.host or url.userinfo or url.fragment
                or _UNSAFE_PATH.search(self.token_url)):
            raise ValueError("token_url is one http(s) URL without credentials")
        if self.scope is not None and (not isinstance(self.scope, str) or _UNSAFE_VALUE.search(self.scope)
                                       or not self.scope.strip() or len(self.scope) > 1024):
            raise ValueError("scope is a short line of text")
        if not isinstance(self.header, str) or not _HEADER_NAME.fullmatch(self.header):
            raise ValueError("auth header must be a header name")


class TokenCache:
    """The access tokens a process holds, by token URL, scope and the exact client values (a rotated secret gets a new
    token). One fetch at a time per key: concurrent callers share it (Hermes: double-checked under a lock)."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, skew_s: float = TOKEN_SKEW_S) -> None:
        self._clock, self._skew = clock, skew_s
        self._tokens: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def key(auth: "OAuth2ClientCredentials", client_id: str, client_secret: str) -> str:
        return hashlib.sha256(json.dumps([auth.token_url, auth.scope, client_id, client_secret]).encode("utf-8")).hexdigest()

    def _fresh(self, key: str) -> str | None:
        held = self._tokens.get(key)
        return held[0] if held is not None and held[1] - self._skew > self._clock() else None

    async def get(self, key: str, fetch: Callable[[], Awaitable[tuple[str, float | None]]]) -> str:
        token = self._fresh(key)
        if token is not None:
            return token
        async with self._locks.setdefault(key, asyncio.Lock()):
            token = self._fresh(key)
            if token is not None:
                return token
            token, expires_in = await fetch()
            if expires_in is not None:
                self._tokens[key] = (token, self._clock() + expires_in)
            return token

    def drop(self, key: str, token: str) -> None:
        if self._tokens.get(key, (None,))[0] == token:
            del self._tokens[key]


@dataclass(frozen=True, kw_only=True)
class DeclaredResponse:
    """A response a connector declares, by what the destination documents: a `status` and, optionally, an
    `error_code` the body must carry (the three envelopes of Hermes `parse_gateway_error`: `{"error":
    {"code": ...}}`, `{"error": "<code>"}` and `{"code": ...}`). With no `error_code` the status alone
    matches. `name` is what the result reports (`validation_error`, `idempotency_conflict`)."""

    name: str
    status: int
    error_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError(
                f"a declared response name is lowercase letters, digits and underscores, got {self.name!r}"
            )
        if isinstance(self.status, bool) or not isinstance(self.status, int) or not 100 <= self.status <= 599:
            raise ValueError(f"a declared response status is an HTTP status (100 to 599), got {self.status!r}")
        if self.error_code is not None and (not isinstance(self.error_code, str) or not self.error_code):
            raise ValueError("a declared response error_code is a non-empty string, or None for the status alone")

    def matches(self, status: int, code: str | None) -> bool:
        return self.status == status and (self.error_code is None or self.error_code == code)


@dataclass(frozen=True, kw_only=True)
class DestinationContract:
    """What a connector may reach, how it authenticates, and what its responses prove.

    `scheme` and `host` (`host[:port]`, from the deploy binding) name the one destination. `credential` is the
    `SecretRef` of its credential, sent as `<credential_header>: <credential_scheme> <value>` (an empty
    `credential_scheme` sends the bare value, for an `X-Api-Key` style header); `None` sends none.
    `idempotency_header` carries dispatch's key (`None`: the key travels in the body as the tool's
    `ref_arg`, never as a header). `refusals` are the responses that prove nothing was applied, for example a
    documented validation 400 or a 409 on our idempotency key; only these are `no_effect_failure`.
    `partials` are the responses that can be partial (a 207, or a 502 with a batch code): never a success.
    When one response matches both, the partial wins (the cautious reading)."""

    scheme: str
    host: str
    credential: SecretRef | None = None
    credential_header: str = "Authorization"
    credential_scheme: str = "Bearer"
    idempotency_header: str | None = "Idempotency-Key"
    refusals: tuple[DeclaredResponse, ...] = ()
    partials: tuple[DeclaredResponse, ...] = ()
    auth: HeaderAuth | BasicAuth | QueryAuth | KeyPairAuth | OAuth2ClientCredentials | None = None

    def __post_init__(self) -> None:
        if self.credential is not None:
            _require_refs(self.credential)
        if self.auth is not None:
            if not isinstance(self.auth, (HeaderAuth, BasicAuth, QueryAuth, KeyPairAuth, OAuth2ClientCredentials)):
                raise TypeError("auth must be a declared HTTP auth kind")
            if self.credential is not None or self.credential_header != "Authorization" or self.credential_scheme != "Bearer":
                raise ValueError("legacy credential options and auth are ambiguous")
        auth_header = self.auth.header if isinstance(self.auth, (HeaderAuth, OAuth2ClientCredentials)) else self.credential_header if self.auth is None else "Authorization"
        if auth_header.lower() == "host" or (self.idempotency_header is not None and auth_header.lower() == self.idempotency_header.lower()):
            raise ValueError("auth header collides with a reserved header")
        if self.scheme not in _SCHEMES:
            raise ValueError(f"scheme is 'https' (or 'http', in dev only), got {self.scheme!r}")
        if not isinstance(self.host, str) or not _HOST.fullmatch(self.host):
            raise ValueError(f"host is a bare host name with an optional port, got {self.host!r}")
        port = self.host.partition(":")[2]
        if port and int(port) > 65535:
            raise ValueError(f"host has a port above 65535: {self.host!r}")
        if not _HEADER_NAME.fullmatch(self.credential_header):
            raise ValueError(f"credential_header is not a header name: {self.credential_header!r}")
        if self.idempotency_header is not None and not _HEADER_NAME.fullmatch(self.idempotency_header):
            raise ValueError(f"idempotency_header is not a header name: {self.idempotency_header!r}")
        if not _SCHEME_WORD.fullmatch(self.credential_scheme):
            raise ValueError(f"credential_scheme is a bare word such as 'Bearer', got {self.credential_scheme!r}")
        object.__setattr__(self, "refusals", tuple(self.refusals))
        object.__setattr__(self, "partials", tuple(self.partials))
        for refusal in self.refusals:
            if not 400 <= refusal.status <= 599:
                raise ValueError(
                    f"a declared refusal has a 4xx or 5xx status (a 2xx is a success and a 3xx is never "
                    f"followed), got {refusal.name!r}: {refusal.status}"
                )
        for partial in self.partials:
            if 300 <= partial.status <= 399 or partial.status < 200:
                raise ValueError(
                    f"a declared partial response has a 2xx, 4xx or 5xx status, got {partial.name!r}: {partial.status}"
                )


@dataclass(frozen=True, kw_only=True)
class HttpResult:
    """What one call came to. `kind` is the `OutcomeKind` of the table in the module docstring; spec 03 turns
    it into a `ToolOutcome` (the kit does not build one).

    `sent` is False only when the kit refused before any I/O, and then `refusal` is a `NotSentReason` value.
    `status` is the response's status (None without a response). `body` is the parsed body of a success (JSON,
    else text, else None); a failure carries its sanitized text in `error` instead. `refusal` is the name of
    the declared refusal that matched, and `partial` the name of the declared partial response. `error` is
    always sanitized and cut."""

    kind: OutcomeKind
    sent: bool
    status: int | None = None
    body: Any = None
    refusal: str | None = None
    partial: str | None = None
    error: str | None = None
    # Item 2.3: the request as it was sent, once it was built (None for a refusal before that): method, host, path,
    # query and JSON body, and the header NAMES. The kit added the credential, so the kit leaves it out: a query key is
    # `[redacted]` by its declared name, no header value is kept, and every resolved value (key, Basic token, OAuth2 token)
    # is redacted wherever it is echoed, as in an answer. A record for the client's staff, never a replay.
    request: dict | None = None


SecretFn = Callable[[SecretRef], Awaitable[Secret]]


class HttpConnector:
    """One destination's HTTP calls: `send` makes one request and classifies the answer.

    `client` is the injected `httpx.AsyncClient`, `contract` the connector's declared destination, `secret` the
    resolver (`BuildContext.secret`; required when the contract declares a credential) and `env` the
    environment name (`BuildContext.env`): HTTP is allowed in `dev` only. The connector holds no credential."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        contract: DestinationContract,
        *,
        secret: SecretFn | None = None,
        env: str,
        tokens: TokenCache | None = None,
    ) -> None:
        if (contract.credential is not None or contract.auth is not None) and secret is None:
            raise ValueError("the contract declares a credential, so a secret resolver is required")
        self._client = client
        self._contract = contract
        self._secret = secret
        self._env = env
        self._tokens = tokens if tokens is not None else TokenCache()
        self._origin = httpx.URL(f"{contract.scheme}://{contract.host}")
        self._reserved = {"host", contract.credential_header.lower()}
        if isinstance(contract.auth, (HeaderAuth, OAuth2ClientCredentials)):
            self._reserved.add(contract.auth.header.lower())
        if contract.idempotency_header is not None:
            self._reserved.add(contract.idempotency_header.lower())

    def __repr__(self) -> str:
        return f"HttpConnector({self._contract.scheme}://{self._contract.host}, env={self._env!r})"

    # Pattern from hermes-agent@0a374d167 tools/connectors/gateway/client.py:ConnectorClient._request (L196-254),
    # with changes: the declared host only (Hermes joins an origin its resolver returns and a path); a per-call
    # timeout, required, and a total deadline over httpx's per-phase one; dispatch's key in the contract's
    # header (Hermes: `x-idempotency-key`, L221-222); a typed result for every outcome instead of typed
    # exceptions; and its retry loop (`_MAX_RETRIES = 1`, L37, L214, L242-250) is dropped (I7). Hermes's
    # refusal to send without credentials (L215-219) is kept: a credential that does not resolve is a
    # `NotSentReason`.
    async def send(
        self,
        method: str,
        path: str,
        *,
        timeout_s: float,
        json_body: Any = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> HttpResult:
        """Send one request to `path` on the declared host and classify the answer. Never raises for an outcome.

        `path` is a path on the declared origin (`/v1/charges`): an absolute URL, a protocol-relative or
        userinfo path, or one with whitespace or a backslash is refused before sending. `timeout_s` is
        required and bounds the request, from sending to the last byte of the answer, as httpx's per-phase
        timeouts and a total deadline (a slow credential resolver has its own timeout, in its adapter).
        `idempotency_key` goes in the contract's header, if it declares one. `headers` may not name the
        credential, the idempotency key or `Host`. A call that breaks these rules is a bug and raises
        `ValueError`; a `json_body` that cannot be encoded raises before any I/O too."""
        method = _check_method(method)
        timeout_s = _check_timeout(timeout_s)
        extra = self._check_headers(headers)
        key = _check_key(idempotency_key)
        result = await self._send(method, path, timeout_s, json_body, params, extra, key)
        logger.debug(
            "http connector %s %s -> %s (status %s)", method, self._contract.host, result.kind.value, result.status
        )
        return result

    async def _send(
        self,
        method: str,
        path: str,
        timeout_s: float,
        json_body: Any,
        params: Mapping[str, str] | None,
        extra: dict[str, str],
        key: str | None,
    ) -> HttpResult:
        contract = self._contract
        url = self._url(path)
        if url is None:
            return _not_sent(
                NotSentReason.DESTINATION, f"the path {path!r} is not a path on the declared host {contract.host}"
            )
        request_params = httpx.QueryParams(httpx.URL(url).query)
        if isinstance(contract.auth, QueryAuth):
            reserved = contract.auth.parameter.casefold()
            if any(name.casefold() == reserved for name in (*request_params.keys(), *(params or {}).keys())):
                raise ValueError("query parameter is reserved for authentication")
        if params is not None:
            request_params = request_params.merge(params)
        if contract.scheme == "http" and self._env != "dev":
            return _not_sent(NotSentReason.INSECURE_SCHEME, f"HTTP is allowed in dev only, not in {self._env!r}")

        request_headers = dict(extra)
        auth = contract.auth
        if auth is None and contract.credential is not None:
            auth = HeaderAuth(ref=contract.credential, header=contract.credential_header, scheme=contract.credential_scheme)
        secrets: tuple[str, ...] = ()
        if auth is not None:
            assert self._secret is not None
            refs = ((auth.ref,) if isinstance(auth, (HeaderAuth, QueryAuth)) else
                    (auth.username, auth.password) if isinstance(auth, BasicAuth) else
                    (auth.client_id, auth.client_secret) if isinstance(auth, OAuth2ClientCredentials) else
                    (auth.key, auth.secret))
            try:
                values = []
                for ref in refs:
                    value = (await self._secret(ref)).reveal()
                    if not value.strip() or _UNSAFE_VALUE.search(value):
                        raise ValueError("credential is blank or has control characters")
                    if isinstance(auth, HeaderAuth):
                        value.encode("ascii")
                    values.append(value)
            except SecretUnavailable as exc:
                return _not_sent(NotSentReason.CREDENTIAL_UNAVAILABLE, f"credential {ref.secret!r} did not resolve ({exc.kind.value})")
            except Exception:  # resolver errors can themselves contain credentials, even after a partial resolution
                return _not_sent(NotSentReason.CREDENTIAL_UNAVAILABLE, "a credential did not resolve safely")
            secrets = tuple(values)
            if isinstance(auth, OAuth2ClientCredentials):
                token_key = TokenCache.key(auth, values[0], values[1])
                try:
                    token = await self._tokens.get(token_key, lambda: self._token(auth, values, timeout_s))
                except _TokenRefused as refused:
                    return _not_sent(NotSentReason.TOKEN_REFUSED, str(refused))
                secrets += (token, "Bearer " + token)
                request_headers[auth.header] = "Bearer " + token if auth.header.lower() == "authorization" else token
            elif isinstance(auth, HeaderAuth):
                wire_value = f"{auth.scheme} {values[0]}" if auth.scheme else values[0]
                request_headers[auth.header] = wire_value
            elif isinstance(auth, QueryAuth):
                request_params = request_params.set(auth.parameter, values[0])
            else:
                if ":" in values[0]:
                    return _not_sent(NotSentReason.CREDENTIAL_UNAVAILABLE, "the Basic username contains a colon")
                token = base64.b64encode((values[0] + ":" + values[1]).encode("utf-8")).decode("ascii")
                request_headers["Authorization"] = "Basic " + token
                secrets += (token, "Basic " + token)
        if key is not None and contract.idempotency_header is not None:
            request_headers[contract.idempotency_header] = key

        # Built here and not with `client.build_request`, which would merge the shared client's cookie jar, default
        # headers, base_url and default params into it (httpx 0.28.1 `_client.py:BaseClient.build_request`, L340-389,
        # `_merge_cookies`, L413). Outside the `try`: a body that cannot be encoded fails here, before any I/O, as
        # the bug it is. The timeout is set as `build_request` sets it.
        request = httpx.Request(
            method,
            url,
            params=request_params,
            headers=request_headers,
            json=json_body,
            extensions={"timeout": httpx.Timeout(timeout_s).as_dict()},
        )
        request_logger = logging.getLogger("httpx")
        log_redactor = _RequestLogRedactor(request, secrets)
        request_logger.addFilter(log_redactor)
        sent = self._as_sent(request, auth, secrets)
        try:
            response = await asyncio.wait_for(
                self._client.send(request, auth=None, follow_redirects=False), timeout_s
            )
        except asyncio.TimeoutError:
            return replace(_uncertain(None, f"timed out: no answer within {timeout_s:g} s", secrets), request=sent)
        except WebAddressRefused:   # raised by the guard before a socket is opened: a write is known not to have left
            return _not_sent(NotSentReason.ADDRESS, f"{contract.host} is not a public internet address now (or its name does "
                             "not resolve), so nothing was sent")
        except Exception as exc:  # a timeout, a drop, a protocol error, a ConnectError: it may have been applied
            return replace(_uncertain(None, f"{type(exc).__name__}: {exc}", secrets), request=sent)
        finally:
            request_logger.removeFilter(log_redactor)
        if isinstance(auth, OAuth2ClientCredentials) and response.status_code == 401:
            self._tokens.drop(token_key, token)    # revoked or expired early: the next call fetches a new one
        return replace(self._classify(response, secrets), request=sent)

    def _as_sent(self, request: httpx.Request, auth: Any, secrets: tuple[str, ...]) -> dict:
        """`HttpResult.request` of `request`: what left, without the credential the kit put in it."""
        masked = auth.parameter if isinstance(auth, QueryAuth) else None
        query = [[redact_values(name, secrets), REDACTED if name == masked else redact_values(value, secrets)]
                 for name, value in request.url.params.multi_items()]
        body = None
        if request.content:
            body = redact_json(_parse_body(request.content.decode("utf-8", "replace")), secrets)
        return {"method": request.method, "host": self._contract.host, "path": redact_values(request.url.path, secrets),
                "query": query, "headers": [name.decode("ascii", "replace") for name, _ in request.headers.raw],
                "body": body}

    async def _token(self, auth: OAuth2ClientCredentials, values: list[str], timeout_s: float) -> tuple[str, float | None]:
        """One token request (RFC 6749 section 4.4.2, the client authenticated in the form body as Hermes does). Raises
        `_TokenRefused` with a plain reason that never quotes the answer, which can echo the secret."""
        url = httpx.URL(auth.token_url)
        if url.scheme == "http" and self._env != "dev":
            raise _TokenRefused(f"the token URL is HTTP, which is allowed in dev only, not in {self._env!r}")
        form = {"grant_type": "client_credentials", "client_id": values[0], "client_secret": values[1]}
        if auth.scope:
            form["scope"] = auth.scope
        timeout = min(timeout_s, TOKEN_TIMEOUT_S)
        request = httpx.Request("POST", url, data=form, headers={"Accept": "application/json"},
                                extensions={"timeout": httpx.Timeout(timeout).as_dict()})
        request_logger = logging.getLogger("httpx")
        log_redactor = _RequestLogRedactor(request, tuple(values))
        request_logger.addFilter(log_redactor)
        try:
            response = await asyncio.wait_for(self._client.send(request, auth=None, follow_redirects=False), timeout)
        except WebAddressRefused:
            raise _TokenRefused("the token endpoint is not a public internet address, so nothing was sent") from None
        except Exception:  # noqa: BLE001 - the error text could hold the request
            raise _TokenRefused("the token endpoint did not answer") from None
        finally:
            request_logger.removeFilter(log_redactor)
        if response.status_code != 200:
            raise _TokenRefused(f"the token endpoint answered HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            body = None
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise _TokenRefused("the token endpoint gave no access token")
        kind = body.get("token_type", "Bearer")
        if not isinstance(kind, str) or kind.lower() != "bearer":
            raise _TokenRefused("the token endpoint gave a token that is not a bearer token")
        # Hermes reads it with int(), so a numeric string ("3600") is a lifetime too; anything else caches nothing
        raw = body.get("expires_in")
        try:
            expires = None if raw is None or isinstance(raw, bool) else float(int(raw) if isinstance(raw, str) else raw)
        except (TypeError, ValueError, OverflowError):
            expires = None
        if expires is not None and not (math.isfinite(expires) and expires > 0):
            expires = None
        return token, expires

    def _classify(self, response: httpx.Response, secrets: tuple[str, ...]) -> HttpResult:
        contract = self._contract
        status = response.status_code
        # Decode first: JSON Unicode/solidus escapes may hide literal credentials.
        # The same sanitizer handles the parser's raw-text fallback.
        body = redact_json(_parse_body(response.text), secrets)
        code, message = _error_parts(body)

        for partial in contract.partials:
            if partial.matches(status, code):
                return _uncertain(status, _http_error(status, code, message), secrets, partial=partial.name)
        if 200 <= status < 300:
            return HttpResult(kind=OutcomeKind.SUCCESS, sent=True, status=status, body=body)
        for refusal in contract.refusals:
            if refusal.matches(status, code):
                return HttpResult(
                    kind=OutcomeKind.NO_EFFECT_FAILURE,
                    sent=True,
                    status=status,
                    refusal=refusal.name,
                    error=_clean(_http_error(status, code, message), secrets),
                )
        if 300 <= status < 400:  # the Location is not echoed: it may carry a token
            return _uncertain(status, f"HTTP {status}: a redirect, which the kit never follows", secrets)
        return _uncertain(status, _http_error(status, code, message), secrets)

    def _url(self, path: str) -> str | None:
        """The URL for `path` on the declared origin, or None. A clean path starts with one `/`; the URL is
        built on the declared origin and then parsed again, and its scheme, host and port must be the
        declared ones."""
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or _UNSAFE_PATH.search(path):
            return None
        url = f"{self._contract.scheme}://{self._contract.host}{path}"
        try:
            parsed = httpx.URL(url)
        except httpx.InvalidURL:
            return None
        origin = self._origin
        if (parsed.scheme, parsed.host, parsed.port) != (origin.scheme, origin.host, origin.port):
            return None
        return url

    def _check_headers(self, headers: Mapping[str, str] | None) -> dict[str, str]:
        checked: dict[str, str] = {}
        for name, value in (headers or {}).items():
            if not _HEADER_NAME.fullmatch(name) or _UNSAFE_VALUE.search(value):
                raise ValueError(f"header {name!r} is not a valid header")
            if name.lower() in self._reserved:
                raise ValueError(f"header {name!r} is reserved: the kit sets the credential and the idempotency key")
            checked[name] = value
        return checked


class _TokenRefused(Exception):
    """The OAuth2 token could not be had: a plain reason, never the endpoint's answer."""


def _check_method(method: str) -> str:
    if not isinstance(method, str) or method.upper() not in _METHODS:
        raise ValueError(f"method is one of {sorted(_METHODS)}, got {method!r}")
    return method.upper()


def _check_timeout(timeout_s: float) -> float:
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s <= 0
    ):
        raise ValueError(f"timeout_s is a positive, finite number of seconds, got {timeout_s!r}")
    return float(timeout_s)


def _check_key(key: str | None) -> str | None:
    if key is not None and (not isinstance(key, str) or not _KEY.fullmatch(key)):
        raise ValueError("idempotency_key is 1 to 255 printable ASCII characters")
    return key


def _parse_body(text: str) -> Any:
    """JSON when the text parses, else the text, else None (an empty body). Hermes `_safe_json` (client.py
    L285-289) falls back to the text the same way. A body nested past the parser's recursion limit raises
    `RecursionError`, which is not a `ValueError`: it is text too, so an answer that arrived is never lost to
    an exception after the request was sent."""
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return text


# Ported from hermes-agent@0a374d167 tools/connectors/gateway/errors.py:parse_gateway_error (L62-106, the
# envelope reading, L67-89), with changes: it returns the code and message only (no typed exception, no
# `retryable=status >= 500`: the kit decides nothing from a status family), and a flat `message` is read too.
def _error_parts(body: Any) -> tuple[str | None, str]:
    """The error code and message of a response body, in the three envelope shapes Hermes reads:
    `{"error": {"code", "message"}}`, `{"error": "<code>"}` and a flat `{"code", "message"}`. A body that
    is plain text is its own message."""
    if isinstance(body, Mapping):
        envelope = body.get("error")
        if isinstance(envelope, Mapping):
            code = envelope.get("code")
            return (str(code) if code else None), str(envelope.get("message") or "")
        if isinstance(envelope, str) and envelope:
            return envelope, str(body.get("message") or "")
        code = body.get("code")
        return (str(code) if code else None), str(body.get("message") or "")
    if isinstance(body, str):
        return None, body
    return None, ""


def _http_error(status: int, code: str | None, message: str) -> str:
    text = f"HTTP {status}" + (f" {code}" if code else "")
    return f"{text}: {message}" if message else text


def _clean(text: str, secrets: tuple[str, ...]) -> str:
    """The credential's literal value goes first, on the whole text: the cap is there for the regexes, and a
    value cut in half by it would not match, nor would the half that stays be redacted."""
    return sanitize_error(redact_values(text, secrets)[:_SANITIZE_CAP])[:_ERROR_CAP]


def _uncertain(
    status: int | None, text: str, secrets: tuple[str, ...], *, partial: str | None = None
) -> HttpResult:
    return HttpResult(
        kind=OutcomeKind.UNCERTAIN, sent=True, status=status, partial=partial, error=_clean(text, secrets)
    )


def _not_sent(reason: NotSentReason, detail: str) -> HttpResult:
    """A refusal by the kit before any I/O. `no_effect_failure` because the kit proves nothing left the process
    (no request was built, no credential reached a header, nothing touched the client); it is the only
    `no_effect_failure` the kit decides by itself. No credential value exists yet, so none can be in `detail`."""
    return HttpResult(
        kind=OutcomeKind.NO_EFFECT_FAILURE,
        sent=False,
        refusal=reason.value,
        error=_clean(f"the request was never sent: {detail}", ()),
    )
