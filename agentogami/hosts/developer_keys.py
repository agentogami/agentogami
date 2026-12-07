"""Developer keys of a live agent, and the platform's side of its public address (phase 1; spec
docs/refactor/specs/developer-platform-mcp.md). The Studio routes behind the Connect panel, the `alk_` key itself and the
gateway's settings.

**The key.** `alk_` + 40 base62 characters + a 6-character base62 CRC32 checksum of those 40 (GitHub's token format, NET-NEW for
us): a scanner can find it and the gateway can refuse a mistyped one without a database read. It is shown once, when it is made,
and only its sha256 is kept (`developer_keys.secret_sha256`, never the key); `hint` is its last four characters and `key_id` (12 hex,
random, unrelated to the secret) names it everywhere else, including the agent's principal `developer-key:<key_id>`. A workspace has
at most `MAX_KEYS` live keys (OBSERVED: `owner_access.MAX_KEYS`).

**The routes** (all the current human owner of the workspace only, as Go live; `GoLive.human`):

| Route | Answer |
|---|---|
| `GET /api/workspaces/{ws_id}/connect` | `{"state", "agent": {"name", "model", "slug"} or null, "base_url", "mcp_url", "limits"}` |
| `GET /api/workspaces/{ws_id}/developer-keys` | `{"keys": [Key]}` |
| `POST /api/workspaces/{ws_id}/developer-keys` `{"name"}` | 201 `{"key": Key, "secret": "alk_..."}`, `Cache-Control: no-store` |
| `DELETE /api/workspaces/{ws_id}/developer-keys/{key_id}` | 204, idempotent |

`state` is `off` (this server does not serve agents, or the developer platform is not set up: no `AGENTOGAMI_SECRET_DEVELOPER_GATEWAY` or
`AGENTOGAMI_PUBLIC_URL`), `not_live` (nothing serves this workspace), `internal_agent` (an internal agent takes no developer
key), `restart_needed` (served before the gateway existed, or since the gateway secret was rotated: its container is not on the ingress
network or does not know the current secret; Stop and Start it) or `ready`. Errors: 401 not signed in, 403 not the workspace's human owner, 404 unknown, 409
`{"detail": {"code": "off" | "not_live" | "internal_agent" | "key_limit", "message"}}`, 422 validation. `mcp_url` is null unless the served version answers MCP (`ServeState.mcp`, phase 2).

The address row (`agent_addresses`) is made on the first `connect` of a ready agent or on the first key, never for an agent that
cannot have keys. Every write is policy's (`kernel/policy/developer_keys.py`); this module holds no SQL.

Benchmark: `hosts/owner_access.py` (the appliance owner's `ak_` keys: 50 live, shown once, sha256 at rest, revoked key refused on its
next request, a key is never staff) is the in-repo template; GitHub's token format (prefix, random part, CRC32 checksum in base62)
for the key. Hermes `hermes_cli/auth.py:has_usable_secret` guards the gateway secret. Numbers: docs/REFERENCE-PARAMETERS.md,
"Developer platform".
"""

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import string
import zlib
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import StringConstraints, field_validator
from starlette.exceptions import HTTPException

from agentogami.contracts import GuardViolation, NotFound, Principal, Scope
from agentogami.hosts.auth import has_usable_secret
from agentogami.hosts.delivery import shown_agent_name
from agentogami.hosts.settings import SettingsError
from agentogami.kernel.policy.developer_keys import (Address, KeyRow, address_of, create_key, ensure_address, list_keys, revoke_key)

__all__ = ["CONNECT_STATES", "GATEWAY_SECRET_VAR", "KEY_PREFIX", "LIMITS", "MAX_KEYS", "PUBLIC_URL_VAR", "GatewayConfig",
           "GatewayRefused", "checksum_ok", "developer_keys_router", "key_digest", "make_key", "slug_for"]

logger = logging.getLogger(__name__)

GATEWAY_SECRET_VAR = "AGENTOGAMI_SECRET_DEVELOPER_GATEWAY"
PUBLIC_URL_VAR = "AGENTOGAMI_PUBLIC_URL"
KEY_PREFIX = "alk_"
BODY_CHARS, CHECKSUM_CHARS = 40, 6
MIN_GATEWAY_SECRET_CHARS = 32   # `openssl rand -hex 32` is 64
KEY_ID_BYTES = 6                # 12 hex characters
# docs/REFERENCE-PARAMETERS.md, "Developer platform".
MAX_KEYS = 50                   # OBSERVED: hosts/owner_access.py MAX_KEYS
RUNS_PER_MINUTE = 30            # OBSERVED: hosts/delivery_limits.py DeliveryLimits.completions
REQUESTS_PER_MINUTE = 120       # NET-NEW: MCP adds initialize and tools/list per connection; 4x the run rate
CONCURRENT_RUNS = 4             # NET-NEW: one key cannot occupy the whole agent
FAILED_AUTH_PER_MINUTE = 10     # OBSERVED: hosts/owner_access.py LOGIN_ATTEMPTS
LIMITS = {"runs_per_minute": RUNS_PER_MINUTE, "requests_per_minute": REQUESTS_PER_MINUTE, "concurrent_runs": CONCURRENT_RUNS,
          "max_keys": MAX_KEYS}
SLUG_BASE_CHARS = 40            # NET-NEW: the shown name's slug, so a path stays short
SLUG_SUFFIX_CHARS = 6           # NET-NEW: 6 of 32 symbols (about 10^9): not guessable from the name, rarely collides
RESERVED_SLUGS = frozenset({"conversation"})   # a Studio route (`ui/src/main.tsx`): an address is never that segment
NAME_CHARS = 60
STATS_DAYS = 30                 # the Connect panel's counts
CONNECT_STATES = ("off", "not_live", "restart_needed", "internal_agent", "ready")

_BASE62 = string.digits + string.ascii_uppercase + string.ascii_lowercase
_KEY = re.compile(rf"^{KEY_PREFIX}[0-9A-Za-z]{{{BODY_CHARS + CHECKSUM_CHARS}}}$")
_KEY_ID = re.compile(r"^[0-9a-f]{12}$")
_SLUG_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"


class GatewayRefused(SettingsError):
    """The developer platform's settings cannot start: the gateway secret is a placeholder or too short, or the public address is
    not an origin. `variable` names the setting, never its value."""


# ---- the key ------------------------------------------------------------------------------------------------------------


def _base62(number: int, width: int) -> str:
    digits = []
    for _ in range(width):
        number, digit = divmod(number, 62)
        digits.append(_BASE62[digit])
    return "".join(reversed(digits))


def _checksum(body: str) -> str:
    return _base62(zlib.crc32(body.encode("ascii")), CHECKSUM_CHARS)


# Pattern from GitHub's token format (prefix + random part + a CRC32 checksum in base62; github.blog "behind GitHub's new
# authentication token formats"), with changes: 40 random characters instead of 30, and our `alk_` prefix.
def make_key() -> tuple[str, str]:
    """(a new key, its 12-hex id). The key's random part is 40 base62 characters (about 238 bits)."""
    body = "".join(secrets.choice(_BASE62) for _ in range(BODY_CHARS))
    return KEY_PREFIX + body + _checksum(body), secrets.token_hex(KEY_ID_BYTES)


def checksum_ok(token: str) -> bool:
    """Whether `token` is shaped like a key and its checksum holds: no database is read for a token that fails this."""
    if not _KEY.fullmatch(token):
        return False
    body = token[len(KEY_PREFIX):len(KEY_PREFIX) + BODY_CHARS]
    return hmac.compare_digest(token[-CHECKSUM_CHARS:], _checksum(body))


def key_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def slug_for(name: str) -> str:
    """A new address slug: the shown name in lowercase ASCII words joined by `-` (at most `SLUG_BASE_CHARS`), then `-` and six random
    characters of `[a-z2-7]`. A name with no usable letters, and the reserved `conversation`, become `agent`."""
    base = re.sub(r"[^a-z0-9]+", "-", shown_agent_name(name, "agent").lower()).strip("-")[:SLUG_BASE_CHARS].strip("-")
    if not base or base in RESERVED_SLUGS:
        base = "agent"
    return base + "-" + "".join(secrets.choice(_SLUG_ALPHABET) for _ in range(SLUG_SUFFIX_CHARS))


# ---- the settings -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GatewayConfig:
    """The platform's developer-platform settings, read from the environment by this module only (no `HostSettings` change)."""

    secret: bytes
    public_url: str

    def __repr__(self) -> str:
        return f"GatewayConfig({self.public_url})"

    @classmethod
    def from_environment(cls, environ: Any = None) -> "GatewayConfig | None":
        """`None` unless the gateway secret AND the public address are both set (the platform serves developer keys only then).
        A secret that is a placeholder or under 32 characters, or an address that is not an `http(s)` origin, refuses the start."""
        import os
        env = os.environ if environ is None else environ
        raw, url = (env.get(GATEWAY_SECRET_VAR) or "").strip(), (env.get(PUBLIC_URL_VAR) or "").strip()
        if not raw or not url:
            return None
        if not has_usable_secret(raw, min_length=MIN_GATEWAY_SECRET_CHARS):
            raise GatewayRefused(GATEWAY_SECRET_VAR, f"is a placeholder or under {MIN_GATEWAY_SECRET_CHARS} characters: use "
                                 "`openssl rand -hex 32`")
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/") or parts.query
                or parts.fragment or parts.username or parts.password):
            raise GatewayRefused(PUBLIC_URL_VAR, "must be one origin such as https://app.agentogami.com")
        return cls(secret=raw.encode("utf-8"), public_url=f"{parts.scheme}://{parts.netloc}")

    def gateway_secret(self, workspace_id: str) -> str:
        """`HMAC-SHA256(secret, workspace_id)` in hex: what the platform presents to ONE agent's ui container."""
        return hmac.new(self.secret, workspace_id.encode("utf-8"), hashlib.sha256).hexdigest()

    def gateway_sha256(self, workspace_id: str) -> str:
        """Its sha256: the only form that reaches the deployer and the agent's `app.env`."""
        return hashlib.sha256(self.gateway_secret(workspace_id).encode("ascii")).hexdigest()

    def base_url(self, slug: str) -> str:
        return f"{self.public_url}/agents/{slug}/v1"

    def mcp_url(self, slug: str) -> str:
        """phase 2: the agent's MCP address, beside its API address."""
        return f"{self.public_url}/agents/{slug}/mcp"

    def chat_base(self, slug: str) -> str:
        """Where the agent's public chat page (`/chat`) and widget (`/widget.js`, `/widget/v1/...`) are served by the gateway."""
        return f"{self.public_url}/agents/{slug}"


# ---- the Studio routes ----------------------------------------------------------------------------------------------------


def _stamp(when) -> str | None:
    return None if when is None else when.isoformat()


def key_json(row: KeyRow) -> dict[str, Any]:
    return {"id": row.key_id, "name": row.name, "hint": row.hint, "prefix": KEY_PREFIX, "created_at": _stamp(row.created_at),
            "last_used_at": _stamp(row.last_used_at), "requests_total": row.requests_total, "requests_30d": row.requests_30d,
            "rate_limited_30d": row.rate_limited_30d, "revoked_at": _stamp(row.revoked_at)}


def _conflict(code: str, message: str) -> HTTPException:
    return HTTPException(409, detail={"code": code, "message": message})


MESSAGES = {
    "off": "This server does not offer developer keys.",
    "not_live": "This agent is not live. Go live, then make a key.",
    "internal_agent": "This agent is internal: only your team uses it, so it takes no developer keys.",
    "restart_needed": "This agent has to be stopped and started again before it can take developer keys (it went live before they existed, or the server's gateway secret changed).",
    "key_limit": f"This agent already has {MAX_KEYS} live keys. Revoke one first.",
}

KeyName = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=NAME_CHARS)]


# (A retired or deleted workspace has its keys revoked and its address retired by the retirement coordinator's `developer_keys` step.)
def developer_keys_router(kernel, products, authenticator, golive, config: GatewayConfig | None) -> APIRouter:
    """The four Studio routes (the module docstring). `golive` is the host's `GoLive` (its human check and the deployer's state)."""
    from agentogami.hosts.api import bearer
    from agentogami.hosts.product_routes import ProductBody, read_body

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api/workspaces/{ws_id}", tags=["developer"])
    client_scope = lambda principal: Scope.system(principal.client_id)   # noqa: E731 (the rows are the client's, tenant `*`)

    class KeyBody(ProductBody):
        name: KeyName

        @field_validator("name")
        @classmethod
        def _printable(cls, value: str) -> str:
            if not value.isprintable():
                raise ValueError("a key's name is printable text")
            return value

    async def owner(ws_id: str, principal: actor) -> Principal:
        from agentogami.hosts.committed_build import WorkspaceError   # the recorded adapter re-exports it (05.49 ratchet)
        try:
            await golive.human(principal, ws_id)
        except HTTPException:
            raise
        except (GuardViolation, NotFound, WorkspaceError):
            raise HTTPException(404, "The agent is unavailable.") from None
        return principal

    human = Annotated[Principal, Depends(owner)]

    async def body_of(request: Request, ws_id: str, principal: human) -> KeyBody:
        return await read_body(request, KeyBody)

    def read_state(wid: str):
        """(state, the deployer's state or None): the Connect state of this workspace (the module docstring)."""
        if config is None or not golive.configured:
            return "off", None
        served = golive.state_of(wid)
        if served is None or served.kind != "serve" or served.serving is None:
            return "not_live", served
        if served.audience == "internal":
            return "internal_agent", served
        if served.upstream is None or (config is not None and served.gateway_sha256 != config.gateway_sha256(wid)):
            # served before the gateway, or started with another gateway secret than the platform holds now (a rotation): either way
            # the agent would refuse the platform's assertion until it is stopped and started
            return "restart_needed", served
        return "ready", served

    async def address(principal: Principal, wid: str, served, *, make: bool) -> Address | None:
        async with kernel.host.units(client_scope(principal)) as uow:
            if not make:
                return await address_of(uow, principal.client_id, wid)
            return await ensure_address(uow, client_id=principal.client_id, workspace_id=wid,
                                        make_slug=lambda: slug_for(served.spec_ref.name))

    @router.get("/connect")
    async def connect(ws_id: str, principal: human) -> JSONResponse:
        state, served = await asyncio.to_thread(read_state, ws_id)
        found = None
        if state in ("ready", "restart_needed"):
            found = await address(principal, ws_id, served, make=state == "ready")
        shown = None if served is None or state == "off" else shown_agent_name(served.spec_ref.name, "agent")
        agent = None if shown is None else {"name": shown, "model": shown, "slug": None if found is None else found.slug}
        ready = state == "ready" and found is not None and config is not None
        base = config.base_url(found.slug) if ready else None
        mcp_url = config.mcp_url(found.slug) if ready and served.mcp else None   # (an agent started before phase 2 has none: Stop and Start)
        return JSONResponse({"state": state, "agent": agent, "base_url": base, "mcp_url": mcp_url, "limits": LIMITS},
                            headers={"Cache-Control": "no-store"})

    @router.get("/developer-keys")
    async def keys(ws_id: str, principal: human) -> JSONResponse:
        now = kernel.clock()
        async with kernel.host.units(client_scope(principal)) as uow:
            rows = await list_keys(uow, principal.client_id, ws_id, since=(now - timedelta(days=STATS_DAYS - 1)).date())
        return JSONResponse({"keys": [key_json(row) for row in rows]}, headers={"Cache-Control": "no-store"})

    @router.post("/developer-keys", status_code=201)
    async def make(ws_id: str, principal: human, body: Annotated[KeyBody, Depends(body_of)]) -> JSONResponse:
        billing = getattr(kernel, "_billing", None)
        if billing is not None:   # A plan without the developer API makes no key (402 plan_required), checked here
            await billing.require_developer_api(principal)
        state, served = await asyncio.to_thread(read_state, ws_id)
        if state != "ready":
            raise _conflict("not_live" if state == "restart_needed" else state, MESSAGES[state])
        token, key_id = make_key()
        now = kernel.clock()
        async with kernel.host.units(client_scope(principal)) as uow:
            await ensure_address(uow, client_id=principal.client_id, workspace_id=ws_id,
                                 make_slug=lambda: slug_for(served.spec_ref.name))
            row = await create_key(uow, client_id=principal.client_id, workspace_id=ws_id, key_id=key_id, name=body.name,
                                   hint=token[-4:], secret_sha256=key_digest(token), created_by=principal.subject_id, now=now,
                                   max_live=MAX_KEYS)
        if row is None:
            raise _conflict("key_limit", MESSAGES["key_limit"])
        return JSONResponse({"key": key_json(row), "secret": token}, status_code=201, headers={"Cache-Control": "no-store"})

    @router.delete("/developer-keys/{key_id}", status_code=204)
    async def revoke(ws_id: str, key_id: str, principal: human) -> Response:
        if not _KEY_ID.fullmatch(key_id):
            raise HTTPException(404, "There is no such key.")
        async with kernel.host.units(client_scope(principal)) as uow:
            found = await revoke_key(uow, client_id=principal.client_id, workspace_id=ws_id, key_id=key_id,
                                     by=principal.subject_id, now=kernel.clock())
        if found is None:
            raise HTTPException(404, "There is no such key.")
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return router
