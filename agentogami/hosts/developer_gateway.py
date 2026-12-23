"""The agent's side of the developer gateway (phase 1).

On the hosted platform a developer calls `https://<platform>/agents/<slug>/v1/...` with an `alk_` key. The platform's proxy
(`hosts/agent_gateway.py`) checks the key against the platform database on every request and calls THIS agent's chat-page
container over an internal network with two assertions: `X-Agentogami-Gateway`, the agent's gateway secret (`HMAC-SHA256(platform
secret, workspace id)`), and `X-Agentogami-Key`, the key's 12-hex id. This module is the agent's check of them. It is on only when
the deployer wrote `AGENTOGAMI_DEVELOPER_GATEWAY_SHA256` (the sha256 of that secret; the secret itself never leaves the platform app)
into the agent's `app.env`, and the agent is a customer agent with the public chat channel (the grant below is that channel's).

- **The assertion.** `sha256(X-Agentogami-Gateway)` equals the configured digest (`hmac.compare_digest`), and `X-Agentogami-Key`
  matches `^[0-9a-f]{12}$`. A request that carries the gateway header at all and fails either is `Unauthorized`: it never falls
  through to another way of signing in, so a forged assertion is a 401. Without the digest configured the headers are ignored.
- **Only four calls.** The assertion is honoured for `GET /v1/models`, `POST /v1/chat/completions`, `GET /api/runs/<id>` and, from phase 2,
  `POST /mcp` (the platform forwards exactly these) and nowhere else on the agent: staff routes, approvals, credentials, the run's events and the
  rest answer 401 to a gateway request.
- **The principal.** `developer-key:<key_id>` in the widget's account, with exactly the public visitor's grant (the widget's
  scopes without the person-memory scopes, narrowed by the spec's roles as a visitor's are) and NO roles and NO client-staff
  flag: a key is never staff and can never decide an approval. It is built by `principal` below, once, for the authenticator and for
  the kernel's authority (`hosts/wiring.py` chains `identity` into the one shared `dynamic` source), so the two cannot drift
  (the drift guard, tests/hosts/test_developer_gateway.py).
- **.** An internal agent refuses it: `from_environment` gives no gateway for an internal audience (and the deployer never
  writes the digest for one).
- **Limits.** A request that verifies is limited per key (`gw:<key_id>`, `DeliveryLimiter`), not under the proxy's one address.
  A public chat visitor's widget call reaches the agent through the same proxy, with this agent's secret but no key; it is
  limited under the visitor's own address the platform names (`X-Agentogami-Visitor`, `gwv:<address>`) when the secret verifies, and
  under the connection's address otherwise. The widget routes never read the assertion as an identity: a visitor is the widget's.

Benchmark: `hosts/delivery_widget.py:widget_identity` (a derived identity from the delivery file that is never client staff) is the
template for the principal; `hosts/auth.py` (`hmac.compare_digest` over digests; Hermes `_check_auth`) for the compare. No reference
agent has a platform-to-agent gateway assertion (Hermes' API server authenticates one key itself): `Benchmark: none` for the header
pair, our own design.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import re
from typing import Any

from agentogami.contracts import PolicySpec, Principal, PrincipalKind
from agentogami.hosts.auth import Unauthorized
from agentogami.hosts.settings import SettingsError
from agentogami.kernel.policy import principal_for
from agentogami.kernel.policy.authority import CurrentIdentity

__all__ = ["DIGEST_VAR", "MCP_WWW_AUTHENTICATE", "MCP_WWW_AUTHENTICATE_NO_TOKEN", "origin_allowed", "run_view", "GATEWAY_HEADER", "KEY_HEADER", "SUBJECT_PREFIX", "DeveloperGateway", "GatewayDigestRefused"]

logger = logging.getLogger(__name__)

DIGEST_VAR = "AGENTOGAMI_DEVELOPER_GATEWAY_SHA256"
# The challenges an MCP client gets with a 401 (the platform's gateway and the agent's own door say the same bytes; RFC 6750): with no
# bearer token at all, only the realm; with a token that does not hold, `error="invalid_token"`. Phase 3 (OAuth 2.1) adds the
# protected-resource metadata link here.
MCP_WWW_AUTHENTICATE_NO_TOKEN = 'Bearer realm="agentogami"'
MCP_WWW_AUTHENTICATE = 'Bearer realm="agentogami", error="invalid_token"'
GATEWAY_HEADER = "x-agentogami-gateway"
KEY_HEADER = "x-agentogami-key"
VISITOR_HEADER = "x-agentogami-visitor"   # The public chat visitor's address, sent by the platform beside the gateway secret
SUBJECT_PREFIX = "developer-key:"
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_KEY_ID = re.compile(r"^[0-9a-f]{12}$")
_SUBJECT = re.compile(r"^developer-key:[0-9a-f]{12}$")
_RUN = re.compile(r"^/api/runs/[A-Za-z0-9_-]{1,128}$")


class GatewayDigestRefused(SettingsError):
    """`AGENTOGAMI_DEVELOPER_GATEWAY_SHA256` is set but is not a sha256 in lowercase hex: the host refuses to start (never a value)."""


def allowed_call(method: str, path: str) -> bool:
    """The calls the platform forwards (the module docstring): three on `/v1` and, from phase 2, `POST /mcp` (hosts/delivery_mcp.py)."""
    return ((method == "GET" and path == "/v1/models") or (method == "POST" and path == "/v1/chat/completions")
            or (method == "POST" and path == "/mcp") or (method == "GET" and _RUN.fullmatch(path) is not None))


def origin_allowed(origin: str | None, host: str | None, *, public_url: str | None = None) -> bool:
    """Whether a browser's `Origin` is this server's own (phase 2, MCP): none at all (a program, not a browser page), the
    `public_url` origin, or the same host name as the request's `Host` (the port is not compared: a proxy may drop it). Any other
    page is foreign: a key is a server-side secret, and no site may call the MCP endpoint from a visitor's browser (a cookie, or a
    key the page holds, is no reason to answer). `null` and anything unparsable are foreign."""
    from urllib.parse import urlsplit
    if origin is None:
        return True
    try:
        parts = urlsplit(origin)
        name = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not name or parts.path not in ("", "/") or parts.query or parts.fragment:
            return False
        if public_url is not None and f"{parts.scheme}://{parts.netloc}".lower() == public_url.lower():
            return True
        own = (urlsplit("//" + (host or "")).hostname or "").lower()
    except ValueError:
        return False
    return bool(own) and name == own


class DeveloperGateway:
    """The check of the platform's assertion, and the principal it names (the module docstring). Build it with `from_environment`."""

    def __init__(self, digest: str, *, client_id: str, widget: Any, policy: PolicySpec) -> None:
        if not _DIGEST.fullmatch(digest):
            raise GatewayDigestRefused(DIGEST_VAR, "must be the sha256 of the agent's gateway secret, 64 lowercase hex characters")
        self._digest = digest.encode("ascii")
        self._client_id, self._widget, self._policy = client_id, widget, policy

    def __repr__(self) -> str:
        return "DeveloperGateway()"

    @classmethod
    def from_environment(cls, environ: Any, *, client_id: str, widget: Any, audience: str, policy: PolicySpec) -> "DeveloperGateway | None":
        """`None` unless the deployer set the digest AND the agent is a customer agent with the public chat channel (`widget`). An
        internal agent never takes it; the deployer does not write the digest for one, and a digest found there is ignored,
        with a warning."""
        digest = (environ.get(DIGEST_VAR) or "").strip()
        if not digest:
            return None
        if audience != "customer" or widget is None:
            if getattr(widget, "team", False):
                return None     # A team chat checks the digest itself (delivery_widget.WidgetGate); it takes no developer key
            logger.warning("%s is set but this agent is %s: the developer gateway is off", DIGEST_VAR,
                           "internal" if audience != "customer" else "without the public chat channel")
            return None
        return cls(digest, client_id=client_id, widget=widget, policy=policy)

    # -- the assertion --

    def present(self, request: Any) -> bool:
        """Whether the request carries the gateway header at all, true or forged: such a request is judged only by this module."""
        return GATEWAY_HEADER in request.headers

    def platform_secret_ok(self, request: Any) -> bool:
        """Whether the request carries THIS agent's gateway secret (its sha256 equals the configured digest; constant-time). The
        platform's own calls that act for no developer key use it alone: the usage report (B5, `hosts/usage_report.py`)."""
        presented = request.headers.get(GATEWAY_HEADER)
        if not presented:
            return False
        return hmac.compare_digest(hashlib.sha256(presented.encode("utf-8", "surrogatepass")).hexdigest().encode("ascii"),
                                   self._digest)

    def _verified(self, request: Any) -> str | None:
        """The key id the platform asserts, or `None` when the gateway header is missing or wrong, or the key id is not 12 hex."""
        key_id = request.headers.get(KEY_HEADER, "")
        return key_id if self.platform_secret_ok(request) and _KEY_ID.fullmatch(key_id) else None

    def limiter_key(self, request: Any) -> str | None:
        """`gw:<key_id>` for a request the platform asserted (`DeliveryLimiter`); `gwv:<address>` for a public chat visitor's
        call the platform forwarded with this agent's secret and the visitor's own address (`X-Agentogami-Visitor`, an IP address or
        an IPv6 /64, as `delivery_limits.client_address` writes it); else `None` (the connection's own address counts)."""
        key_id = self._verified(request)
        if key_id is not None:
            return f"gw:{key_id}"
        visitor = request.headers.get(VISITOR_HEADER, "")
        if not visitor or len(visitor) > 64 or not self.platform_secret_ok(request):
            return None
        try:
            ipaddress.ip_network(visitor, strict=False)
        except ValueError:
            return None
        return f"gwv:{visitor}"

    def authenticate(self, request: Any) -> Principal:
        """The principal of an asserted request, or `Unauthorized`: a wrong assertion, or a call outside the four the platform makes."""
        key_id = self._verified(request)
        if key_id is None:
            raise Unauthorized("a developer gateway assertion that does not verify")
        url = getattr(request, "url", None)
        if url is None or not allowed_call(str(getattr(request, "method", "")), url.path):
            raise Unauthorized("a developer gateway call outside the four it may make")
        return self.principal(key_id)

    # -- the identity --

    def principal(self, key_id: str) -> Principal:
        """`developer-key:<key_id>`: the public visitor's grant, narrowed by the spec's roles as a visitor's is, in the widget's account."""
        from agentogami.hosts.delivery_widget import granted_scopes
        subject = SUBJECT_PREFIX + key_id
        return principal_for(self._client_id, self._widget.account, subject, granted=granted_scopes(self._widget, subject),
                             roles=self._widget.roles, spec=self._policy, kind=PrincipalKind.USER)

    def identity(self, client_id: str, tenant_id: str, subject_id: str) -> CurrentIdentity | None:
        """The deployment record of a developer key's subject, derived from the delivery file alone (no table, no state): the
        principal above, no roles, never client staff. `None` for anything that is not such a subject of this agent."""
        if client_id != self._client_id or tenant_id != self._widget.account or not _SUBJECT.fullmatch(subject_id):
            return None
        return CurrentIdentity(self.principal(subject_id[len(SUBJECT_PREFIX):]), frozenset(), False)


async def run_view(kernel: Any, principal: Principal, current: Any, language: str = "auto") -> dict:
    """What a developer key reads at `GET /api/runs/<id>` (the platform's `GET /agents/<slug>/v1/runs/<id>`): the run's record, told
    by the same rules as `/v1/chat/completions` (`delivery_openai.outcome`), so the two never say different things about one run:

    - waiting for an approval: the fixed sentence (`WAITING_TEXT`) as `output`, no `partial`;
    - refused by the provider's content filter: the platform's fixed refusal sentence in `output` and `partial`, with `x_agentogami.refused`;
    - stopped on an action whose outcome is unknown: the platform's fixed sentence as `output`, no `partial`;
    - failed or cancelled: no `output` and no `partial` (a failed answer's half-written text is never shown);
    - completed: the answer, as the record has it;
    - cut short at a limit: the fixed `LIMIT_TEXT` as `output`, no `partial` (the saved partial is the model's working note);
    - no `usage` (a cost is the agent's owner's, not a developer's), whatever the status.
    Everything else of the record (`run_id`, `status`, `limit_reason`, `verification_status`, ids) is unchanged."""
    from agentogami.contracts import RunStatus
    from agentogami.hosts.delivery_openai import LIMIT_TEXT, WAITING_TEXT
    from agentogami.hosts.run_refusal import REFUSAL_MARK, content_filter_refusal, unconfirmed_answer

    body = current.model_dump(mode="json")
    body.pop("usage", None)
    if current.status is RunStatus.WAITING_APPROVAL:
        body.update(output=WAITING_TEXT, partial=None)
    elif current.status is RunStatus.LIMIT_REACHED:
        body.update(output=LIMIT_TEXT, partial=None)
    elif (unconfirmed := await unconfirmed_answer(kernel, principal, current, language)) is not None:
        body.update(output=unconfirmed, partial=None)
    elif current.status in (RunStatus.FAILED, RunStatus.CANCELLED):
        sentence = await content_filter_refusal(kernel, principal, current, language)
        if sentence is not None:
            body.update(output=sentence, partial=sentence,
                        x_agentogami={"run_id": current.run_id, "status": current.status.value, "refused": REFUSAL_MARK})
        else:
            body.update(output=None, partial=None)
    return body
