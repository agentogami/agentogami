"""What an owner's saved model settings mean when one of their agents runs (Models & Providers, the run-time side).

The settings routes (`provider_api.py`) store three things: each agent's own model settings (`design/model-settings.json` in its
workspace), the tenant's workspace defaults (`workspace_model_defaults`) and the tenant's own provider keys
(`tenant_provider_credentials`, sealed by `TenantProviderStore`). This module reads them back where they take effect:

- **The model chain** (`AgentModelChoices`, the composer's `_model_choice_for` hook). At every assembly of a workspace agent (its spec
  name is the workspace id), the agent's own settings win; without them the workspace defaults apply when they choose the tenant's own
  keys (`byok`) or a local server (`local`); otherwise the spec runs on its deploy file's rows as before. A `managed` choice only tunes
  the spec's own main model (thinking, temperature, extra parameters). A `byok` choice runs the main role on the tenant's key, resolved
  from the vault when the agent is assembled and again before every attempt (`ProviderModel.key_source`, so a rotated key needs no
  restart and a removed key stops the next attempt); a missing key is `ByokKeyUnavailable`, a refusal that names the provider and
  points to Models & Providers, and nothing is sent on a platform key instead. On Cloud the stored address is checked again against
  the fixed provider origins before it is used. The gateway stays the only place that talks to a provider.
- **The hosted-run allowance** (`ByokRunGate`). On Cloud with billing on, a run-starting call to a live customer agent that runs on
  the tenant's own key passes the public door (`agent_gateway.py`) only within the tenant's plan: the allowance comes from the plan's
  `features` in the billing config (`tenant_providers.plan_byok_allowance`, the same rule the settings routes use), the runs already
  hosted this month are read from `usage_daily_rollups` (`usage_ledger.monthly_byok_runs`), and `TenantProviderStore.check_run_cap`
  decides: within the included runs the call passes free; above them it passes only when the plan offers overage and the tenant opted
  in, and then its credits are charged once, under the idempotency key `byok-run:<workspace>:<request>` (a replay of the same
  `Idempotency-Key` is the same run: the billing library finds the key and charges nothing again, and the run is not counted again);
  otherwise it is refused with 402 `byok_run_limit_reached` (or `byok_not_in_plan`), nothing charged and nothing counted. Each run
  that passes is counted in the rollups (`run_count`, billing mode `byok`). A comped account is never refused (its runs are still
  counted); billing off, nothing is restricted or counted.
- **The usage rollups** (`usage_ledger.UsageRollups`) read the same settings to tell a zero-cost attempt on the tenant's own key
  or a local server from a managed one.
- **Go live** (`AgentModelChoices.serve_route`, read by `golive.py`): a served copy of an agent on the tenant's own key gets the
  provider, wire and model id in its serve request, never the key; the deployer routes its main model through the platform's egress
  proxy (`byok_egress.py`) with a per-agent token (`golive_deployer._byok_rows`).

No key value is logged or put in an error: errors name the provider only.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentogami.contracts import Scope, Secret, SecretErrorKind, SecretUnavailable, SpecRejected
from agentogami.hosts.tenant_providers import (
    ByokEntitlementError,
    ProviderSSRFRefused,
    TenantProviderStore,
    WorkspaceModelDefaults,
    assert_safe_provider_url,
)
from agentogami.kernel.compose.composer import ModelChoice, ModelSettingsRefused
from agentogami.kernel.gateway.build import ProviderModel
from agentogami.kernel.gateway.catalog import resolve_model
from agentogami.kernel.gateway.provider_types import THINKING_LEVELS

__all__ = [
    "LOCAL_PROVIDERS",
    "MODEL_SETTINGS_FILE",
    "SETTINGS_URL",
    "AgentModelChoices",
    "AgentModelSettings",
    "ByokKeyGone",
    "ByokKeyUnavailable",
    "ByokRunGate",
    "agent_billing_mode",
    "effective_settings",
    "read_model_settings",
    "workspace_model_choices",
]

logger = logging.getLogger(__name__)

MODEL_SETTINGS_FILE = ("design", "model-settings.json")   # where provider_api writes an agent's own settings
SETTINGS_URL = "/settings/models"                         # Studio's Models & Providers screen
LOCAL_PROVIDERS = frozenset({"ollama", "local", "vllm", "infinity"})
# A local server takes no key, but the SDK clients refuse an empty one; this placeholder is what Ollama's own OpenAI-compatible docs
# send. It is not a secret and is never sent anywhere but the local address.
LOCAL_PLACEHOLDER_KEY = "ollama"
# docs/REFERENCE-PARAMETERS.md "per-agent model settings default output limit": the settings routes' own default (provider_api.py)
DEFAULT_MAX_OUTPUT_TOKENS = 8192
_WORKSPACE = re.compile(r"^ws_[0-9a-f]{12}$")
_CHAT_WIRES = ("anthropic", "openai", "gemini")


class ByokKeyUnavailable(SpecRejected):
    """An agent set to run on the tenant's own key whose key is missing, no longer opens, or is not allowed here. A refusal of the run
    (a `SpecRejected`, which every door already answers), with a typed `code` and the settings screen to fix it; it names the provider,
    never a value. Nothing runs on a platform key instead."""

    code = "byok_key_unavailable"
    run_failure_reason = "byok_key_unavailable"   # the registry's code: the run's `run.failed` and a refused start name it
    settings_url = SETTINGS_URL

    def __init__(self, provider_id: str, reason: str = "is missing or no longer opens") -> None:
        self.provider_id = provider_id
        super().__init__({"refusals": [
            f"This agent runs on your own {provider_id} key, which {reason}. Add or fix it in Models & Providers ({SETTINGS_URL})."]})


class ByokKeyGone(SecretUnavailable):
    """The tenant's own key removed or no longer opening after the agent was assembled, found before an attempt (the gateway's
    `refresh`): nothing is admitted or sent. It names the provider only (`byok:<provider>`), and carries the registry's
    `byok_key_unavailable`, so the failed run says why as an assembly refusal does."""

    run_failure_reason = "byok_key_unavailable"


@dataclass(frozen=True)
class AgentModelSettings:
    """One agent's effective model settings: its own, or the workspace defaults'."""

    billing_mode: str
    provider_id: str
    model_id: str
    wire_model_id: str | None = None
    thinking: str | None = None
    temperature: float | None = None
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    num_ctx: int | None = None
    extra_params: Mapping[str, Any] | None = None


def read_model_settings(folder: Path) -> dict[str, Any] | None:
    """The agent's own saved settings (`<workspace>/design/model-settings.json`), or None when there are none or they do not read."""
    path = Path(folder).joinpath(*MODEL_SETTINGS_FILE)
    try:
        if not path.is_file():
            return None
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        logger.warning("model settings of %s do not read; the agent runs on its built model", Path(folder).name)
        return None
    return loaded if isinstance(loaded, dict) else None


def _split(model_id: str, provider: str | None) -> tuple[str, str]:
    prov, colon, tail = model_id.partition(":")
    if provider and provider != "managed":
        return provider.strip().lower(), (tail if colon and prov == provider else model_id)
    return (prov.strip().lower(), tail) if colon else ("managed", model_id)


def _int(value: Any, default: int | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def effective_settings(saved: Mapping[str, Any] | None, defaults: WorkspaceModelDefaults) -> AgentModelSettings | None:
    """The agent's own settings when it has them; else the workspace defaults' agent model when the tenant saved defaults (any mode:
    `managed` runs the deploy file's row of that model, `byok` and `local` the tenant's own); else None (the spec's own model,
    unchanged: an account that never saved defaults keeps every agent on the model it was built with)."""
    if saved:
        model_id = str(saved.get("model_id") or "")
        if not model_id:
            return None
        provider, tail = _split(model_id, str(saved.get("provider") or "") or None)
        mode = str(saved.get("billing_mode") or ("local" if provider in LOCAL_PROVIDERS else "managed"))
        thinking = saved.get("thinking_level")
        temperature = saved.get("temperature")
        extra = saved.get("extra_params")
        return AgentModelSettings(
            billing_mode=mode, provider_id=provider, model_id=tail,
            wire_model_id=str(saved["wire_model_id"]) if saved.get("wire_model_id") else None,
            thinking=thinking if thinking in THINKING_LEVELS else None,
            temperature=float(temperature) if isinstance(temperature, (int, float)) and not isinstance(temperature, bool) else None,
            max_output_tokens=_int(saved.get("max_output_tokens"), DEFAULT_MAX_OUTPUT_TOKENS) or DEFAULT_MAX_OUTPUT_TOKENS,
            num_ctx=_int(saved.get("num_ctx"), None),
            extra_params=extra if isinstance(extra, Mapping) and extra else None,
        )
    if not defaults.default_llm:
        return None
    provider, tail = _split(defaults.default_llm, None)
    # How the default agent model is paid for follows its own provider (a `managed:` row is managed, a local server local), never
    # the row's stored mode alone: a row an older client saved as `byok` for a managed model must not ask for an own key.
    mode = "managed" if provider == "managed" else "local" if provider in LOCAL_PROVIDERS else defaults.billing_mode
    if mode in ("byok", "local"):
        return AgentModelSettings(billing_mode=mode, provider_id=provider, model_id=tail)
    if defaults.saved and mode == "managed":
        return AgentModelSettings(billing_mode="managed", provider_id=provider, model_id=tail)
    return None


def agent_billing_mode(settings: AgentModelSettings | None) -> str:
    """`managed`, `byok` or `local` for an agent's effective settings (None: the spec's own deploy rows, which are managed)."""
    return "managed" if settings is None else settings.billing_mode


class AgentModelChoices:
    """The composer's `_model_choice_for` hook (the module docstring). `owner_of(workspace_id)` and `settings_of(workspace_id)` are
    synchronous file reads (run in a thread): the tenant that owns the workspace, and its agent's saved settings."""

    def __init__(self, *, client_id: str, units: Any, store: TenantProviderStore, owner_of: Callable[[str], str | None],
                 settings_of: Callable[[str], Mapping[str, Any] | None], deployment_mode: str,
                 brain_name: str | None = None) -> None:
        self._client_id, self._units, self._store = client_id, units, store
        self._owner_of, self._settings_of = owner_of, settings_of
        self._mode = deployment_mode
        self._brain_name = brain_name    # the resident brain's spec name: its model is the tenant's saved brain default

    async def _found(self, workspace_id: str) -> tuple[str, AgentModelSettings | None, WorkspaceModelDefaults] | None:
        if not _WORKSPACE.fullmatch(workspace_id):
            return None
        tenant = await asyncio.to_thread(self._owner_of, workspace_id)
        if not tenant:
            return None
        saved = await asyncio.to_thread(self._settings_of, workspace_id)
        defaults = await self._defaults(tenant)
        return tenant, effective_settings(saved, defaults), defaults

    async def _defaults(self, tenant: str) -> WorkspaceModelDefaults:
        async with self._units(Scope.system(self._client_id)) as uow:
            return await self._store.get_defaults(uow.session, client_id=self._client_id, tenant_id=tenant)

    async def settings(self, workspace_id: str) -> tuple[str, AgentModelSettings | None] | None:
        """(owner tenant, effective settings) of a workspace agent, or None when `workspace_id` is not one this host knows."""
        found = await self._found(workspace_id)
        return None if found is None else (found[0], found[1])

    async def __call__(self, spec_ref: Any) -> ModelChoice | None:
        name = getattr(spec_ref, "name", "")
        if self._brain_name is not None and name == self._brain_name:
            return await self._brain_choice(spec_ref)
        found = await self._found(name)
        if found is None:
            return None
        tenant, settings, defaults = found
        embedding = await self._embedding(tenant, spec_ref, defaults)
        if settings is None:
            return None if embedding is None else ModelChoice(embedding=embedding, tune=False)
        if settings.billing_mode == "managed":
            return ModelChoice(billing_mode="managed", thinking=settings.thinking, temperature=settings.temperature,  # type: ignore[arg-type]
                               extra_params=settings.extra_params, model=f"{settings.provider_id}:{settings.model_id}",
                               embedding=embedding)
        if settings.billing_mode not in ("byok", "local"):
            raise ModelSettingsRefused({"refusals": [f"model settings: unknown billing mode {settings.billing_mode!r}"]})
        provider = await self._provider(tenant, settings)
        return ModelChoice(billing_mode=settings.billing_mode, provider=provider, thinking=settings.thinking,  # type: ignore[arg-type]
                           temperature=settings.temperature, extra_params=settings.extra_params, embedding=embedding)

    async def _brain_choice(self, spec_ref: Any) -> ModelChoice | None:
        """The resident brain serves every tenant from one spec; the tenant of the run being assembled (`ASSEMBLY_SCOPE`) is whose
        saved brain default applies. Managed only: the brain runs on the deployment's rows (the settings route refuses a brain
        model this deployment does not serve). Outside a run's assembly, or without saved defaults, the brain's own model."""
        from agentogami.kernel.runtime.lifecycle import ASSEMBLY_SCOPE
        scope = ASSEMBLY_SCOPE.get()
        tenant = getattr(scope, "tenant_id", None)
        if not tenant or tenant == "*":
            return None
        defaults = await self._defaults(tenant)
        if not defaults.saved:
            return None
        embedding = await self._embedding(tenant, spec_ref, defaults)
        return ModelChoice(billing_mode="managed", model=defaults.default_brain_model or None, embedding=embedding, tune=False)

    async def saved_embedding(self, tenant: str) -> str | None:
        """The tenant's saved embedding default (a deploy model name), or None without saved defaults."""
        defaults = await self._defaults(tenant)
        return (defaults.default_embedding or None) if defaults.saved else None

    async def _embedding(self, tenant: str, spec_ref: Any, defaults: WorkspaceModelDefaults) -> str | None:
        """The embedding model of the spec's knowledge index for this tenant: the model the index is bound to when it exists (an
        existing index changes model only through a re-index), else the tenant's saved default, which a NEW index is made with
        (`knowledge_wiring.tenant_new_index`). None (the spec's own) without saved defaults or a retrieval index."""
        if not defaults.saved:
            return None
        from sqlalchemy import select

        from agentogami.capabilities.knowledge.store import indexes
        from agentogami.kernel.state.tables import spec_snapshots
        async with self._units(Scope.system(self._client_id)) as uow:
            spec = (await uow.session.execute(select(spec_snapshots.c.spec).where(
                spec_snapshots.c.client_id == self._client_id,
                spec_snapshots.c.spec_hash == getattr(spec_ref, "spec_hash", "")))).scalar()
            retrieval = ((spec or {}).get("capabilities") or {}).get("retrieval") if isinstance(spec, dict) else None
            index = retrieval.get("index") if isinstance(retrieval, dict) else None
            if not isinstance(index, str) or "embedding" not in ((spec or {}).get("models") or {}):
                return None
            bound = (await uow.session.execute(select(indexes.c.model_id).where(
                indexes.c.client_id == self._client_id, indexes.c.tenant_id == tenant, indexes.c.name == index))).scalar()
        return str(bound) if bound else (defaults.default_embedding or None)

    async def managed_main(self, workspace_id: str) -> str | None:
        """The managed model a served copy of the agent runs (`provider:model`, as a Studio run swaps it in): its own managed setting,
        else the tenant's saved managed default; None when it runs on its built model or on its owner's key (`serve_route`)."""
        found = await self.settings(workspace_id)
        if found is None or found[1] is None or found[1].billing_mode != "managed" or not found[1].model_id:
            return None
        return f"{found[1].provider_id}:{found[1].model_id}"

    async def serve_route(self, workspace_id: str) -> dict[str, Any] | None:
        """What a served copy of the agent needs to run on its owner's own key (the fields of `golive_spool.ByokServe`: provider,
        wire, model id, window, output limit), or None when it does not run on one. The key is checked as at assembly (a missing
        one is `ByokKeyUnavailable`, so Go live refuses by name) and is never returned: the served agent reaches it through the
        platform's egress proxy only."""
        found = await self.settings(workspace_id)
        if found is None or found[1] is None or found[1].billing_mode != "byok":
            return None
        tenant, settings = found
        provider = await self._provider(tenant, settings)
        return {"provider_id": settings.provider_id, "wire": provider.wire, "model_id": provider.model_name,
                "window": provider.window or None, "max_output": provider.max_output_tokens}

    async def _key(self, tenant: str, provider_id: str) -> tuple[Secret, str, str]:
        async with self._units(Scope.system(self._client_id)) as uow:
            return await self._store.resolve_key(uow.session, client_id=self._client_id, tenant_id=tenant, provider_id=provider_id)

    async def _key_source(self, tenant: str, provider_id: str) -> Secret:
        """The key again, before each attempt: a removed or unreadable key stops the attempt before anything is admitted or sent
        (the gateway's `refresh`), named by provider only."""
        try:
            return (await self._key(tenant, provider_id))[0]
        except SecretUnavailable as error:
            raise ByokKeyGone(f"byok:{provider_id}", error.kind) from None

    async def _provider(self, tenant: str, settings: AgentModelSettings) -> ProviderModel:
        pid, mode = settings.provider_id, settings.billing_mode
        entry = resolve_model(pid, settings.wire_model_id or settings.model_id)
        if entry.kind != "llm":
            raise ModelSettingsRefused({"refusals": [f"model settings: {entry.display_name} is not a chat model"]})
        key_source = None
        if mode == "byok":
            if pid in LOCAL_PROVIDERS or pid == "managed":
                raise ByokKeyUnavailable(pid, "is not a provider that takes your own key")
            try:
                key, wire, base_url = await self._key(tenant, pid)
            except SecretUnavailable:
                raise ByokKeyUnavailable(pid) from None
            if self._mode == "cloud":
                try:
                    wire, base_url = assert_safe_provider_url(pid, base_url, deployment_mode="cloud")
                except ProviderSSRFRefused:
                    raise ByokKeyUnavailable(pid, "points to an address Cloud does not allow") from None
            key_source = functools.partial(self._key_source, tenant, pid)
            server = "gateway"
        else:
            if self._mode == "cloud" or pid not in LOCAL_PROVIDERS:
                raise ModelSettingsRefused({"refusals": ["model settings: local models run on self-hosted installs only"]})
            try:
                key, wire, base_url = await self._key(tenant, pid)   # a local server the owner saved with an address (and a key)
            except SecretUnavailable:
                wire, base_url = assert_safe_provider_url(pid, None, deployment_mode="self_hosted")
                key = Secret(LOCAL_PLACEHOLDER_KEY)
            server = "ollama" if pid in ("ollama", "local") else "vllm" if pid == "vllm" else "gateway"
        if wire not in _CHAT_WIRES:
            raise ModelSettingsRefused({"refusals": [f"model settings: {pid} serves no chat model"]})
        window = settings.num_ctx if server == "ollama" and settings.num_ctx else entry.context_window
        limit = min(settings.max_output_tokens, entry.max_output_tokens or settings.max_output_tokens)
        return ProviderModel(
            wire=wire,  # type: ignore[arg-type]
            base_url=base_url, model_name=settings.wire_model_id or entry.wire_model_id, api_key=key,
            max_output_tokens=limit, cache="auto", server=server,  # type: ignore[arg-type]
            window=window, key_source=key_source, max_output=entry.max_output_tokens,
            thinking=settings.thinking,  # type: ignore[arg-type]
            account=f"{mode}:{pid}", billing_mode=mode,  # type: ignore[arg-type]
            temperature=settings.temperature, extra_params=settings.extra_params,
        )


def workspace_model_choices(products: Any, client_id: str, units: Any, *, environ: Mapping[str, str] | None = None,
                            store: TenantProviderStore | None = None, brain_name: str | None = None) -> AgentModelChoices:
    """The hook over a host's product services: the owner from the workspace's status, the settings from its folder."""
    from agentogami.hosts.tenant_providers import deployment_mode
    from agentogami.hosts.workspace_owner import workspace_owner

    def settings_of(workspace_id: str) -> Mapping[str, Any] | None:
        workspaces = None if products is None else products.store()
        if workspaces is None:
            return None
        try:
            folder = workspaces._find(workspace_id)
        except (KeyError, OSError, ValueError, LookupError):
            return None
        return read_model_settings(folder)

    return AgentModelChoices(
        client_id=client_id, units=units, store=store or TenantProviderStore(environ=environ),
        owner_of=functools.partial(workspace_owner, products, client_id), settings_of=settings_of,
        deployment_mode=deployment_mode(environ), brain_name=brain_name,
    )


class ByokRunGate:
    """The hosted-run allowance of live agents on the tenant's own key (the module docstring). `admit` answers None to let the call
    through, or the refusal code. `billing` is the host's billing object (`hosts/billing_port.py`; None: billing off)."""

    def __init__(self, billing: Any, choices: AgentModelChoices) -> None:
        self.billing, self._choices = billing, choices

    async def admit(self, workspace_id: str, request_key: str | None = None) -> str | None:
        if self.billing is None:
            return None
        found = await self._choices.settings(workspace_id)
        if found is None or agent_billing_mode(found[1]) != "byok":
            return None
        tenant, settings = found
        from agentogami.hosts.billing_port import account_of
        from agentogami.hosts.tenant_providers import plan_byok_allowance
        from agentogami.hosts.usage_ledger import monthly_byok_runs, record_usage_rollup

        choices = self._choices
        _, allowance = await plan_byok_allowance(self.billing, tenant)
        async with choices._units(Scope.system(choices._client_id)) as uow:
            used = await monthly_byok_runs(uow.session, client_id=choices._client_id, tenant_id=tenant)
            defaults = await choices._store.get_defaults(uow.session, client_id=choices._client_id, tenant_id=tenant)
        try:
            credits = choices._store.check_run_cap(allowance, byok_runs_this_month=used, overage_opt_in=defaults.byok_overage_opt_in)
        except ByokEntitlementError as refused:
            logger.info("byok run of %s refused: %s", workspace_id, refused.code)
            return refused.code
        key = f"byok-run:{workspace_id}:{request_key or uuid.uuid4().hex}"
        if credits > 0:
            try:
                result = await self.billing.service.consume(account_of(tenant), credits, action="byok_run", idempotency_key=key,
                                                            allow_partial=False, metadata={"workspace": workspace_id})
            except Exception as error:  # noqa: BLE001 - not enough credits for the overage, or billing down: refused, nothing counted
                logger.warning("byok run of %s: the overage could not be charged (%s); refused", workspace_id, type(error).__name__)
                return "byok_run_limit_reached"
            if getattr(result, "duplicate", False):
                return None      # a replay of a run already charged and counted
        async with choices._units(Scope.system(choices._client_id)) as uow:
            await record_usage_rollup(
                uow.session, client_id=choices._client_id, tenant_id=tenant, workspace_id=workspace_id, category="agent_llm",
                provider_id=settings.provider_id, model_id=settings.wire_model_id or settings.model_id, billing_mode="byok",
                run_delta=1, attempt_delta=0, credits_billed=credits)
        return None
