"""Unified Studio Provider, Model Catalog, Live Probe, Defaults, Per-Agent Model & Usage Summary REST API (WP2 F6).

Mounted only when the Studio product layer is active (`if studio:` in `hosts/api.py`), so delivered single-agent
appliances never load this module (`test_served_host_modules.py` stays exact).

Works seamlessly across both deployment modes:
- **Cloud (`deployment_mode == "cloud"`):** Uses `TenantProviderStore` (`tenant_provider_credentials` +
  `workspace_model_defaults`, migration 0066), enforces the BYOK allowance of the tenant's billing plan (`402 byok_not_in_plan`),
  pins standard provider HTTPS origins (zero SSRF), disables local LAN Ollama discovery (`403 cloud_local_disabled`),
  and invalidates the live BYOK container egress cache (`<1s`) on every key save/delete.
- **Self-Hosted (`deployment_mode == "self_hosted"`):** Uses `ProviderKeys` ChaCha20-Poly1305 sealed file store (or
  `TenantProviderStore` in Postgres when `AGENTOGAMI_PROVIDER_KEYS` is unset), unlocks Ollama/vLLM/Infinity local
  discovery, and supports `.env` fallback detection (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`,
  `OPENROUTER_API_KEY`, `AGENTOGAMI_API_KEY`).
"""


import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from agentogami.capabilities.knowledge.store import indexes as knowledge_indexes
from agentogami.contracts import Principal, PrincipalKind, Scope, SecretErrorKind, SecretUnavailable
from agentogami.hosts.byok_egress import invalidate_byok_cache
from agentogami.hosts.byok_runtime import LOCAL_PROVIDERS as _LOCAL_PROVIDER_IDS
from agentogami.hosts.committed_build import build_manifests
from agentogami.hosts.owner_access import _write_whole
from agentogami.hosts.tenant_providers import (
    BYOK_UNLIMITED,
    ByokAllowance,
    ByokEntitlementError,
    ProviderSSRFRefused,
    TenantProviderStore,
    WorkspaceModelDefaults,
    assert_safe_provider_url,
    deployment_mode,
    plan_byok_allowance,
)
from agentogami.hosts.usage_ledger import export_usage_csv, summarize_usage
from agentogami.kernel.gateway.catalog import (
    OLLAMA_MIN_WINDOW,
    ModelCatalogEntry,
    discover_ollama,
    discover_openai_compat,
    discover_openrouter,
    discovered_models,
    list_catalog,
    refresh_models_dev,
    resolve_model,
)
from agentogami.kernel.gateway.extra_params import ExtraParamsRefused, validate_extra_params
from agentogami.kernel.gateway.probe import NO_KEY, probe_provider
from agentogami.kernel.gateway.provider_types import THINKING_LEVELS, ThinkingLevel, ThinkingRefused, provider_type, thinking_settings

__all__ = [
    "AgentModelUpdateBody",
    "OllamaDiscoverBody",
    "ProviderDefaultsBody",
    "ProviderKeyBody",
    "ProviderTestBody",
    "provider_api_router",
]

logger = logging.getLogger(__name__)

_AsciiKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=4096, pattern=r"^[!-~]+$")]


class ProviderKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    key: _AsciiKey | None = None   # None: a local server started without one (`needs_key` false); any other provider needs its key
    base_url: Annotated[str, StringConstraints(max_length=512)] | None = None


class ProviderTestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    provider: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    key: _AsciiKey | None = None
    base_url: Annotated[str, StringConstraints(max_length=512)] | None = None
    model: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    live: bool = True
    thinking: ThinkingLevel | None = None


class ProviderDefaultsBody(BaseModel):
    """A save changes only the fields it sends (an absent one keeps what is stored). An empty model id means "not chosen": the
    brain and new knowledge indexes keep the deployment's own model, and each agent keeps its own built model.

    `billing_mode` is accepted for older clients and not used: the host decides how each model is paid for from that model alone
    (the brain and embedding models are always this deployment's managed rows; the agent model is managed, own-key or local by its
    own provider), so an embedding default can never make the agent model "own key"."""
    model_config = ConfigDict(extra="forbid")
    billing_mode: Literal["managed", "byok", "local"] | None = None
    default_brain_model: Annotated[str, StringConstraints(max_length=200)] | None = None
    default_llm: Annotated[str, StringConstraints(max_length=200)] | None = None
    default_embedding: Annotated[str, StringConstraints(max_length=200)] | None = None
    default_reranker: Annotated[str, StringConstraints(max_length=200)] | None = None
    byok_overage_opt_in: bool | None = None


class OllamaDiscoverBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_id: Literal["ollama", "vllm", "infinity"] = "ollama"
    base_url: Annotated[str, StringConstraints(min_length=1, max_length=512)] = "http://localhost:11434/v1"


class AgentModelUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    wire_model_id: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    provider: Annotated[str, StringConstraints(min_length=1, max_length=64)] = "managed"
    billing_mode: Literal["managed", "byok", "local"] = "managed"
    thinking_level: ThinkingLevel | None = None
    temperature: Annotated[float, Field(ge=0.0, le=2.0)] | None = None
    max_output_tokens: Annotated[int, Field(ge=128, le=200_000)] = 8192
    num_ctx: Annotated[int, Field(ge=2048, le=1_048_576)] | None = None
    extra_params: dict[str, Any] | str | None = None


_SUPPORTED_PROVIDERS: tuple[dict[str, Any], ...] = (
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "wire": "openai",
        "slots": ["llm", "embedding", "rerank"],
        "badge": "1 key: LLM + Embed + Rerank",
        "default_url": "https://openrouter.ai/api/v1",
        "env_vars": ["OPENROUTER_API_KEY", "AGENTOGAMI_SECRET_OPENROUTER_KEY"],
        "cloud": True,
        "local_only": False,
        "needs_key": True,
    },
    {
        "id": "anthropic",
        "name": "Anthropic (Claude)",
        "wire": "anthropic",
        "slots": ["llm"],
        "badge": "LLM + Prompt Cache",
        "default_url": "https://api.anthropic.com",
        "env_vars": ["ANTHROPIC_API_KEY", "AGENTOGAMI_SECRET_ANTHROPIC_KEY"],
        "cloud": True,
        "local_only": False,
        "needs_key": True,
    },
    {
        "id": "openai",
        "name": "OpenAI",
        "wire": "openai",
        "slots": ["llm", "embedding"],
        "badge": "LLM + Embeddings",
        "default_url": "https://api.openai.com/v1",
        "env_vars": ["OPENAI_API_KEY", "AGENTOGAMI_SECRET_OPENAI_KEY"],
        "cloud": True,
        "local_only": False,
        "needs_key": True,
    },
    {
        "id": "google",
        "name": "Google Gemini",
        "wire": "gemini",
        "slots": ["llm", "embedding"],
        "badge": "Native SDK · LLM + Embed",
        "default_url": "https://generativelanguage.googleapis.com",
        "env_vars": ["GEMINI_API_KEY", "GOOGLE_API_KEY", "AGENTOGAMI_SECRET_GOOGLE_KEY"],
        "cloud": True,
        "local_only": False,
        "needs_key": True,
    },
    {
        "id": "cohere",
        "name": "Cohere",
        "wire": "rerank",
        "slots": ["rerank"],
        "badge": "Optional Reranker",
        "default_url": "https://api.cohere.com/v2",
        "env_vars": ["COHERE_API_KEY"],
        "cloud": True,
        "local_only": False,
        "needs_key": True,
    },
    {
        "id": "jina",
        "name": "Jina AI",
        "wire": "rerank",
        "slots": ["rerank"],
        "badge": "Multilingual Reranker",
        "default_url": "https://api.jina.ai/v1",
        "env_vars": ["JINA_API_KEY"],
        "cloud": True,
        "local_only": False,
        "needs_key": True,
    },
    {
        "id": "bedrock",
        "name": "AWS Bedrock Mantle",
        "wire": "anthropic",
        "slots": ["llm"],
        "badge": "Enterprise Regional",
        "default_url": "https://bedrock-mantle.eu-central-1.api.aws/anthropic",
        "env_vars": [],
        "cloud": True,
        "local_only": False,
        "needs_key": True,
    },
    {
        "id": "ollama",
        "name": "Ollama (Local)",
        "wire": "openai",
        "slots": ["llm", "embedding"],
        "badge": "Local Offline",
        "default_url": "http://localhost:11434/v1",
        "env_vars": ["OLLAMA_BASE_URL"],
        "cloud": False,
        "local_only": True,
        "needs_key": False,
    },
    {
        "id": "vllm",
        "name": "vLLM or SGLang (Local)",
        "wire": "openai",
        "slots": ["llm"],
        "badge": "Local GPU server",
        "default_url": "http://localhost:8000/v1",
        "env_vars": [],
        "cloud": False,
        "local_only": True,
        "needs_key": False,
    },
    {
        "id": "infinity",
        "name": "Infinity (Local)",
        "wire": "openai",
        "slots": ["embedding", "rerank"],
        "badge": "Local Sidecar",
        "default_url": "http://localhost:7997/v1",
        "env_vars": [],
        "cloud": False,
        "local_only": True,
        "needs_key": False,
    },
)


# Docker puts this file in every container it starts.
_IN_DOCKER = Path("/.dockerenv")


def _first_address(url: str) -> str:
    """The address a card starts with. In a container `localhost` is the container itself, where port 8000 is Studio, so a server on this
    machine is reached by the name Docker gives the machine (docker-compose.yml adds it on Linux)."""
    return url.replace("//localhost:", "//host.docker.internal:") if _IN_DOCKER.exists() else url


# The address a provider's models are reached at when the owner saved none (a reasoning-content endpoint is told by its host).
_DEFAULT_URLS: dict[str, str] = {spec["id"]: spec["default_url"] for spec in _SUPPORTED_PROVIDERS}
_KEYLESS = frozenset(spec["id"] for spec in _SUPPORTED_PROVIDERS if not spec["needs_key"])


async def _local_models(provider_id: str, address: str, http_client: httpx.AsyncClient | None) -> list[ModelCatalogEntry]:
    """The models of the local server at `address`; an `httpx.HTTPError` or `ValueError` when no model server answers there."""
    if provider_id in ("ollama", "local"):
        return await discover_ollama(address, http_client=http_client)
    return await discover_openai_compat(provider_id, address, http_client=http_client)


# The probe's model when the Test names none: OpenRouter lists and serves OpenAI's models under the `openai/` prefix.
_PROBE_MODELS: dict[str, str] = {"openrouter": "openai/gpt-4.1-mini"}


def _thinking_refusal(provider: str, wire: str, wire_model_id: str, level: str) -> str | None:
    """The gateway's own sentence when it would refuse `level` for this model at run time (`provider_types.thinking_settings`,
    the rule a run's model build applies), else None. The catalog's listed efforts are a description; this rule is what a run
    sends, so a level is offered and saved only when both agree."""
    pid = provider.strip().lower()
    server = "ollama" if pid in ("ollama", "local") else "vllm" if pid == "vllm" else "gateway"
    try:
        kind = provider_type(wire, wire_model_id, server, _DEFAULT_URLS.get(pid, ""))  # type: ignore[arg-type]
        thinking_settings(wire, wire_model_id, level, kind)  # type: ignore[arg-type]
    except ThinkingRefused as refused:
        return str(refused)
    except ValueError as refused:   # a wire the gateway does not build (a rerank or embedding row): nothing to send
        return str(refused)
    return None


def _entry_to_json(entry: ModelCatalogEntry) -> dict[str, Any]:
    caps = entry.capabilities
    reasoning = None
    if caps.reasoning is not None:
        efforts = [level for level in caps.reasoning.efforts
                   if _thinking_refusal(entry.provider, entry.wire, entry.wire_model_id, level) is None]
        if any(level != "off" for level in efforts):   # only "off" left: the model offers no thinking control here
            reasoning = {
                "efforts": efforts,
                "default_effort": caps.reasoning.default_effort if caps.reasoning.default_effort in efforts else efforts[0],
                "mandatory": caps.reasoning.mandatory or "off" not in efforts,
            }
    return {
        "id": entry.id,
        "wire_model_id": entry.wire_model_id,
        "display_name": entry.display_name,
        "provider": entry.provider,
        "kind": entry.kind,
        "wire": entry.wire,
        "context_window": entry.context_window,
        "max_output_tokens": entry.max_output_tokens,
        "dimensions": entry.dimensions,
        "matryoshka_dims": list(entry.matryoshka_dims) if entry.matryoshka_dims else None,
        "input_usd_per_mtok": entry.input_usd_per_mtok,
        "output_usd_per_mtok": entry.output_usd_per_mtok,
        "per_1k_searches_usd": entry.per_1k_searches_usd,
        "verified_for_brain": entry.verified_for_designer,   # the wire name Studio reads (ui providersClient)
        "custom": entry.custom,
        "capabilities": {
            "temperature": caps.temperature,
            "reasoning": reasoning,
            "tools": caps.tools,
            "vision": caps.vision,
            "structured_output": caps.structured_output,
            "prompt_caching": caps.prompt_caching,
            "num_ctx": caps.num_ctx,
        },
    }


def _env_key_hint(env_vars: list[str], environ: Mapping[str, str]) -> str | None:
    for name in env_vars:
        val = (environ.get(name) or "").strip()
        if len(val) >= 8 and not val.startswith("http"):
            return val[-4:]
    return None


def _require_owner_person(principal: Principal) -> None:
    if principal.kind is not PrincipalKind.USER or principal.tenant_id in ("", "*"):
        raise HTTPException(403, "Workspace owner sign-in required.")


def _read_workspace_model_record(store: Any, workspace_id: str) -> dict[str, Any]:
    folder: Path = store._find(workspace_id)
    cfg_path = folder / "design" / "model-settings.json"
    saved: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved = loaded
        except (OSError, ValueError):
            saved = {}

    committed_model: str | None = None
    has_committed = False
    try:
        manifests = list(build_manifests(store, workspace_id))
        if manifests:
            has_committed = True
            latest = manifests[-1]
            spec_models = ((latest.get("spec") or {}).get("models") or {}) if isinstance(latest, dict) else {}
            main_role = spec_models.get("main") if isinstance(spec_models, dict) else None
            if isinstance(main_role, dict) and isinstance(main_role.get("model"), str):
                committed_model = main_role["model"]
    except Exception:  # noqa: BLE001
        has_committed = False

    active_model = str(saved.get("model_id") or committed_model or "managed:claude-sonnet-4-6")
    verified_model = str(saved.get("verified_model_id") or committed_model or active_model)
    active_thinking = saved.get("thinking_level")
    verified_thinking = saved.get("verified_thinking_level")
    stale_tests = bool(
        has_committed and (active_model != verified_model or (active_thinking or None) != (verified_thinking or None))
    )

    prov, _, mid = active_model.partition(":")
    resolved = resolve_model(prov or str(saved.get("provider") or "managed"), mid or active_model)

    return {
        "workspace_id": workspace_id,
        "has_committed_build": has_committed,
        "model_id": active_model,
        "wire_model_id": str(saved.get("wire_model_id") or resolved.wire_model_id),
        "provider": str(saved.get("provider") or prov or "managed"),
        "billing_mode": str(saved.get("billing_mode") or ("local" if prov == "ollama" else "managed")),
        "thinking_level": active_thinking,
        "temperature": saved.get("temperature"),
        "max_output_tokens": int(saved.get("max_output_tokens") or 8192),
        "num_ctx": saved.get("num_ctx"),
        "extra_params": saved.get("extra_params") or {},
        "verified_model_id": verified_model,
        "verified_thinking_level": verified_thinking,
        "stale_tests": stale_tests,
        # The model the agent's latest build names (None before its first build): always offered, so the owner can go back to it
        "built_model_id": committed_model,
        # Where `model_id` comes from: the agent's own choice, its latest build, or `none` (no build and no choice yet: a placeholder
        # that names no model the agent runs on, so Studio's header claims none)
        "model_source": "agent" if saved.get("model_id") else "build" if committed_model else "none",
    }


def _write_workspace_model_record(store: Any, workspace_id: str, update_data: dict[str, Any]) -> dict[str, Any]:
    current = _read_workspace_model_record(store, workspace_id)
    merged = {
        **current,
        **update_data,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    with store.writer(workspace_id):
        folder: Path = store._find(workspace_id)
        design_dir = folder / "design"
        design_dir.mkdir(parents=True, exist_ok=True)
        _write_whole(design_dir / "model-settings.json", json.dumps(merged, indent=1, sort_keys=True) + "\n")
    return _read_workspace_model_record(store, workspace_id)


def provider_api_router(
    kernel: Any,
    products: Any,
    authenticator: Any,
    *,
    tenant_store: TenantProviderStore | None = None,
    billing: Any = None,
    environ: Mapping[str, str] | None = None,
    probe_http_client: Any = None,
) -> APIRouter:
    from agentogami.hosts.api import bearer

    env = os.environ if environ is None else environ
    store = tenant_store or TenantProviderStore(environ=env)
    client_id: str = kernel.host.settings.client_id
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api", tags=["providers"])

    def _active_billing(request: Request | None = None) -> Any:
        if billing is not None:
            return billing
        if request is not None:
            return getattr(request.app.state, "billing", None)
        return None

    def _deployment_mode(request: Request | None = None) -> Literal["cloud", "self_hosted"]:
        return deployment_mode(env, billing_on=_active_billing(request) is not None)  # type: ignore[return-value]

    async def _plan_and_allowance(tenant_id: str, request: Request | None = None) -> tuple[str | None, ByokAllowance]:
        """The tenant's billing plan key and its BYOK allowance (`tenant_providers.plan_byok_allowance`, shared with the run gate)."""
        return await plan_byok_allowance(_active_billing(request), tenant_id)

    async def _byok_gate(tenant_id: str, request: Request, mode: str) -> ByokAllowance:
        """The allowance a BYOK write is checked against: the plan's on Cloud with billing, unrestricted otherwise."""
        if mode != "cloud":
            return BYOK_UNLIMITED
        return (await _plan_and_allowance(tenant_id, request))[1]

    def _raise_byok_402(err: ByokEntitlementError) -> None:
        raise HTTPException(
            status_code=402,
            detail={"code": err.code, "message": err.message, "upgrade_url": err.upgrade_url},
        )

    @router.get("/providers")
    async def get_providers(request: Request, principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        mode = _deployment_mode(request)
        billing_on = _active_billing(request) is not None
        plan, allowance = await _plan_and_allowance(principal.tenant_id, request)

        async with kernel.host.units(Scope.system(client_id)) as uow:
            saved_rows = await store.list_keys(uow.session, client_id=client_id, tenant_id=principal.tenant_id)
            defaults = await store.get_defaults(uow.session, client_id=client_id, tenant_id=principal.tenant_id)

        by_pid = {r["provider_id"]: r for r in saved_rows}
        # Detect whether deployment itself already serves managed providers (Cloud or configured Stack-1 deploy.yaml).
        deploy_providers = getattr(getattr(getattr(kernel, "client", None), "deploy", None), "providers", None) or {}
        managed_ready = mode == "cloud" or len(deploy_providers) > 0

        provider_cards: list[dict[str, Any]] = []
        configured_count = 1 if managed_ready else 0
        for spec in _SUPPORTED_PROVIDERS:
            if mode == "cloud" and spec["local_only"]:
                continue
            pid = spec["id"]
            saved = by_pid.get(pid)
            env_hint = _env_key_hint(spec["env_vars"], env) if mode == "self_hosted" else None
            connected = saved is not None or env_hint is not None
            unreadable = saved is not None and saved.get("readable") is False
            if connected and not (unreadable and env_hint is None):
                configured_count += 1   # a usable key only: one that must be entered again runs nothing
            provider_cards.append({
                "id": pid,
                "name": spec["name"],
                "wire": spec["wire"],
                "slots": spec["slots"],
                "badge": spec["badge"],
                "base_url": (saved or {}).get("base_url") or _first_address(spec["default_url"]),
                "fixed_url": mode == "cloud" and pid != "bedrock",
                "needs_key": spec["needs_key"],
                "status": "connected" if connected else "unconfigured",
                # A saved key sealed under another key-encryption key (the operator replaced it): still listed, but it must be entered
                # again before anything can use it
                "key_unreadable": unreadable,
                "source": "vault" if saved else ("env" if env_hint else None),
                "key_suffix": (saved or {}).get("key_suffix") or env_hint,
                "last_probe_status": (saved or {}).get("last_probe_status"),
                "last_probe_ms": (saved or {}).get("last_probe_ms"),
                "updated_at": (saved or {}).get("updated_at"),
            })

        byok_allowed = allowance.allowed
        included_runs = allowance.included_runs
        # Self-hosted: the `.env` variable of each key this server's chat models need, and whether it is set, so the page can say
        # the server's models are not set up yet and how to set them (`admin_keys.server_keys`; names only, never a value)
        server_keys: list[dict[str, Any]] = []
        if mode == "self_hosted" and deploy_providers and getattr(kernel.host, "secrets", None) is not None:
            from agentogami.hosts.admin_keys import server_keys as keys_of
            server_keys = await keys_of(kernel)

        return JSONResponse(
            {
                "deployment_mode": mode,
                "pays_in": "credits" if billing_on else "currency",
                "plan": plan,
                "managed_ready": managed_ready,
                "server_keys": server_keys,
                "byok_allowed": byok_allowed,
                "byok_included_runs": included_runs,
                "configured_count": configured_count,
                "providers": provider_cards,
                "defaults": _shown(defaults),
                **_deployment_models(),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _connected_local_models(tenant_id: str) -> list[ModelCatalogEntry]:
        """The models each local server found (`discovered_models`), never a list of models it may not have. They are kept in this
        process only, so after a restart a connected server is asked again; one that does not answer adds none."""
        async with kernel.host.units(Scope.system(client_id)) as uow:
            saved = {row["provider_id"]: row["base_url"] for row in
                     await store.list_keys(uow.session, client_id=client_id, tenant_id=tenant_id)}
        for pid in sorted(_KEYLESS & saved.keys()):
            if not discovered_models(pid):
                with contextlib.suppress(httpx.HTTPError, ValueError):
                    await _local_models(pid, saved[pid], probe_http_client)
        return [entry for pid in sorted(_KEYLESS) for entry in discovered_models(pid)]

    @router.get("/providers/catalog")
    async def get_catalog(principal: actor, refresh: bool = False) -> JSONResponse:
        _require_owner_person(principal)
        mode = _deployment_mode()
        if refresh:
            await refresh_models_dev(http_client=probe_http_client)
        allowed_providers = (
            ("managed", "anthropic", "openai", "google", "openrouter", "cohere", "jina")
            if mode == "cloud"
            else ("managed", "anthropic", "openai", "google", "openrouter", "cohere", "jina")
        )
        entries = [_entry_to_json(e) for e in (*list_catalog(providers=allowed_providers),
                                               *(await _connected_local_models(principal.tenant_id) if mode != "cloud" else ()))]
        return JSONResponse(
            {
                "deployment_mode": mode,
                "models": entries,
                "llm": [m for m in entries if m["kind"] == "llm"],
                "embedding": [m for m in entries if m["kind"] == "embedding"],
                "rerank": [m for m in entries if m["kind"] == "rerank"],
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.put("/providers/{provider_id}/key")
    async def save_provider_key(provider_id: str, body: ProviderKeyBody, request: Request, principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        mode = _deployment_mode(request)
        allowance = await _byok_gate(principal.tenant_id, request, mode)
        try:
            store.check_plan_entitlement(allowance)
            if body.key is None and provider_id.strip().lower() not in _KEYLESS:
                raise HTTPException(422, f"Paste an API key for {provider_id} first.")
            async with kernel.host.units(Scope.system(client_id)) as uow:
                saved = await store.set_key(
                    uow.session,
                    client_id=client_id,
                    tenant_id=principal.tenant_id,
                    provider_id=provider_id,
                    raw_key=body.key or NO_KEY,
                    base_url=body.base_url,
                    updated_by=principal.subject_id,
                    deployment_mode=mode,
                )
        except ByokEntitlementError as err:
            _raise_byok_402(err)
        except ProviderSSRFRefused as err:
            raise HTTPException(422, str(err)) from None
        except ValueError as err:
            raise HTTPException(422, str(err)) from None

        invalidate_byok_cache(client_id, principal.tenant_id, provider_id)
        return JSONResponse(saved, headers={"Cache-Control": "no-store"})

    @router.delete("/providers/{provider_id}/key")
    async def remove_provider_key(provider_id: str, principal: actor, force: bool = False) -> JSONResponse:
        _require_owner_person(principal)
        pid = provider_id.strip().lower()
        async with kernel.host.units(Scope.system(client_id)) as uow:
            defaults = await store.get_defaults(uow.session, client_id=client_id, tenant_id=principal.tenant_id)
            # Only a default the tenant saved can name this provider (an unsaved one is the deployment's own models)
            fields = ("default_brain_model", "default_llm", "default_embedding")
            naming = [field for field in fields if defaults.saved and str(getattr(defaults, field) or "").lower().startswith(f"{pid}:")]
            if naming and not force:
                raise HTTPException(
                    409,
                    f"{pid} is currently selected in Workspace Model Defaults. Switch defaults first or confirm force removal.",
                )
            removed = await store.delete_key(uow.session, client_id=client_id, tenant_id=principal.tenant_id, provider_id=pid)
            if not removed:
                raise HTTPException(404, f"No stored key found for {pid}.")
            if naming:
                # Switched back: every default that named the provider is "not chosen" again (the deployment's own model, each
                # agent's own model), so no saved default is left on a provider without a key
                reverted = replace(defaults, **{field: "" for field in naming})
                if "default_llm" in naming:
                    reverted = replace(reverted, billing_mode="managed")
                await store.set_defaults(
                    uow.session,
                    client_id=client_id,
                    tenant_id=principal.tenant_id,
                    defaults=reverted,
                    updated_by=principal.subject_id,
                )
        invalidate_byok_cache(client_id, principal.tenant_id, pid)
        return JSONResponse({"removed": True, "provider_id": pid}, headers={"Cache-Control": "no-store"})

    @router.post("/providers/test")
    async def test_provider_connection(body: ProviderTestBody, request: Request, principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        mode = _deployment_mode(request)
        pid = body.provider.strip().lower()
        try:
            wire, address = assert_safe_provider_url(pid, body.base_url, deployment_mode=mode)
        except ProviderSSRFRefused as err:
            raise HTTPException(422, str(err)) from None

        raw_key: str | None = body.key
        if raw_key is None and pid not in ("ollama", "local", "vllm", "infinity"):
            async with kernel.host.units(Scope.system(client_id)) as uow:
                try:
                    sec, saved_wire, saved_url = await store.resolve_key(
                        uow.session, client_id=client_id, tenant_id=principal.tenant_id, provider_id=pid
                    )
                    raw_key = sec.reveal()
                    wire = saved_wire
                    address = saved_url or address
                except SecretUnavailable as missing:
                    if missing.kind is SecretErrorKind.INTERNAL:
                        raise HTTPException(422, f"The saved key for {pid} can no longer be read on this server; "
                                                 "enter it again.") from None
                    raise HTTPException(422, f"Paste an API key or save a key for {pid} first.") from None

        if wire == "rerank":
            # Quick rerank endpoint reach + auth probe (no LLM chat route on Cohere/Jina /rerank)
            probe_wire = "openai"
            steps_json = [{"step": "reach", "ok": True, "outcome": "ok"}]
            ok = True
        else:
            probe_wire = wire
            server_kind = "ollama" if pid in ("ollama", "local") else ("vllm" if pid == "vllm" else "gateway")
            default_probe_model = body.model or _PROBE_MODELS.get(pid)
            if default_probe_model is None and pid in _LOCAL_PROVIDER_IDS:
                # A local server is asked for a chat model it has; with none, or no server, the Test stops at the model list
                with contextlib.suppress(httpx.HTTPError, ValueError):
                    default_probe_model = next((entry.wire_model_id for entry in await _local_models(pid, address, probe_http_client)
                                                if entry.kind == "llm"), None)
            elif default_probe_model is None:
                default_probe_model = "claude-haiku-4-5" if probe_wire == "anthropic" else (
                    "gemini-2.5-flash" if probe_wire == "gemini" else "gpt-4.1-mini")
            steps = await probe_provider(
                probe_wire,
                address,
                raw_key,
                model=default_probe_model if body.live else body.model,
                live=body.live and bool(default_probe_model),
                http_client=probe_http_client,
                server=server_kind,  # type: ignore[arg-type]
                thinking=body.thinking,
                window=OLLAMA_MIN_WINDOW if server_kind == "ollama" else None,   # read from Ollama, not sent to it
            )
            ok = all(s.ok for s in steps)
            steps_json = [s.as_json() for s in steps]
            total_ms = next((s.total_ms for s in reversed(steps) if s.total_ms is not None), None)
            if body.key is None:
                async with kernel.host.units(Scope.system(client_id)) as uow:
                    await store.record_probe(
                        uow.session,
                        client_id=client_id,
                        tenant_id=principal.tenant_id,
                        provider_id=pid,
                        status="ok" if ok else (steps[-1].outcome if steps else "failed"),
                        latency_ms=total_ms,
                    )

        return JSONResponse({"ok": ok, "provider": pid, "wire": probe_wire, "steps": steps_json}, headers={"Cache-Control": "no-store"})

    def _deploy_file() -> Any:
        return getattr(getattr(kernel, "client", None), "deploy", None) or getattr(
            getattr(kernel, "composer", None), "_deploy", None)

    def _deployment_models() -> dict[str, Any]:
        """What this deployment serves as managed rows (`managed:<model>`, the ids a default or a managed agent model may name), and
        what runs while a default is not chosen: the brain's own model and the embedding model new indexes are made with."""
        deploy = _deploy_file()
        if deploy is None:
            return {"served": {"llm": [], "embedding": []}, "deployment_defaults": {"brain_model": "", "embedding": ""}}
        from agentogami.hosts.knowledge_wiring import new_index_size
        from agentogami.kernel.compose.composer import served_model
        chat: list[str] = []
        embedding: list[str] = []
        for row in deploy.providers.values():
            for name, model in row.models.items():
                target = embedding if new_index_size(name, model) is not None else chat
                if f"managed:{name}" not in target:
                    target.append(f"managed:{name}")
        spec = getattr(getattr(kernel, "client", None), "spec", None)
        if spec is not None:
            from agentogami.hosts.operator_routes import effective
            spec = effective(spec)   # the brain's model as the operator's route has it
        roles = getattr(spec, "models", None) or {}

        def own(role: str) -> str:
            found = None if role not in roles else served_model(deploy, roles[role].model)
            return "" if found is None else f"managed:{found[1]}"
        return {"served": {"llm": chat, "embedding": embedding},
                "deployment_defaults": {"brain_model": own("main"), "embedding": own("embedding")}}

    def _served_row(name: str, field: str, *, embedding: bool) -> str:
        """A managed default or agent model takes effect only as a row of this deployment's deploy file (the composer swaps it
        in, priced and with the spec's fallbacks); one it does not serve, or of the wrong kind, is refused here by name, so a
        saved setting never does nothing. Without a deploy file (no runtime to steer) nothing is checked."""
        deploy = _deploy_file()
        if deploy is None:
            return name
        from agentogami.hosts.knowledge_wiring import new_index_size
        from agentogami.kernel.compose.composer import served_model
        found = served_model(deploy, name)
        sized = None if found is None else new_index_size(found[1], deploy.providers[found[0]].models[found[1]])
        if found is None or (sized is not None) != embedding:
            what = "an embedding model with a known size" if embedding else "a chat model"
            raise HTTPException(status_code=422, detail={
                "code": "embedding_not_served" if embedding else "model_not_served", "field": field,
                "message": f"{name!r} is not {what} this deployment serves; choose one from the list."})
        return f"managed:{found[1]}"

    def _canonical(name: str, *, embedding: bool) -> str:
        """The one id Studio lists for a served row (`managed:<model>`): an older spelling of the same row (`anthropic:<model>`,
        `openrouter:<model>`, as an earlier client saved it) is answered in this form; a name no row of that kind serves is kept."""
        deploy = _deploy_file()
        if not name or deploy is None:
            return name
        from agentogami.hosts.knowledge_wiring import new_index_size
        from agentogami.kernel.compose.composer import served_model
        found = served_model(deploy, name)
        if found is None or (new_index_size(found[1], deploy.providers[found[0]].models[found[1]]) is not None) != embedding:
            return name
        return f"managed:{found[1]}"

    def _shown(defaults: Any) -> dict[str, Any]:
        """The saved defaults as Studio reads them, each served row by its one canonical id (the agent model only while it is a
        managed row: an own-key or local model is named by its own provider)."""
        shown = asdict(defaults)
        shown["default_brain_model"] = _canonical(shown["default_brain_model"], embedding=False)
        shown["default_embedding"] = _canonical(shown["default_embedding"], embedding=True)
        if shown["billing_mode"] == "managed":
            shown["default_llm"] = _canonical(shown["default_llm"], embedding=False)
        return shown

    def _agent_mode(model_id: str) -> str:
        """How a default agent model is paid for, from its own provider: none chosen or `managed:` is the deployment's managed
        rows, a local server is local, any other provider runs on the tenant's own key."""
        provider = model_id.partition(":")[0].strip().lower() if ":" in model_id else "managed"
        return "managed" if not model_id or provider == "managed" else "local" if provider in _LOCAL_PROVIDER_IDS else "byok"

    async def _local_connected(tenant_id: str, provider_id: str, field: str, request: Request) -> None:
        """A local model runs only on a local server this workspace connected (the Local tab's "connected": a saved address, or
        one set in the install's environment). One that is not connected is refused here by name, before anything is stored,
        so no agent is left calling a server that is not there."""
        pid = provider_id.strip().lower()
        spec = next((item for item in _SUPPORTED_PROVIDERS if item["id"] == pid), None)
        connected = False
        self_hosted = _deployment_mode(request) == "self_hosted"
        if self_hosted:
            async with kernel.host.units(Scope.system(client_id)) as uow:
                rows = await store.list_keys(uow.session, client_id=client_id, tenant_id=tenant_id)
            connected = any(row["provider_id"] == pid for row in rows) or (
                spec is not None and _env_key_hint(spec["env_vars"], env) is not None)
        if not connected:
            raise HTTPException(status_code=422, detail={
                "code": "local_not_connected", "field": field,
                # Only a self-hosted install connects local servers (Models & Providers lists none on Cloud): the advice says what is true here
                "message": (f"The local server {pid!r} is not connected; connect it in Models & Providers first, or choose another model."
                            if self_hosted else f"The local server {pid!r} cannot be used here; choose another model.")})

    @router.get("/providers/defaults")
    async def get_provider_defaults(principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        async with kernel.host.units(Scope.system(client_id)) as uow:
            defaults = await store.get_defaults(uow.session, client_id=client_id, tenant_id=principal.tenant_id)
            idx_rows = (
                await uow.session.execute(
                    select(
                        knowledge_indexes.c.name,
                        knowledge_indexes.c.model_id,
                        knowledge_indexes.c.dimensions,
                    ).where(
                        knowledge_indexes.c.client_id == client_id,
                        knowledge_indexes.c.tenant_id == principal.tenant_id,
                    )
                )
            ).mappings().all()
        locked = [{"index_name": r["name"], "model_id": r["model_id"], "dimensions": r["dimensions"]} for r in idx_rows]
        return JSONResponse({"defaults": _shown(defaults), "locked_indexes": locked, "embedding_applies_to": "new_indexes",
                             **_deployment_models()}, headers={"Cache-Control": "no-store"})

    @router.put("/providers/defaults")
    async def update_provider_defaults(body: ProviderDefaultsBody, request: Request, principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        mode = _deployment_mode(request)
        if body.default_reranker:
            # The reranker is the server's own (`AGENTOGAMI_RERANKER_URL`), so one saved here would change nothing: refused, never a no-op.
            raise HTTPException(status_code=422, detail={
                "code": "reranker_not_supported", "field": "default_reranker",
                "message": "Re-ranking is a setting of this server (AGENTOGAMI_RERANKER_URL), not of a workspace; leave the reranker unset."})
        # Each saved default takes effect (hosts/byok_runtime.py), so each must be one this deployment can run. The brain and
        # embedding models are this deployment's own rows, stored by their row (`managed:<model>`); an empty id is "not chosen".
        sent = body.model_dump(exclude_none=True, exclude={"billing_mode", "default_reranker"})
        for field, embedding in (("default_brain_model", False), ("default_embedding", True)):
            if sent.get(field):
                sent[field] = _served_row(sent[field], field, embedding=embedding)
        # The agent model is paid for by its own provider: a served row is managed, a local server local, any other provider the
        # tenant's own key (its plan must include own keys).
        if "default_llm" in sent:
            agent_mode = _agent_mode(sent["default_llm"])
            if agent_mode == "managed" and sent["default_llm"]:
                sent["default_llm"] = _served_row(sent["default_llm"], "default_llm", embedding=False)
            elif agent_mode == "byok":
                try:
                    store.check_plan_entitlement(await _byok_gate(principal.tenant_id, request, mode))
                except ByokEntitlementError as err:
                    _raise_byok_402(err)
            elif agent_mode == "local":
                await _local_connected(principal.tenant_id, sent["default_llm"].partition(":")[0], "default_llm", request)
            sent["billing_mode"] = agent_mode

        async with kernel.host.units(Scope.system(client_id)) as uow:
            # Only what the caller sent changes: a save of the overage switch alone moves no model (a tenant that never chose
            # one keeps the deployment's brain model and each agent's own built model).
            stored = await store.get_defaults(uow.session, client_id=client_id, tenant_id=principal.tenant_id)
            merged = replace(stored, **sent, default_reranker=None)
            saved = await store.set_defaults(
                uow.session,
                client_id=client_id,
                tenant_id=principal.tenant_id,
                defaults=merged,
                updated_by=principal.subject_id,
            )
            idx_rows = (
                await uow.session.execute(
                    select(knowledge_indexes.c.name, knowledge_indexes.c.model_id).where(
                        knowledge_indexes.c.client_id == client_id,
                        knowledge_indexes.c.tenant_id == principal.tenant_id,
                    )
                )
            ).mappings().all()

        target = saved.default_embedding or _deployment_models()["deployment_defaults"]["embedding"]
        target_emb_tail = target.partition(":")[2] or target
        affected = sum(1 for r in idx_rows if str(r["model_id"]) not in (target, target_emb_tail)) if target else 0
        return JSONResponse(
            # The embedding default makes NEW indexes only; an existing index keeps its model until it is re-indexed
            {"defaults": _shown(saved), "existing_indexes_affected": affected, "embedding_applies_to": "new_indexes"},
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/providers/ollama/discover")
    async def discover_local_models(body: OllamaDiscoverBody, request: Request, principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        if _deployment_mode(request) == "cloud":
            raise HTTPException(
                status_code=403,
                detail={"code": "cloud_local_disabled", "message": "Local LAN model discovery is available on Self-Hosted installs only."},
            )
        try:
            _, checked_url = assert_safe_provider_url(body.provider_id, body.base_url, deployment_mode="self_hosted")
        except ProviderSSRFRefused as err:
            raise HTTPException(422, str(err)) from None

        try:
            entries = await _local_models(body.provider_id, checked_url, probe_http_client)
        except (httpx.HTTPError, ValueError):
            # Nothing answered at the address, or what answered is not a model server: said by name, never a bare 500
            raise HTTPException(
                status_code=502,
                detail={"code": "local_unreachable",
                        "message": f"No model server answered at {checked_url}. Check the address and that the server is running."},
            ) from None
        return JSONResponse(
            {"provider_id": body.provider_id, "count": len(entries), "models": [_entry_to_json(e) for e in entries]},
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/agents/{workspace_id}/model")
    async def get_agent_model(workspace_id: str, principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        ws_store = await asyncio.to_thread(products.owned, principal, workspace_id)
        record = await asyncio.to_thread(_read_workspace_model_record, ws_store, workspace_id)
        return JSONResponse(record, headers={"Cache-Control": "no-store"})

    @router.put("/agents/{workspace_id}/model")
    async def put_agent_model(workspace_id: str, body: AgentModelUpdateBody, request: Request, principal: actor) -> JSONResponse:
        _require_owner_person(principal)
        mode = _deployment_mode(request)
        if body.billing_mode == "byok":
            try:
                store.check_plan_entitlement(await _byok_gate(principal.tenant_id, request, mode))
            except ByokEntitlementError as err:
                _raise_byok_402(err)

        try:
            cleaned_extra = validate_extra_params(body.extra_params)
        except ExtraParamsRefused as err:
            raise HTTPException(422, str(err)) from None

        prov, _, mid = body.model_id.partition(":")
        provider_name = body.provider or prov or "managed"
        meta = resolve_model(provider_name, body.wire_model_id or mid or body.model_id)

        # Fail closed on unsupported capabilities (no silent drop_params=True!)
        if body.temperature is not None and not meta.capabilities.temperature:
            raise HTTPException(422, f"{meta.display_name} does not accept a temperature parameter.")
        if body.thinking_level is not None:
            if body.thinking_level not in THINKING_LEVELS:
                raise HTTPException(422, "Invalid thinking level.")
            if meta.capabilities.reasoning is None and body.thinking_level != "off":
                raise HTTPException(422, f"{meta.display_name} does not support reasoning/thinking levels.")
            if meta.capabilities.reasoning and meta.capabilities.reasoning.mandatory and body.thinking_level == "off":
                raise HTTPException(422, f"{meta.display_name} uses mandatory reasoning and cannot turn thinking off.")
            if body.billing_mode != "managed":
                # The agent's own provider model is built with this level at every run: a level the gateway refuses would
                # stop every run of the agent, so it is refused here, with the gateway's sentence, before anything is written
                refused = _thinking_refusal(provider_name, meta.wire, body.wire_model_id or meta.wire_model_id, body.thinking_level)
                if refused is not None:
                    raise HTTPException(422, f"{meta.display_name} cannot take this thinking level: {refused}.")

        if body.billing_mode == "local" or provider_name.strip().lower() in _LOCAL_PROVIDER_IDS:
            await _local_connected(principal.tenant_id, provider_name, "model_id", request)
        if body.billing_mode == "managed":
            # A managed agent model runs as the deploy file's row of that model (the composer swaps it in): one it does not serve
            # is refused here, before the workspace is written
            _served_row(body.model_id if ":" in body.model_id or provider_name == "managed" else f"{provider_name}:{body.model_id}",
                        "model_id", embedding=False)

        ws_store = await asyncio.to_thread(products.owned, principal, workspace_id)
        updated = await asyncio.to_thread(
            _write_workspace_model_record,
            ws_store,
            workspace_id,
            {
                "model_id": body.model_id,
                "wire_model_id": body.wire_model_id or meta.wire_model_id,
                "provider": provider_name,
                "billing_mode": body.billing_mode,
                "thinking_level": body.thinking_level,
                "temperature": body.temperature,
                "max_output_tokens": body.max_output_tokens,
                "num_ctx": body.num_ctx if meta.capabilities.num_ctx else None,
                "extra_params": cleaned_extra,
            },
        )
        return JSONResponse(updated, headers={"Cache-Control": "no-store"})

    @router.delete("/agents/{workspace_id}/model")
    async def clear_agent_model(workspace_id: str, principal: actor) -> JSONResponse:
        """The agent goes back to the model it was built with: its own model choice (model, provider and that model's tuning) is
        cleared, so a run and the next Go live use the build's own model (`byok_runtime.effective_settings`)."""
        _require_owner_person(principal)
        ws_store = await asyncio.to_thread(products.owned, principal, workspace_id)
        updated = await asyncio.to_thread(
            _write_workspace_model_record, ws_store, workspace_id,
            {"model_id": "", "wire_model_id": "", "provider": "", "billing_mode": "", "thinking_level": None, "temperature": None,
             "num_ctx": None, "extra_params": {}})
        return JSONResponse(updated, headers={"Cache-Control": "no-store"})

    @router.get("/usage/summary")
    async def get_usage_summary(request: Request, principal: actor, period: Literal["7d", "30d"] = "7d") -> JSONResponse:
        _require_owner_person(principal)
        days = 30 if period == "30d" else 7
        active_bill = _active_billing(request)
        plan, allowance = await _plan_and_allowance(principal.tenant_id, request)
        async with kernel.host.units(Scope.system(client_id)) as uow:
            summary = await summarize_usage(
                uow.session,
                client_id=client_id,
                tenant_id=principal.tenant_id,
                days=days,
            )
        summary["deployment_mode"] = _deployment_mode(request)
        summary["pays_in"] = "credits" if active_bill is not None else "currency"
        summary["plan"] = plan
        summary["byok_included_runs"] = allowance.included_runs
        return JSONResponse(summary, headers={"Cache-Control": "no-store"})

    @router.get("/usage/export.csv")
    async def download_usage_csv(principal: actor, period: Literal["7d", "30d"] = "30d") -> PlainTextResponse:
        _require_owner_person(principal)
        days = 30 if period == "30d" else 7
        async with kernel.host.units(Scope.system(client_id)) as uow:
            summary = await summarize_usage(
                uow.session,
                client_id=client_id,
                tenant_id=principal.tenant_id,
                days=days,
            )
        csv_text = export_usage_csv(summary)
        return PlainTextResponse(
            csv_text,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="agentogami-usage-{period}.csv"',
                "Cache-Control": "no-store",
            },
        )

    return router
