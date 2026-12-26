"""`build_model(role) -> GovernedModel` (work items 02.50, 02.52 and 02.49 part 2; gateway-budget.md section 4;
design section 4.4 L330, section 4.5 L351, section 7.2 steps 1-3 and 6, section 12.1 L1123).

Only the gateway imports provider classes (design section 4.5; `.importlinter` contracts 3 and
`provider-clients-only-in-gateway`, and the AST check in tests/kernel/gateway). `build_model` builds the
SDK client itself, with `max_retries=0`, and hands it to the PydanticAI provider: a provider left to
build its own client keeps the SDK's default retries (pydantic_ai 1.107.1
`providers/anthropic.py:AnthropicProvider.__init__` L98-110, `providers/openai.py:OpenAIProvider.__init__`
L82-88; `DEFAULT_MAX_RETRIES = 2` in both SDKs). A retry inside the client would reach the provider
twice on one reservation, invisible to the budget and the census (the reference hidden-transport-retries
regression); every retry is the gateway's, as a new attempt (design section 7.2 step 6, 02.52). The
role's fallback models (`Fallback`) are built the same way, each with its own zero-retry client.

The two anthropic wires (scripts/models.py:anthropic_base_url): `anthropic`, the Messages API at
`{base}/anthropic`, and `openai`, Chat Completions at `{base}/openai/v1`.

`ProviderModel` is the smallest input 02.50 needs: the wire, the base URL, the model name, the API key
(a `Secret`, revealed only at the client's constructor) and the role's max output; 02.53 adds the
model's context window, which each attempt is fitted in (`GovernedModel`), and 02.52b the model's own
`max_output`, which a cut-off retry's boosted limit never passes. Compose builds it
from the deploy file's provider config (02.55: `deploy/<env>.yaml` `providers.<name>`, the allowlist,
its key resolved from its `SecretRef` at assemble time); no environment variable moves the base URL.

Prompt-cache markers (02.97, `cache.py`): each provider model gets its own, from its `cache`
setting and the deployment's TTL (`marker_ttl`): the system marker in its `settings=`, and on the
Anthropic wire a `CacheMarkers` wrapper that adds the message markers to a copy of each request. A one-shot role
(`cache.ONE_SHOT_ROLES`, the judge and the summarizer) gets none: its Anthropic-wire models are built with
`cache: off`, on every link of its chain (`_one_shot`).

Provider types (02.57, `provider_types.py`): each provider model's type is decided here,
once, from its wire, its model's name, its provider's `server` and `base_url` host, and its `reasoning_echo`
opt-in, and decides which thinking of the history it gets back: on the Anthropic wire a `ThinkingReplay`
wrapper keeps the model's own signed blocks only; on the openai wire `chat_model` picks the model's class and
profile (no thinking back, a Gemini model's thought signatures, a local model's `<think>` split from its
stream) or, for a `reasoning_content` model, a `ThinkingReplay` that pads every turn without reasoning. A
model on an Ollama server sends no window: Ollama's OpenAI-compatible endpoint takes none from a request
(`ollama_context.py`), so the deploy file's `window` is what Ollama must be set up to give it.

A rotated key needs no restart (02.49 part 2; spec 01 L55: callers resolve at use). An SDK client keeps the
key it was built with, so a `ProviderModel` with a `key_source` (compose passes the `SecretResolver`'s
`resolve(ref)`) is built as a `KeyedModel`: a `WrapperModel` over the provider model, with a `refresh()`
that the gateway awaits at the top of every attempt, before admission (`ChainLink.refresh`, `GovernedModel`).
`refresh()` resolves the key and compares its digest with the digest of the key the client was built with;
when it changed, it builds the model again with the new key, through the same `_provider_model` path (zero
retries, the same `http_client`, the same timeout), and swaps it in. `api_key` stays the key resolved when
compose assembled the agent, so a key that does not resolve is still refused there; with no `key_source`
the key is fixed and nothing changes.

Direct model routes (phase 2): a provider model whose `base_url` is a Bedrock Mantle or a
Microsoft Foundry endpoint (`provider_routes.direct_route`, from the host alone: no new field) is built on the SDK's own client for it,
`AsyncAnthropicBedrockMantle` or `AsyncAnthropicFoundry`, with every argument explicit (the key, the region and the base URL, no AWS
profile or access key, `max_retries=0`), so no environment variable of the process (`AWS_*`, `ANTHROPIC_*`, `ANTHROPIC_FOUNDRY_*`)
picks the key, the region or the address. It feeds the same `AnthropicModel` -> `CacheMarkers` -> `ThinkingReplay` chain. Each routed
model is sent on a routed `httpx.AsyncClient` with `trust_env=False` (no proxy from the environment) and `follow_redirects=False`,
never the host's shared client, which follows redirects and reads the environment. A host gives its ONE routed client
(`routed_client`: `hosts/wiring.py` builds it beside the shared one and closes it the same way, since the runtime assembles the agent at
every run and a client per model would be one per run nobody closes); without one, each link makes its own (`routed_transport` is its
transport: tests give an `httpx.MockTransport`; None is httpx's own). Its model id must pass `provider_routes.model_scope` (a geo profile is allowed here: the
deployer's account-card check decides that before the deploy row is written).

Benchmark: hermes-agent@0a374d16 agent/anthropic_adapter.py:build_anthropic_bedrock_client (L490-510): explicit region and
`max_retries=0` adopted; its fall-back to the process's env and boto3's default chain rejected (key, region and URL are passed); its
context-1m beta and guardrail headers not adopted (a live check of phase 3).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, TypeAlias

import httpx
from anthropic import AsyncAnthropic, AsyncAnthropicBedrockMantle, AsyncAnthropicFoundry
from google import genai
from google.genai import client as genai_client, types as genai_types
from openai import AsyncOpenAI
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from agentogami.contracts import Secret
from agentogami.kernel.budget import Budget
from agentogami.kernel.gateway.cache import (
    CacheKey,
    CacheMarkers,
    CacheMode,
    CacheTtl,
    ONE_SHOT_ROLES,
    cache_settings,
    marker_ttl,
    sends_cache_key,
)
from agentogami.kernel.gateway import provider_routes
from agentogami.kernel.gateway.extra_params import validate_extra_params
from agentogami.kernel.gateway.model import FIRST_TOKEN_S, BoundFn, ChainLink, CostFn, GovernedModel, ProgressClock
from agentogami.kernel.gateway.provider_types import (
    Server, ThinkingLevel, ThinkingReplay, chat_model, provider_type, thinking_off_settings, thinking_settings,
)
from agentogami.kernel.gateway.tool_names import ToolNames
from agentogami.kernel.state import SqlUnitOfWorkFactory

Wire: TypeAlias = Literal["anthropic", "openai", "gemini"]
BillingMode: TypeAlias = Literal["managed", "byok", "local"]

_DIRECT_MODEL_SETTINGS_KEYS = frozenset({
    "top_p",
    "top_k",
    "seed",
    "presence_penalty",
    "frequency_penalty",
    "stop_sequences",
    "logit_bias",
})


@dataclass(frozen=True)
class ProviderModel:
    """One provider model on one anthropic wire (see the module docstring).

    `unbilled_errors_source`: a non-empty string is the recorded source saying that this wire's error
    responses (the provider answered with an error status) are not billed; only then does such an error
    settle at 0 (`GovernedModel`). The same source covers the provider's own error event inside a stream it
    answered 200 (C2-02), which settles at 0 only when the stream reported no usage before the event. The
    string is hashed into an evaluation judge's pin, so its value is not edited. `None`, the default, records none:
    the hold stays.

    `cache` and `cache_ttl`: the model's cache setting and the deployment's marker TTL (02.97, `cache.marker_ttl` says what each setting sends on each wire). Compose gives the deploy file's; the
    default, `off`, sends no marker.

    `server` (02.57): the provider's server (`gateway`, the default, `ollama` or `vllm`), part of the model's
    type (`provider_types`). Nothing about the window is sent to `ollama` (its OpenAI-compatible
    endpoint ignores a request's `num_ctx`, `ollama_context.py`). The `base_url`'s host is part of the type too, for the reasoning echo only
    (`provider_types.provider_type`).

    `reasoning_echo` (02.57b): the deploy file's per-model opt-in, which turns the `reasoning_content`
    echo on for a model the echo table does not name (Hermes's `model.reasoning_echo`). It never turns the
    echo off, and a Claude, Gemini or local model ignores it (compose's `validate` refuses it there).

    `window`: the model's context window in tokens, which the admin registers in the deploy file; `GovernedModel` fits every attempt on this model in it (02.53, design section 7.2 step 1).
    Compose gives the deploy file's for the main model and each fallback; `None`, the default, checks
    no fit and is for unit tests only.
    `max_output`: the model's registered output limit in tokens, the deploy file's; a retry of a
    response cut at its output limit inside a tool call never asks for more (02.52b). Compose gives
    the deploy file's; `None`, the default, sets no ceiling and is for unit tests only.
    `key_source` resolves the key again at each attempt (02.49 part 2; the module docstring): the
    `SecretResolver`'s `resolve(ref)`, bound to the provider's reference. `api_key` is the key resolved when
    the agent was assembled; `None` when the provider had no key then (a chain link compose builds for a missing key, with a
    `key_source`: the link is skipped at use until its key resolves, `GovernedModel._keyed`). `key_source` `None`, the default,
    means a fixed key.
    `thinking_off` (P19): the model's own thinking turned off where its wire and family allow it
    (`provider_types.thinking_off_settings`); compose sets it for the evaluation judge and the knowledge summarizer.
    `thinking`: the role's thinking level from the deployment's thinking file (`off`, `low`, `medium`, `high`), sent as
    `provider_types.thinking_settings` says for this wire and model, in place of `thinking_off`; a level the model cannot take
    raises `ThinkingRefused` here, when the model is built, so nothing is sent. `None`, the default, sends no setting.
    `account`: the provider account the model bills, named by its provider's key reference (the deploy file's
    `api_key.secret`), so two provider entries on one key are one account. Out of credit on one account moves the request to the
    next model of the chain on another (`GovernedModel`). `None`, the default (a model built outside compose), is no known account:
    out of credit never switches from or to it."""

    wire: Wire
    base_url: str
    model_name: str
    api_key: Secret | None
    max_output_tokens: int
    unbilled_errors_source: str | None = None
    cache: CacheMode = "off"
    cache_ttl: CacheTtl = "5m"
    server: Server = "gateway"
    reasoning_echo: bool = False
    window: int | None = None
    key_source: Callable[[], Awaitable[Secret]] | None = None
    max_output: int | None = None
    thinking_off: bool = False
    thinking: ThinkingLevel | None = None
    account: str | None = None
    billing_mode: BillingMode = "managed"
    temperature: float | None = None
    extra_params: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Fallback:
    """One fallback model of a role's chain (02.52): its provider model, and its own bound and cost,
    made from its own prices and max output (compose builds them as it builds the main model's)."""

    provider: ProviderModel
    bound: BoundFn
    cost: CostFn


def build_model(
    role: str,
    provider: ProviderModel,
    *,
    budget: Budget,
    units: SqlUnitOfWorkFactory,
    bound: BoundFn,
    cost: CostFn,
    fallbacks: Sequence[Fallback] = (),
    http_client: httpx.AsyncClient | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    progress_clock: ProgressClock | None = None,
    routed_transport: httpx.AsyncBaseTransport | None = None,
    routed_client: httpx.AsyncClient | None = None,
    first_token_s: float = FIRST_TOKEN_S,
) -> GovernedModel:
    """The governed model for `role` on `provider`'s wire, with a zero-retry SDK client, and the role's
    `fallbacks`, in order, each with its own zero-retry client (02.52). `http_client` is the clients'
    transport (the census transport in tests); None lets each SDK client make its own. `sleep` is the
    wait before a retry, and `progress_clock` the clock of a stream's progress rule (None: the event
    loop's, tests give a virtual one). `routed_transport` is the transport of a direct route's own client, `routed_client` the host's
    one routed client (the module docstring). `first_token_s` is how long each model of the chain has to start its answer while a
    later one can be asked (`model.FIRST_TOKEN_S`; the composer gives a role that thinks long more)."""
    if provider.billing_mode == "byok" and any(fb.provider.billing_mode == "managed" for fb in fallbacks):
        raise ValueError("a BYOK model chain must never fall back to a platform-managed provider")
    model, timeout, refresh = _link_model(_one_shot(role, provider), http_client, routed_transport, routed_client)
    chain = []
    for fallback in fallbacks:
        fallback_model, fallback_timeout, fallback_refresh = _link_model(
            _one_shot(role, fallback.provider), http_client, routed_transport, routed_client)
        chain.append(
            ChainLink(
                fallback_model, fallback.bound, fallback.cost,
                unbilled_errors_source=fallback.provider.unbilled_errors_source, timeout=fallback_timeout,
                window=fallback.provider.window,
                refresh=fallback_refresh,
                max_output=fallback.provider.max_output,
                account=fallback.provider.account,
            )
        )
    return GovernedModel(
        model, role=role, budget=budget, units=units, bound=bound, cost=cost,
        unbilled_errors_source=provider.unbilled_errors_source, timeout=timeout, window=provider.window,
        fallbacks=chain, sleep=sleep, refresh=refresh, max_output=provider.max_output, progress_clock=progress_clock,
        account=provider.account, first_token_s=first_token_s,
    )


def _one_shot(role: str, provider: ProviderModel) -> ProviderModel:
    """`provider` as `role` builds it: for a one-shot role (`ONE_SHOT_ROLES`) on the Anthropic wire, with `cache: off`, so
    it sends no marker (`cache.py`). The row itself is replaced, so a `KeyedModel` rebuilt after a key rotation keeps it.
    The OpenAI wire is left as it is: no marker, no write premium, and its conversation key costs nothing."""
    if role in ONE_SHOT_ROLES and provider.wire == "anthropic":
        return replace(provider, cache="off")
    return provider


def _link_model(
    provider: ProviderModel, http_client: httpx.AsyncClient | None, routed_transport: httpx.AsyncBaseTransport | None = None,
    routed_client: httpx.AsyncClient | None = None,
) -> tuple[Model, httpx.Timeout | float | None, Callable[[], Awaitable[None]] | None]:
    """A chain link's model, its request timeout and its `refresh`: `_provider_model`'s model as it is when
    `provider` has no `key_source`, else that model inside a `KeyedModel`, whose `refresh` the link carries. A direct
    route's link is sent on the host's routed client, or on its own made here, kept across a key rotation's rebuild."""
    if provider_routes.direct_route(provider.base_url) is not None:
        http_client = routed_client if routed_client is not None else routed_http_client(routed_transport)
    if provider.api_key is None and provider.key_source is None:
        raise ValueError("a provider model with no key needs a key_source, which resolves it at use")
    # A link with no key yet is built on a placeholder no request ever carries: `KeyedModel.refresh` runs before every attempt,
    # and raises while the key is missing, or builds the client again with the key once it resolves (no digest matches None).
    model, timeout = _provider_model(provider if provider.api_key is not None else replace(provider, api_key=_NO_KEY), http_client)
    if provider.key_source is None:
        return model, timeout, None
    keyed = KeyedModel(model, provider, http_client)
    return keyed, timeout, keyed.refresh


class KeyedModel(WrapperModel):
    """A provider model that builds its SDK client again when the key it resolves changes (02.49 part 2; the
    module docstring). `wrapped` is the model `_provider_model` built; `refresh()` swaps it for a rebuilt one.
    The chain keeps this object, so `GovernedModel.chain` and each link are the same objects before and after
    a rotation: only `wrapped` changes."""

    def __init__(self, wrapped: Model, provider: ProviderModel, http_client: httpx.AsyncClient | None) -> None:
        if provider.key_source is None:
            raise ValueError("a KeyedModel needs a provider model with a key_source")
        super().__init__(wrapped)
        self._source = provider.key_source
        # The provider model whose `api_key` is the key `wrapped` was built with (replaced at each rebuild, so
        # no earlier key stays), and the digest of that key, which is all that is compared and never logged.
        self._provider = provider
        self._digest = None if provider.api_key is None else _key_digest(provider.api_key)
        self._http_client = http_client

    async def refresh(self) -> None:
        """Resolve the key now. When its digest differs from the one `wrapped` was built with, build the model
        again with the new key and swap it in; the same key leaves `wrapped` as it is. A key that does not
        resolve raises `SecretUnavailable` and changes nothing."""
        key = await self._source()
        digest = _key_digest(key)
        if digest == self._digest:
            return
        # No lock, because there is no `await` from the digest check to the swap: the event loop runs one task
        # at a time and switches only at an `await`, so the check, the rebuild and the assignments are one
        # step. Two attempts that both resolved the rotated key before either swapped run this part one after
        # the other, and the second finds the digest already changed and returns above. A model that fails to
        # build raises before any assignment, so the old client and digest stay and the next attempt tries
        # again. The build is synchronous and does no I/O (an SDK client's constructor).
        # The old client is not closed: its stream may be in flight for another run, and `http_client` is the
        # caller's. Pattern from hermes-agent@0a374d167 agent/auxiliary_client.py:_get_cached_client (L6029-6032,
        # "Do NOT close evicted clients: another caller may be mid-request on one; refcount/GC handles it");
        # an SDK client that made its own httpx client closes it when the last reference goes
        # (`AsyncHttpxClientWrapper.__del__` in both SDKs).
        provider = replace(self._provider, api_key=key)
        rebuilt, _timeout = _provider_model(provider, self._http_client)  # the same timeout: the same http_client
        self.wrapped = rebuilt
        self._provider = provider
        self._digest = digest


_NO_KEY = Secret("no-key-resolved")
"""The placeholder a keyless link's SDK client is built with, so the link has a model (its name and profile) before its key exists.
It is never sent: the link's `refresh` resolves the real key, or raises, before each attempt."""


def _key_digest(key: Secret) -> bytes:
    """A digest of the key: all that is kept to tell a rotated key from the same one."""
    # Ported from hermes-agent@0a374d167 agent/auxiliary_client.py:_runtime_cache_discriminator (L5761-5767,
    # the digest on L5766: `blake2b(value.encode("utf-8"), digest_size=16)`) and _pool_credential_digest
    # (L3579-3603: "Only the blake2b of the keys enters the cache key"), with changes: one key, so none of the
    # pool's NUL separators; and the digest decides whether to build a client again, where Hermes's picks
    # which cached client a call gets (`_pool_cache_hint` L3606-3628: a rotated token yields a new client
    # instead of a 401 round trip on the cached one).
    return hashlib.blake2b(key.reveal().encode("utf-8"), digest_size=16).digest()


def _provider_model(provider: ProviderModel, http_client: httpx.AsyncClient | None) -> tuple[Model, httpx.Timeout | float | None]:
    """`provider`'s model on its wire, with its SDK client built here with `max_retries=0`, and the
    client's request timeout (the SDK's own default, `Timeout(600, connect=5)` in both SDKs'
    `_constants.py`, unless `http_client` sets one: `_base_client.py:AsyncAPIClient.__init__`)."""
    kind = provider_type(  # its thinking rule (02.57, 02.57b)
        provider.wire, provider.model_name, provider.server, provider.base_url, provider.reasoning_echo
    )
    settings = ModelSettings(max_tokens=provider.max_output_tokens)
    ttl = marker_ttl(provider.wire, provider.cache, provider.cache_ttl, provider.base_url)  # None: no marker (02.97)
    settings.update(cache_settings(ttl))
    if provider.thinking is not None:   # The role's level, or `ThinkingRefused` before anything is sent
        settings.update(thinking_settings(provider.wire, provider.model_name, provider.thinking, kind))
    elif provider.thinking_off:
        settings.update(thinking_off_settings(provider.wire, provider.model_name))  # P19: the judge's, off where it can be
    if provider.temperature is not None:
        settings["temperature"] = provider.temperature
    if provider.extra_params:
        cleaned_extra = validate_extra_params(provider.extra_params)
        extra_body: dict[str, Any] = dict(settings.get("extra_body") or {})  # type: ignore[arg-type]
        for ek, ev in cleaned_extra.items():
            if ek in _DIRECT_MODEL_SETTINGS_KEYS:
                settings[ek] = ev  # type: ignore[literal-required]
            else:
                extra_body[ek] = ev
        if extra_body:
            settings["extra_body"] = extra_body
    model: Model
    route = provider_routes.direct_route(provider.base_url)   # A direct route, from the host alone, or None
    if route is not None:
        if provider.wire != "anthropic" or provider.server != "gateway":
            raise provider_routes.RouteRefused(
                "a direct model route is the anthropic wire of its provider, not a local server", "host")
        provider_routes.model_scope(route.kind, provider.model_name, geo_allowed=True)
        if http_client is None or http_client.trust_env or http_client.follow_redirects:
            raise ValueError("a direct model route is built on its own client (routed_http_client), never a shared one")
    if provider.wire == "anthropic":
        anthropic = _direct_client(route, provider.api_key, http_client) if route is not None else AsyncAnthropic(
            api_key=provider.api_key.reveal(),
            base_url=_anthropic_base_url(provider.base_url),
            max_retries=0,
            http_client=http_client,
        )
        # Anthropic's rule for a tool name is the same as OpenAI's (`tool_names.py`), and a backend that keeps it refuses
        # the whole request for `brain.build_agent`; the mapping sits next to the SDK model, as on the openai wire.
        model = ToolNames(AnthropicModel(provider.model_name, provider=AnthropicProvider(anthropic_client=anthropic), settings=settings))
        model = CacheMarkers(model, ttl)  # its own markers, or none (`cache.py`)
        model = ThinkingReplay(model, kind)  # its own signed thinking only (`provider_types.py`)
        return model, anthropic.timeout
    if provider.wire == "openai":
        # Pattern from hermes-agent@0a374d167 agent/agent_runtime_helpers.py (L2003-2010): every primary
        # OpenAI client passes `max_retries=0` ("retries belong to the outer conversation loop"). Hermes
        # uses `setdefault`; here it is set, since no caller may turn the client's retries on.
        openai = AsyncOpenAI(
            api_key=provider.api_key.reveal(),
            base_url=provider.base_url,
            max_retries=0,
            http_client=http_client,
        )
        # The wire's tool-name rule (`tool_names.py`), under the cache key so that wrapper stays the link's own.
        model = ToolNames(chat_model(kind, provider.model_name, OpenAIProvider(openai_client=openai), settings))
        if sends_cache_key(provider.wire, provider.cache, provider.base_url):
            model = CacheKey(model)  # the conversation's `prompt_cache_key` (`cache.py`, cache audit gap 7)
        return model, openai.timeout
    if provider.wire == "gemini":
        gemini = _gemini_client(provider.api_key, provider.base_url, http_client)
        model = ToolNames(GoogleModel(provider.model_name, provider=GoogleProvider(client=gemini), settings=settings))
        return model, None if http_client is None else http_client.timeout
    raise ValueError(f"gateway serves the anthropic, openai and gemini wires, not {provider.wire!r}")


def routed_http_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """A direct route's own HTTP client (spec I4): no proxy or certificate setting from the environment and no redirect, with the
    pool limits the host's shared client has (`hosts/wiring.py`, from the SDKs' `DEFAULT_CONNECTION_LIMITS`). No timeout of its own:
    the SDK keeps its default, as with the shared client."""
    return httpx.AsyncClient(
        transport=transport, trust_env=False, follow_redirects=False,
        limits=httpx.Limits(max_connections=1000, max_keepalive_connections=100),
    )


def _direct_client(
    route: provider_routes.DirectRoute, key: Secret, http_client: httpx.AsyncClient
) -> AsyncAnthropicBedrockMantle | AsyncAnthropicFoundry:
    """The SDK's own client of `route`, every argument explicit, so nothing is read from the environment: Mantle with its bearer
    key, its region and its URL, and no AWS profile or access key (which would switch it to SigV4 and the default chain,
    `aws/_credentials.py:resolve_auth_mode`); Foundry with its key (`x-api-key` and `api-key`) and its URL, and no Entra ID token."""
    if route.kind == "bedrock":
        return AsyncAnthropicBedrockMantle(
            api_key=key.reveal(), aws_region=route.region, base_url=route.base_url,
            aws_access_key=None, aws_secret_key=None, aws_session_token=None, aws_profile=None, skip_auth=False,
            max_retries=0, http_client=http_client,
        )
    return _ExplicitFoundry(api_key=key.reveal(), base_url=route.base_url, http_client=http_client)


class _ExplicitFoundry(AsyncAnthropicFoundry):
    """`AsyncAnthropicFoundry` from explicit arguments only. Its own `__init__` (anthropic 0.117.0 `lib/foundry.py` L387-420) reads
    `ANTHROPIC_FOUNDRY_RESOURCE` and `ANTHROPIC_FOUNDRY_BASE_URL` even when a `base_url` is passed, so a resource in the environment
    refuses every build ("mutually exclusive"); this runs what that `__init__` runs after its environment reads: `AsyncAnthropic`'s
    with the key and the URL, and no Entra ID token. `AsyncAnthropic` also merges `ANTHROPIC_CUSTOM_HEADERS` into its default headers
    (`_client.py` L234-240), so a header from the environment could ride along to the client's account: they are dropped. Both are
    pinned by tests/kernel/gateway/test_provider_routes.py's hostile environment.

    Rule 4: Foundry's own `_prepare_options` (`foundry.py` L502-520) copies the key into each request's options, which
    `_base_client._build_request` logs at DEBUG ("Request options: %s", `ANTHROPIC_LOG=debug`). Here the two key headers are the
    client's auth headers (sent, never logged: the path Mantle's bearer takes) and the options are left as they are."""

    def __init__(self, *, api_key: str, base_url: str, http_client: httpx.AsyncClient) -> None:
        AsyncAnthropic.__init__(self, api_key=api_key, base_url=base_url, max_retries=0, http_client=http_client)
        self._azure_ad_token_provider = None
        self._custom_headers = {}

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key, "api-key": self.api_key} if self.api_key else {}

    async def _prepare_options(self, options):  # type: ignore[no-untyped-def]  # the key is never copied into the logged options
        return options


def _anthropic_base_url(base_url: str) -> str:
    """The Anthropic SDK appends `/v1/messages`, so a trailing `/v1` is dropped."""
    # Ported from hermes-agent@0a374d167 agent/anthropic_adapter.py:_base_client_kwargs (L358-370), with
    # changes: only the `/v1` rule and `max_retries=0` (set by the caller above); Hermes's Azure
    # `api-version` query and its 900 s read / 10 s connect timeout are not taken (no Azure wire here;
    # the client's own timeout is capped per attempt at the run's time left, `GovernedModel`).
    return re.sub(r"/v1/?$", "", base_url.strip().rstrip("/"))


def _gemini_base_url(base_url: str) -> str:
    """The google-genai SDK appends `/v1beta/models/...`, so trailing `/v1beta/openai` or `/v1beta` is stripped."""
    cleaned = base_url.strip().rstrip("/")
    cleaned = re.sub(r"/v1beta(?:/openai)?/?$", "", cleaned)
    return cleaned or "https://generativelanguage.googleapis.com"


def _gemini_client(key: Secret, base_url: str, http_client: httpx.AsyncClient | None) -> genai.Client:
    """Construct `google.genai.Client` explicitly with `vertexai=False`, `DebugConfig(client_mode=None)`, and
    `HttpRetryOptions(attempts=1)` so zero environment variables (`GOOGLE_*`, `GEMINI_*`) leak in and the gateway
    owns all retries."""
    return genai.Client(
        vertexai=False,
        api_key=key.reveal(),
        debug_config=genai_client.DebugConfig(client_mode=None),
        http_options=genai_types.HttpOptions(
            base_url=_gemini_base_url(base_url),
            httpx_async_client=http_client,
            retry_options=genai_types.HttpRetryOptions(attempts=1),
        ),
    )
