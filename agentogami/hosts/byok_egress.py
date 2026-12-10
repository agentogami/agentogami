"""Live container internal BYOK egress proxy (`POST /internal/byok-egress/{workspace_id}/{provider_id}/{path:path}`, WP3 F10).

Why this exists:
- Live deployed agent containers (`golive_deployer.py`) NEVER hold raw tenant BYOK API keys in `app.env` or on disk.
- Instead, live BYOK containers authenticate to this internal platform route with a per-workspace egress token,
  `egress_token(master, workspace_id)` = `HMAC-SHA256(AGENTOGAMI_SECRET_DEVELOPER_GATEWAY, "byok-egress\0" + workspace_id)`, which
  the Go live deployer writes into the agent's own env file (`golive_deployer._byok_rows`). It is NOT the agent's gateway secret
  (`HMAC-SHA256(master, workspace_id)`, the platform's assertion to the agent, which never leaves the platform app; the agent holds
  only its sha256): that secret is refused here. The container's gateway sends the token as the provider row's API key, so it
  arrives in the wire's own auth header (`Authorization: Bearer`, `x-api-key` or `x-goog-api-key`); `X-Agentogami-Gateway` works
  too. Whatever header carried it, it is never forwarded upstream.
- The proxy decrypts the tenant's provider key into a bounded 30-second in-memory cache (`BYOK_KEY_CACHE_TTL_S = 30.0`),
  immediately invalidated (`<1s`, zero container restarts!) whenever the owner rotates or revokes a key in Studio.
- Supports all 3 upstream wires (`openai`, `anthropic`, `gemini`), stripping caller auth headers, injecting the exact
  per-wire upstream credential header, and streaming SSE responses with `follow_redirects=False` and `trust_env=False`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import AsyncIterator, Callable, Awaitable
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from agentogami.contracts import Scope, SecretUnavailable
from agentogami.hosts.tenant_providers import TenantProviderStore, assert_safe_provider_url

__all__ = [
    "BYOK_KEY_CACHE_TTL_S",
    "EGRESS_PATH",
    "EGRESS_TOKEN_SECRET",
    "GATEWAY_HEADER",
    "byok_egress_router",
    "egress_token",
    "invalidate_byok_cache",
    "workspace_gateway_secret",
]

logger = logging.getLogger(__name__)

# docs/REFERENCE-PARAMETERS.md "BYOK egress proxy decrypted-key cache TTL"
BYOK_KEY_CACHE_TTL_S = 30.0
GATEWAY_HEADER = "X-Agentogami-Gateway"

# (client_id, tenant_id, provider_id) -> (expires_monotonic, raw_key_bytes_xor_or_secret, wire, base_url)
_KEY_CACHE: dict[tuple[str, str, str], tuple[float, Any, str, str]] = {}

_FORWARD_SAFE_HEADERS = frozenset({
    "accept",
    "content-type",
    "anthropic-version",
    "anthropic-beta",
    "x-agentogami-attempt",
})


EGRESS_PATH = "/internal/byok-egress"
EGRESS_TOKEN_SECRET = "byok_egress_token"   # the secret name a served agent's provider row reads its egress token from
_TOKEN_HEADERS = (GATEWAY_HEADER, "x-api-key", "x-goog-api-key")


def workspace_gateway_secret(master_secret: str, workspace_id: str) -> str:
    """The agent's gateway secret, the platform's assertion TO the agent (`developer_keys.py`). Never an egress credential."""
    return hmac.new(master_secret.encode("utf-8"), workspace_id.encode("utf-8"), hashlib.sha256).hexdigest()


def egress_token(master_secret: str, workspace_id: str) -> str:
    """The token a served BYOK agent spends its owner's key with, through this proxy only, for its own workspace only."""
    return hmac.new(master_secret.encode("utf-8"), f"byok-egress\x00{workspace_id}".encode("utf-8"), hashlib.sha256).hexdigest()


def _supplied_token(headers: Any) -> str:
    for name in _TOKEN_HEADERS:
        value = (headers.get(name) or "").strip()
        if value:
            return value
    auth = (headers.get("authorization") or "").strip()
    return auth[7:].strip() if auth[:7].lower() == "bearer " else ""


def invalidate_byok_cache(client_id: str, tenant_id: str, provider_id: str | None = None) -> int:
    """Immediately evict cached decrypted BYOK keys on key rotation or deletion (`<1s` zero-restart rotation)."""
    removed = 0
    target_pid = provider_id.strip().lower() if provider_id else None
    for key in list(_KEY_CACHE.keys()):
        cid, tid, pid = key
        if cid == client_id and tid == tenant_id and (target_pid is None or pid == target_pid):
            _KEY_CACHE.pop(key, None)
            removed += 1
    return removed


def _upstream_headers(wire: str, raw_key: str, inbound: MappingLike) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in inbound.items():
        lk = k.lower()
        if lk in _FORWARD_SAFE_HEADERS:
            headers[k] = v
    if wire == "anthropic":
        headers["x-api-key"] = raw_key
        headers.setdefault("anthropic-version", "2023-06-01")
    elif wire == "gemini":
        headers["x-goog-api-key"] = raw_key
    else:
        headers["Authorization"] = f"Bearer {raw_key}"
    return headers


MappingLike = Any


def byok_egress_router(
    kernel: Any,
    store: TenantProviderStore,
    *,
    gateway_master_secret: str | None,
    workspace_owner_fn: Callable[[str], Awaitable[str | None]],
    http_client: httpx.AsyncClient | None = None,
) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    async def _resolve_cached(tenant_id: str, provider_id: str) -> tuple[str, str, str]:
        client_id: str = kernel.host.settings.client_id   # read when a call comes (a stand-in kernel that mounts this need not carry one)
        pid = provider_id.strip().lower()
        cache_key = (client_id, tenant_id, pid)
        now = time.monotonic()
        cached = _KEY_CACHE.get(cache_key)
        if cached is not None and cached[0] > now:
            return cached[1].reveal(), cached[2], cached[3]
        async with kernel.host.units(Scope.system(client_id)) as uow:
            secret, wire, base_url = await store.resolve_key(
                uow.session, client_id=client_id, tenant_id=tenant_id, provider_id=pid
            )
        # Re-verify Cloud fixed-origin SSRF pin before egressing!
        checked_wire, checked_url = assert_safe_provider_url(pid, base_url, deployment_mode="cloud")
        _KEY_CACHE[cache_key] = (now + BYOK_KEY_CACHE_TTL_S, secret, checked_wire, checked_url)
        return secret.reveal(), checked_wire, checked_url

    @router.api_route(
        EGRESS_PATH + "/{workspace_id}/{provider_id}/{subpath:path}",
        methods=["GET", "POST"],
    )
    async def proxy_byok(workspace_id: str, provider_id: str, subpath: str, request: Request) -> Response:
        if not gateway_master_secret:
            return JSONResponse({"error": {"code": "egress_disabled", "message": "BYOK egress is not configured."}}, status_code=404)
        supplied = _supplied_token(request.headers)
        expected = egress_token(gateway_master_secret, workspace_id)
        if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            return JSONResponse({"error": {"code": "unauthorized", "message": "Invalid gateway assertion."}}, status_code=401)

        tenant_id = await workspace_owner_fn(workspace_id)
        if not tenant_id:
            return JSONResponse({"error": {"code": "unknown_workspace", "message": "Workspace owner not found."}}, status_code=404)

        try:
            raw_key, wire, base_url = await _resolve_cached(tenant_id, provider_id)
        except SecretUnavailable:
            return JSONResponse(
                {
                    "error": {
                        "code": "byok_key_unavailable",
                        "message": f"No active BYOK credential configured for {provider_id}. Check Models & Providers.",
                    }
                },
                status_code=401,
            )

        clean_sub = subpath.lstrip("/")
        base_clean = base_url.rstrip("/")
        if base_clean.endswith("/v1") and clean_sub.startswith("v1/"):
            clean_sub = clean_sub[3:]
        target_url = f"{base_clean}/{clean_sub}" if clean_sub else base_clean
        if request.url.query:
            # Strip any query parameter named `key` so a caller can never force a key into a URL.
            safe_q = "&".join(
                part for part in request.url.query.split("&")
                if part and not part.lower().startswith("key=")
            )
            if safe_q:
                target_url = f"{target_url}?{safe_q}"

        body_bytes = await request.body()
        out_headers = _upstream_headers(wire, raw_key, request.headers)

        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=600.0)
        req = client.build_request(request.method, target_url, content=body_bytes, headers=out_headers)
        try:
            upstream = await client.send(req, stream=True)
        except httpx.HTTPError:
            if owns_client:
                await client.aclose()
            return JSONResponse(
                {"error": {"code": "upstream_unreachable", "message": "BYOK provider could not be reached."}},
                status_code=502,
            )

        resp_headers = {}
        ct = upstream.headers.get("content-type")
        if ct:
            resp_headers["content-type"] = ct
        ra = upstream.headers.get("retry-after")
        if ra:
            resp_headers["retry-after"] = ra

        async def _stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                if owns_client:
                    await client.aclose()

        return StreamingResponse(_stream(), status_code=upstream.status_code, headers=resp_headers)

    return router
