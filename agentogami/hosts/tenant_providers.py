"""Multi-tenant Cloud BYOK AEAD vault, Cloud SSRF guard & plan-configured BYOK allowances (WP3 F9 & F10).

Single writer of `tenant_provider_credentials` and `workspace_model_defaults` (migration 0066; registered in
`kernel/state/writers.py:PRIVATE_TABLE_WRITERS`).

Security invariants:
1. **Strict isolation from 04.86 end-user tool credentials:** Separate tables, separate ChaCha20-Poly1305 envelope DEK,
   separate master KEK (`AGENTOGAMI_PROVIDER_KEK`), and address+tenant-bound AAD
   (`tenant-provider:{client_id}:{tenant_id}:{provider_id}:{address}:v{key_version}`). Cross-tenant or cross-address
   decryption fails closed (`SecretUnavailable`).
2. **Cloud SSRF Hardening:** In Cloud mode (`deployment_mode == "cloud"`), standard providers (`openai`, `anthropic`,
   `google`, `openrouter`, `cohere`, `jina`) hard-pin their official HTTPS origins in `CLOUD_FIXED_ORIGINS` (any custom
   `base_url` is refused with `422`). Regional enterprise `bedrock` / `foundry` URLs must pass
   `gateway/provider_routes.direct_route` AND `assert_public_https_url` (blocking loopback, RFC1918, link-local / AWS
   IMDS `169.254.169.254`, non-HTTPS schemes, and embedded credentials).
3. **BYOK allowance comes from the operator's plan file, never from code:** with billing on, a plan allows a tenant's own
   provider keys only when its `features` in the billing config carry `byok_included_runs` (a whole number of hosted runs
   per month), optionally with `byok_overage_credits_per_run` (credits per run above that, charged only when the tenant
   opts in). A plan without them refuses BYOK with `402 byok_not_in_plan`. Without billing, nothing is restricted.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import os
import secrets
import socket
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    Table,
    Text,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agentogami.contracts import Secret, SecretErrorKind, SecretUnavailable
from agentogami.kernel.gateway import provider_routes

__all__ = [
    "BYOK_REFUSED",
    "BYOK_UNLIMITED",
    "CLOUD_FIXED_ORIGINS",
    "PROVIDER_KEK_VAR",
    "ByokAllowance",
    "ByokEntitlementError",
    "ProviderSSRFRefused",
    "TenantProviderStore",
    "WorkspaceModelDefaults",
    "assert_safe_provider_url",
    "byok_allowance_from_features",
    "deployment_mode",
    "plan_byok_allowance",
    "tenant_provider_credentials",
    "workspace_model_defaults",
]

logger = logging.getLogger(__name__)

PROVIDER_KEK_VAR = "AGENTOGAMI_PROVIDER_KEK"
DEPLOYMENT_MODE_VAR = "AGENTOGAMI_DEPLOYMENT_MODE"
BILLING_CONFIG_VAR = "AGENTOGAMI_BILLING_CONFIG"   # the same name as hosts/billing.CONFIG_VAR (not imported: billing is optional)
NONCE_BYTES = 12
KEY_BYTES = 32
_DEK_AAD_PREFIX = b"agentogami.tenant-provider.dek.v1\x00"
_VAL_AAD_PREFIX = b"agentogami.tenant-provider.val.v1\x00"

CLOUD_FIXED_ORIGINS: Mapping[str, tuple[str, str]] = {
    "anthropic": ("anthropic", "https://api.anthropic.com"),
    "openai": ("openai", "https://api.openai.com/v1"),
    "google": ("gemini", "https://generativelanguage.googleapis.com"),
    "gemini": ("gemini", "https://generativelanguage.googleapis.com"),
    "openrouter": ("openai", "https://openrouter.ai/api/v1"),
    "cohere": ("rerank", "https://api.cohere.com/v2"),
    "jina": ("rerank", "https://api.jina.ai/v1"),
}

_metadata = MetaData()

tenant_provider_credentials = Table(
    "tenant_provider_credentials",
    _metadata,
    Column("client_id", Text, primary_key=True),
    Column("tenant_id", Text, primary_key=True),
    Column("provider_id", Text, primary_key=True),
    Column("wire", Text, nullable=False),
    Column("base_url", Text, nullable=True),
    Column("key_version", SmallInteger, nullable=False),
    Column("dek_wrapped", LargeBinary, nullable=False),
    Column("ciphertext", LargeBinary, nullable=False),
    Column("nonce", LargeBinary, nullable=False),
    Column("key_suffix", Text, nullable=False),
    Column("last_probe_status", Text, nullable=True),
    Column("last_probe_ms", Integer, nullable=True),
    Column("last_probed_at", DateTime(timezone=True), nullable=True),
    Column("updated_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

workspace_model_defaults = Table(
    "workspace_model_defaults",
    _metadata,
    Column("client_id", Text, primary_key=True),
    Column("tenant_id", Text, primary_key=True),
    Column("billing_mode", Text, nullable=False),
    Column("default_brain_model", Text, nullable=False),
    Column("default_llm", Text, nullable=False),
    Column("default_embedding", Text, nullable=False),
    Column("default_reranker", Text, nullable=True),
    Column("byok_overage_opt_in", Boolean, nullable=False),
    Column("updated_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


class ProviderSSRFRefused(ValueError):
    """Raised when a Cloud provider URL violates fixed-origin or private-network SSRF rules."""


class ByokEntitlementError(PermissionError):
    """Raised with `code` (`byok_not_in_plan` | `byok_run_limit_reached`) for HTTP 402 responses."""

    def __init__(self, code: str, message: str, *, upgrade_url: str = "/pricing") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.upgrade_url = upgrade_url


@dataclass(frozen=True)
class ByokAllowance:
    """What a tenant may do with its own provider keys. `included_runs=None`: no monthly cap.
    `overage_credits_per_run=None`: no paid overage above the cap."""

    allowed: bool
    included_runs: int | None = None
    overage_credits_per_run: int | None = None


BYOK_UNLIMITED = ByokAllowance(allowed=True)
BYOK_REFUSED = ByokAllowance(allowed=False)


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def byok_allowance_from_features(features: Mapping[str, Any] | None) -> ByokAllowance:
    """A billing plan's BYOK allowance from its `features` (the billing config's `plans.<plan>.features`). Anything but a
    whole `byok_included_runs` refuses; a missing, zero or malformed `byok_overage_credits_per_run` offers no overage."""
    if not isinstance(features, Mapping) or not _whole(features.get("byok_included_runs")):
        return BYOK_REFUSED
    overage = features.get("byok_overage_credits_per_run")
    return ByokAllowance(
        allowed=True,
        included_runs=features["byok_included_runs"],
        overage_credits_per_run=overage if _whole(overage) and overage > 0 else None,
    )


def deployment_mode(environ: Mapping[str, str] | None = None, *, billing_on: bool = False) -> str:
    """`"cloud"` or `"self_hosted"`: `AGENTOGAMI_DEPLOYMENT_MODE` when it names one, else Cloud exactly when billing is on (an active
    billing object, or `AGENTOGAMI_BILLING_CONFIG` set, which is what turns billing on)."""
    env = os.environ if environ is None else environ
    explicit = (env.get(DEPLOYMENT_MODE_VAR) or "").strip().lower()
    if explicit in ("cloud", "self_hosted"):
        return explicit
    return "cloud" if billing_on or bool((env.get(BILLING_CONFIG_VAR) or "").strip()) else "self_hosted"


async def plan_byok_allowance(billing: Any, tenant_id: str) -> tuple[str | None, ByokAllowance]:
    """The tenant's billing plan key and its BYOK allowance (one rule for the settings routes and the run gate). Without billing there
    is no plan and BYOK is unrestricted; an account the operator comps is unrestricted; otherwise the plan's `features` decide. A
    billing read that fails refuses BYOK (fail closed) and is logged by class name only."""
    if billing is None:
        return None, BYOK_UNLIMITED
    try:
        if await billing.comped(tenant_id):
            return None, BYOK_UNLIMITED
        plan = (await billing.plans_of([tenant_id])).get(tenant_id)
        spec = billing.service.config.plans.get(plan) if plan else None
    except Exception as error:  # noqa: BLE001 - fail closed, never leak billing internals to the caller
        logger.warning("providers: the billing plan could not be read (%s); BYOK refused", type(error).__name__)
        return None, BYOK_REFUSED
    return plan, byok_allowance_from_features(getattr(spec, "features", None))


@dataclass(frozen=True)
class WorkspaceModelDefaults:
    billing_mode: str = "managed"
    # An empty model id is "not chosen": the brain and new knowledge indexes keep the deployment's own model and each agent keeps
    # its own built model (the settings route answers what that is, `deployment_defaults`).
    default_brain_model: str = ""
    default_llm: str = ""
    default_embedding: str = ""
    default_reranker: str | None = None
    byok_overage_opt_in: bool = False
    # True when the tenant saved these defaults (a `workspace_model_defaults` row). Only saved defaults change what runs: without a
    # row every agent keeps the model it was built with (hosts/byok_runtime.py).
    saved: bool = False


def _is_forbidden_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def assert_safe_provider_url(
    provider_id: str,
    base_url: str | None,
    *,
    deployment_mode: str,
    resolve_dns: bool = False,
) -> tuple[str, str]:
    """Validate `(provider_id, base_url)` for `deployment_mode` (`"cloud"` or `"self_hosted"`), returning
    `(wire, pinned_address)` or raising `ProviderSSRFRefused`."""
    pid = provider_id.strip().lower()
    if deployment_mode == "cloud":
        if pid in ("ollama", "local", "vllm", "infinity", "compatible"):
            raise ProviderSSRFRefused("Local and custom LAN model endpoints are disabled on Agentogami Cloud.")
        if pid in CLOUD_FIXED_ORIGINS:
            wire, official = CLOUD_FIXED_ORIGINS[pid]
            if base_url is not None and base_url.strip().rstrip("/") != official.rstrip("/"):
                raise ProviderSSRFRefused(
                    f"{pid} uses its pinned official HTTPS endpoint on Cloud; custom base_url is not permitted."
                )
            return wire, official
        if pid in ("bedrock", "foundry"):
            if not base_url or not base_url.strip():
                raise ProviderSSRFRefused(f"{pid} requires a verified regional HTTPS endpoint.")
            candidate = base_url.strip().rstrip("/")
            parsed = urlparse(candidate)
            if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ProviderSSRFRefused("Cloud enterprise endpoints must use clean HTTPS URLs without credentials.")
            host = (parsed.hostname or "").strip()
            if not host:
                raise ProviderSSRFRefused("Cloud enterprise endpoint is missing a hostname.")
            try:
                if _is_forbidden_ip(host):
                    raise ProviderSSRFRefused("Cloud provider URL must not target internal or private IP addresses.")
            except ValueError:
                pass
            try:
                route = provider_routes.direct_route(candidate)
            except provider_routes.RouteRefused as exc:
                raise ProviderSSRFRefused(str(exc)) from None
            if route is None or route.kind != pid:
                raise ProviderSSRFRefused(f"URL is not a verified {pid} direct endpoint.")
            if resolve_dns:
                try:
                    infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
                except socket.gaierror as exc:
                    raise ProviderSSRFRefused("Could not resolve enterprise endpoint hostname.") from exc
                for info in infos:
                    resolved_ip = info[4][0]
                    if _is_forbidden_ip(resolved_ip):
                        raise ProviderSSRFRefused("Resolved enterprise endpoint points to a forbidden private IP.")
            return "anthropic", route.base_url
        raise ProviderSSRFRefused(f"Unsupported Cloud provider {pid!r}.")

    # Self-hosted mode: fixed labs keep official URLs unless overridden on compatible/local servers.
    if pid in CLOUD_FIXED_ORIGINS and not base_url:
        return CLOUD_FIXED_ORIGINS[pid]
    candidate = (base_url or "").strip().rstrip("/")
    if not candidate:
        if pid in ("ollama", "local"):
            return "openai", "http://localhost:11434/v1"
        if pid == "infinity":
            return "openai", "http://127.0.0.1:7997"
        raise ProviderSSRFRefused(f"Provide base_url for {pid}.")
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ProviderSSRFRefused("Provider base_url must be a valid HTTP(S) URL without embedded credentials.")
    wire = CLOUD_FIXED_ORIGINS[pid][0] if pid in CLOUD_FIXED_ORIGINS else ("rerank" if pid in ("cohere", "jina") else "openai")
    return wire, candidate


def _kek_from_environ(environ: Mapping[str, str] | None = None) -> bytes:
    env = os.environ if environ is None else environ
    raw = (env.get(PROVIDER_KEK_VAR) or "").strip()
    if raw:
        try:
            decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
            if len(decoded) == KEY_BYTES:
                return decoded
        except Exception:  # noqa: BLE001
            pass
        return hashlib.sha256(raw.encode("utf-8")).digest()
    # Deterministic dev/test fallback derived from developer gateway secret when configured, else ephemeral dev salt.
    fallback = (env.get("AGENTOGAMI_SECRET_DEVELOPER_GATEWAY") or "agentogami-dev-provider-kek-not-for-prod").encode("utf-8")
    return hashlib.sha256(b"tenant-provider-kek.v1:" + fallback).digest()


def _dek_aad(client_id: str, tenant_id: str, provider_id: str, key_version: int) -> bytes:
    return _DEK_AAD_PREFIX + f"{client_id}\x00{tenant_id}\x00{provider_id}\x00v{key_version}".encode("utf-8")


def _val_aad(client_id: str, tenant_id: str, provider_id: str, address: str, key_version: int) -> bytes:
    return _VAL_AAD_PREFIX + f"{client_id}\x00{tenant_id}\x00{provider_id}\x00{address}\x00v{key_version}".encode("utf-8")


class TenantProviderStore:
    """Envelope-encrypted multi-tenant Cloud BYOK & workspace model defaults store."""

    def __init__(self, *, kek: bytes | None = None, environ: Mapping[str, str] | None = None) -> None:
        env = os.environ if environ is None else environ
        key = _kek_from_environ(env) if kek is None else kek
        if len(key) != KEY_BYTES:
            raise ValueError("Provider KEK must be 32 bytes")
        self._kek = key
        # Cloud never seals customer keys under the development fallback KEK: `set_key` refuses until the operator sets one.
        self._kek_explicit = kek is not None or bool((env.get(PROVIDER_KEK_VAR) or "").strip())

    def check_plan_entitlement(self, allowance: ByokAllowance) -> None:
        """Refuse a tenant's own provider keys when its plan does not include them."""
        if not allowance.allowed:
            raise ByokEntitlementError(
                "byok_not_in_plan",
                "Your plan does not include connecting your own provider keys. Upgrade your plan to use them.",
            )

    def check_run_cap(self, allowance: ByokAllowance, *, byok_runs_this_month: int, overage_opt_in: bool) -> int:
        """The credits to charge for one more hosted BYOK run: `0` within the plan's included runs, the plan's overage price
        above them when the tenant opted in and the plan offers one, else `ByokEntitlementError("byok_run_limit_reached")`."""
        self.check_plan_entitlement(allowance)
        cap = allowance.included_runs
        if cap is None or byok_runs_this_month < cap:
            return 0
        if overage_opt_in and allowance.overage_credits_per_run is not None:
            return allowance.overage_credits_per_run
        raise ByokEntitlementError(
            "byok_run_limit_reached",
            f"You have used the {cap:,} hosted runs with your own keys that your plan includes this month. "
            "Upgrade your plan" + (" or turn on overage in Models & Providers." if allowance.overage_credits_per_run else "."),
        )

    async def set_key(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        tenant_id: str,
        provider_id: str,
        raw_key: str,
        base_url: str | None,
        updated_by: str,
        deployment_mode: str = "cloud",
        key_version: int = 1,
    ) -> dict[str, Any]:
        cleaned = raw_key.strip()
        if deployment_mode == "cloud" and not self._kek_explicit:
            raise ValueError(f"Provider keys cannot be stored yet: the operator has not set {PROVIDER_KEK_VAR}.")
        if len(cleaned) < 8 or not cleaned.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in cleaned):
            raise ValueError("API key must be printable ASCII without spaces or line breaks (at least 8 characters).")
        Secret(cleaned)
        wire, address = assert_safe_provider_url(provider_id, base_url, deployment_mode=deployment_mode)
        pid = provider_id.strip().lower()

        dek = secrets.token_bytes(KEY_BYTES)
        dek_nonce = secrets.token_bytes(NONCE_BYTES)
        val_nonce = secrets.token_bytes(NONCE_BYTES)
        wrapped = dek_nonce + ChaCha20Poly1305(self._kek).encrypt(
            dek_nonce, dek, _dek_aad(client_id, tenant_id, pid, key_version)
        )
        ciphertext = ChaCha20Poly1305(dek).encrypt(
            val_nonce, cleaned.encode("utf-8"), _val_aad(client_id, tenant_id, pid, address, key_version)
        )
        suffix = cleaned[-4:]
        now = datetime.now(timezone.utc)

        stmt = pg_insert(tenant_provider_credentials).values(  # writer-check: tenant_provider_credentials
            client_id=client_id,
            tenant_id=tenant_id,
            provider_id=pid,
            wire=wire,
            base_url=address,
            key_version=key_version,
            dek_wrapped=wrapped,
            ciphertext=ciphertext,
            nonce=val_nonce,
            key_suffix=suffix,
            updated_by=updated_by,
            created_at=now,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["client_id", "tenant_id", "provider_id"],
            set_={
                "wire": wire,
                "base_url": address,
                "key_version": key_version,
                "dek_wrapped": wrapped,
                "ciphertext": ciphertext,
                "nonce": val_nonce,
                "key_suffix": suffix,
                "updated_by": updated_by,
                "updated_at": now,
            },
        )
        await session.execute(stmt)
        logger.info("tenant provider key saved: tenant=%s provider=%s", tenant_id, pid)
        return {"provider_id": pid, "wire": wire, "base_url": address, "key_suffix": suffix, "updated_at": now.isoformat()}

    async def record_probe(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        tenant_id: str,
        provider_id: str,
        status: str,
        latency_ms: int | None,
    ) -> None:
        pid = provider_id.strip().lower()
        now = datetime.now(timezone.utc)
        await session.execute(
            update(tenant_provider_credentials)  # writer-check: tenant_provider_credentials
            .where(
                tenant_provider_credentials.c.client_id == client_id,
                tenant_provider_credentials.c.tenant_id == tenant_id,
                tenant_provider_credentials.c.provider_id == pid,
            )
            .values(last_probe_status=status, last_probe_ms=latency_ms, last_probed_at=now, updated_at=now)
        )

    async def list_keys(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        tenant_id: str,
    ) -> list[dict[str, Any]]:
        """Return masked metadata only — NEVER raw keys, nonces, DEKs, or ciphertexts."""
        rows = (
            await session.execute(
                select(
                    tenant_provider_credentials.c.provider_id,
                    tenant_provider_credentials.c.wire,
                    tenant_provider_credentials.c.base_url,
                    tenant_provider_credentials.c.key_suffix,
                    tenant_provider_credentials.c.last_probe_status,
                    tenant_provider_credentials.c.last_probe_ms,
                    tenant_provider_credentials.c.last_probed_at,
                    tenant_provider_credentials.c.updated_at,
                    tenant_provider_credentials.c.key_version,
                    tenant_provider_credentials.c.dek_wrapped,
                ).where(
                    tenant_provider_credentials.c.client_id == client_id,
                    tenant_provider_credentials.c.tenant_id == tenant_id,
                )
            )
        ).mappings().all()
        return [
            {
                # False when the row was sealed under another key-encryption key (the operator replaced the KEK): the owner must enter
                # the key again. Only the data key is unwrapped here; the provider key itself is never opened to list it.
                "readable": self._dek_opens(client_id, tenant_id, r["provider_id"], int(r["key_version"]), bytes(r["dek_wrapped"])),
                "provider_id": r["provider_id"],
                "wire": r["wire"],
                "base_url": r["base_url"],
                "key_suffix": r["key_suffix"],
                "last_probe_status": r["last_probe_status"],
                "last_probe_ms": r["last_probe_ms"],
                "last_probed_at": r["last_probed_at"].isoformat() if r["last_probed_at"] else None,
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            }
            for r in rows
        ]

    def _dek_opens(self, client_id: str, tenant_id: str, provider_id: str, key_version: int, wrapped: bytes) -> bool:
        """Whether this store's KEK unwraps a row's data key (its AAD binding included). Nothing is logged or returned but the answer."""
        if len(wrapped) <= NONCE_BYTES:
            return False
        try:
            ChaCha20Poly1305(self._kek).decrypt(wrapped[:NONCE_BYTES], wrapped[NONCE_BYTES:],
                                                _dek_aad(client_id, tenant_id, provider_id, key_version))
        except Exception:  # noqa: BLE001 - an unopenable row is an answer here, never an error
            return False
        return True

    async def resolve_key(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        tenant_id: str,
        provider_id: str,
    ) -> tuple[Secret, str, str]:
        """Decrypt `(Secret, wire, base_url)` at call time, verifying both DEK and value AAD bindings."""
        pid = provider_id.strip().lower()
        row = (
            await session.execute(
                select(
                    tenant_provider_credentials.c.wire,
                    tenant_provider_credentials.c.base_url,
                    tenant_provider_credentials.c.key_version,
                    tenant_provider_credentials.c.dek_wrapped,
                    tenant_provider_credentials.c.ciphertext,
                    tenant_provider_credentials.c.nonce,
                ).where(
                    tenant_provider_credentials.c.client_id == client_id,
                    tenant_provider_credentials.c.tenant_id == tenant_id,
                    tenant_provider_credentials.c.provider_id == pid,
                )
            )
        ).mappings().first()
        if row is None:
            raise SecretUnavailable(pid, SecretErrorKind.NOT_CONFIGURED)

        wrapped = bytes(row["dek_wrapped"])
        if len(wrapped) <= NONCE_BYTES:
            raise SecretUnavailable(pid, SecretErrorKind.INTERNAL)
        dek_nonce, wrapped_ct = wrapped[:NONCE_BYTES], wrapped[NONCE_BYTES:]
        version = int(row["key_version"])
        address = str(row["base_url"] or "")
        try:
            dek = ChaCha20Poly1305(self._kek).decrypt(
                dek_nonce, wrapped_ct, _dek_aad(client_id, tenant_id, pid, version)
            )
            raw = ChaCha20Poly1305(dek).decrypt(
                bytes(row["nonce"]),
                bytes(row["ciphertext"]),
                _val_aad(client_id, tenant_id, pid, address, version),
            ).decode("utf-8")
        except Exception:  # noqa: BLE001 - never log key material or crypto internals
            logger.warning("tenant provider key failed AEAD open: tenant=%s provider=%s", tenant_id, pid)
            raise SecretUnavailable(pid, SecretErrorKind.INTERNAL) from None
        return Secret(raw), str(row["wire"]), address

    async def delete_key(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        tenant_id: str,
        provider_id: str,
    ) -> bool:
        pid = provider_id.strip().lower()
        res = await session.execute(
            delete(tenant_provider_credentials).where(  # writer-check: tenant_provider_credentials
                tenant_provider_credentials.c.client_id == client_id,
                tenant_provider_credentials.c.tenant_id == tenant_id,
                tenant_provider_credentials.c.provider_id == pid,
            )
        )
        return (res.rowcount or 0) > 0

    async def get_defaults(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        tenant_id: str,
    ) -> WorkspaceModelDefaults:
        row = (
            await session.execute(
                select(
                    workspace_model_defaults.c.billing_mode,
                    workspace_model_defaults.c.default_brain_model,
                    workspace_model_defaults.c.default_llm,
                    workspace_model_defaults.c.default_embedding,
                    workspace_model_defaults.c.default_reranker,
                    workspace_model_defaults.c.byok_overage_opt_in,
                ).where(
                    workspace_model_defaults.c.client_id == client_id,
                    workspace_model_defaults.c.tenant_id == tenant_id,
                )
            )
        ).mappings().first()
        if row is None:
            return WorkspaceModelDefaults()
        return WorkspaceModelDefaults(
            billing_mode=str(row["billing_mode"]),
            default_brain_model=str(row["default_brain_model"]),
            default_llm=str(row["default_llm"]),
            default_embedding=str(row["default_embedding"]),
            default_reranker=row["default_reranker"],
            byok_overage_opt_in=bool(row["byok_overage_opt_in"]),
            saved=True,
        )

    async def set_defaults(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        tenant_id: str,
        defaults: WorkspaceModelDefaults,
        updated_by: str,
    ) -> WorkspaceModelDefaults:
        if defaults.billing_mode not in ("managed", "byok", "local"):
            raise ValueError("billing_mode must be managed, byok, or local")
        now = datetime.now(timezone.utc)
        stmt = pg_insert(workspace_model_defaults).values(  # writer-check: workspace_model_defaults
            client_id=client_id,
            tenant_id=tenant_id,
            billing_mode=defaults.billing_mode,
            default_brain_model=defaults.default_brain_model,
            default_llm=defaults.default_llm,
            default_embedding=defaults.default_embedding,
            default_reranker=defaults.default_reranker,
            byok_overage_opt_in=defaults.byok_overage_opt_in,
            updated_by=updated_by,
            created_at=now,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["client_id", "tenant_id"],
            set_={
                "billing_mode": defaults.billing_mode,
                "default_brain_model": defaults.default_brain_model,
                "default_llm": defaults.default_llm,
                "default_embedding": defaults.default_embedding,
                "default_reranker": defaults.default_reranker,
                "byok_overage_opt_in": defaults.byok_overage_opt_in,
                "updated_by": updated_by,
                "updated_at": now,
            },
        )
        await session.execute(stmt)
        return replace(defaults, saved=True)
