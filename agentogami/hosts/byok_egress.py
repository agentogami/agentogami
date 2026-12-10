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
- Meters what it forwards: a call the provider answered with success and whose answer reports usage is one attempt of the agent's
  own-key usage
  (`usage_daily_rollups`, `agent_llm` / `byok`, through `usage_ledger.record_usage_rollup`, the table's one writer), with the tokens
  the PROVIDER reported in its answer (`kernel/gateway/wire_usage.py`, streamed answers included), never a figure the agent sent.
  The tenant and the agent are the ones the egress token is bound to (the workspace in the path and its owner), so an agent can
  write no usage for another agent or tenant. A call refused here, or one the provider failed, records nothing. Runs are not
  counted here (the proxy sees model calls, not runs): a live run is counted where it starts, at the platform's agent door
  (`byok_runtime.ByokRunGate`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Awaitable
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from agentogami.contracts import Scope, SecretUnavailable
from agentogami.hosts.tenant_providers import TenantProviderStore, assert_safe_provider_url
from agentogami.kernel.events.registry import BYOK_KEY_UNAVAILABLE
from agentogami.kernel.gateway.wire_usage import WireTokens, WireUsage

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
    headers["Accept-Encoding"] = "identity"     # the bytes are forwarded as they come and read for usage: never compressed
    if wire == "anthropic":
        headers["x-api-key"] = raw_key
        headers.setdefault("anthropic-version", "2023-06-01")
    elif wire == "gemini":
        headers["x-goog-api-key"] = raw_key
    else:
        headers["Authorization"] = f"Bearer {raw_key}"
    return headers


MappingLike = Any

_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}")
_PATH_MODEL = re.compile(r"models/([A-Za-z0-9][A-Za-z0-9._/@-]{0,199}?)(?::[A-Za-z]+)?$")   # the gemini wire names its model in the path

UsageRecorder = Callable[..., Awaitable[None]]


def _model_of(body: bytes, subpath: str, reported: WireTokens | None) -> str:
    """The model a forwarded call's usage is filed under: the one the request named (the owner's model id, as the agent's provider
    row was written at Go live), else the one in the gemini wire's path, else the one the provider said answered. A label only: the
    tenant, the agent and the counts never come from the request."""
    try:
        named = json.loads(body).get("model") if body else None
    except (ValueError, UnicodeDecodeError, AttributeError, RecursionError):
        named = None
    if isinstance(named, str) and _MODEL_ID.fullmatch(named):
        return named
    found = _PATH_MODEL.search(subpath)
    if found:
        return found.group(1)
    return reported.model if reported is not None and reported.model else "unknown"


def byok_egress_router(
    kernel: Any,
    store: TenantProviderStore,
    *,
    gateway_master_secret: str | None,
    workspace_owner_fn: Callable[[str], Awaitable[str | None]],
    http_client: httpx.AsyncClient | None = None,
    record_usage: UsageRecorder | None = None,
) -> APIRouter:
    """`record_usage(tenant_id=, workspace_id=, provider_id=, model_id=, tokens=)` files one forwarded call's usage; the default
    writes it through the usage table's one writer (`usage_ledger.record_usage_rollup`) in its own unit."""
    client_id: str = kernel.host.settings.client_id
    router = APIRouter(include_in_schema=False)

    async def _write_usage(*, tenant_id: str, workspace_id: str, provider_id: str, model_id: str, tokens: WireTokens | None) -> None:
        from agentogami.hosts.usage_ledger import record_usage_rollup
        found = tokens or WireTokens()
        async with kernel.host.units(Scope.system(client_id)) as uow:
            await record_usage_rollup(
                uow.session, client_id=client_id, tenant_id=tenant_id, workspace_id=workspace_id, category="agent_llm",
                provider_id=provider_id, model_id=model_id, billing_mode="byok", attempt_delta=1,
                input_tokens=found.input_tokens, output_tokens=found.output_tokens, cache_read_tokens=found.cache_read_tokens,
                cache_write_tokens=found.cache_write_tokens)

    recorder = record_usage or _write_usage

    async def _resolve_cached(tenant_id: str, provider_id: str) -> tuple[str, str, str]:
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
                        # The registry's own-key reason: the agent's gateway types this refusal by the code (`errors.Fatal`)
                        "code": BYOK_KEY_UNAVAILABLE,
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

        # Only a call the provider answered with success is metered: a refusal or a failure is no attempt of the agent's usage
        meter = WireUsage(ct) if 200 <= upstream.status_code < 300 else None
        pid = provider_id.strip().lower()

        async def _stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    if meter is not None:
                        meter.feed(chunk)
                    yield chunk
            finally:
                await upstream.aclose()
                if owns_client:
                    await client.aclose()
                reported = meter.tokens() if meter is not None else None
                if reported is not None:      # a model call: the provider reported its usage (a model list, say, reports none)
                    try:
                        await recorder(tenant_id=tenant_id, workspace_id=workspace_id, provider_id=pid,
                                       model_id=_model_of(body_bytes, clean_sub, reported), tokens=reported)
                    except Exception as error:  # noqa: BLE001 - usage figures never break a forwarded answer; the class name only
                        logger.warning("own-key usage of %s not written (%s)", workspace_id, type(error).__name__)

        return StreamingResponse(_stream(), status_code=upstream.status_code, headers=resp_headers)

    return router
