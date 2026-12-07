"""Prompt-cache markers on the Anthropic wire (work item 02.97; compose-context.md section 5 row
02.97; design section 10.1 L983 and law L5; gateway-budget.md section 4, provider config Q1).

Hermes's layout: one marker on the system prompt and one on each of the three newest messages,
four in all, Anthropic's maximum (docs/REFERENCE-PARAMETERS.md L60). The provider's prefix is the tool
definitions, then the system prompt, then the messages, so the system marker caches the tool definitions
too. Every marker has the deployment's one TTL.

Which models send them: each deploy model's `cache`, `auto`, `on` or `off`, with reference's meanings
(`marker_ttl`):

- `off`: none.
- `on`: markers in the form the route's client reads: the Anthropic wire's (`AnthropicModel`). The OpenAI
  wire gets no marker (`OpenAIChatModel` reads no cache keys, as any class but Anthropic's and OpenRouter's in
  reference); it gets reference's per-conversation `prompt_cache_key` instead (`CacheKey`, cache audit gap 7), which
  OpenAI's cache routes by, so a conversation's requests reach the server that holds its prefix.
- `auto`, the default: only the vendor's own API (`api.anthropic.com` on the Anthropic wire, `api.openai.com` on
  the OpenAI wire, by the `base_url`'s exact host), as `on`; a gateway never. Every anthropic
  wire is a gateway, so `auto` sends nothing there (cache audit gap 7: before it, `auto` marked no host at all).

Which TTL (review M3 of the cache audit's fixes): the deployment's `cache_ttl` is the TTL of a human-paced run,
a person's own conversation (a root run its user started). A machine-paced run, a child run or one a trigger or a
service started (a schedule, a task's auto-resume), sends `5m` whatever the deployment says (`run_ttl`): it calls
again within seconds until it ends and never collects an hour's retention, and an hour's write costs more upstream.
All markers of one request have one TTL. A whole kernel can be machine-paced too: the composer of a test-world
kernel (a self-test case, a draft trial) builds its models with `MACHINE_TTL` as their TTL, so those runs, a person's own
root runs, send `5m` as well; the gateway reads nothing new for it, only the TTL it is given.

Which roles never mark: a one-shot role (`ONE_SHOT_ROLES`: the judge, the summarizer) sends one tools-off request
whose body is unique, never repeated, so a marker would only buy a cache write nobody reads (on the Anthropic wire a 5m
write is 1.25x the input price, a 1h write 2x). `build_model` gives such a role's Anthropic-wire models `cache: off`, on
every link of its chain, so neither the system marker's setting nor a message marker is sent. The OpenAI wire has no
marker and no write premium, so its conversation key (`CacheKey`) is left as it is.

`on` here only means "markers sent". The admin's one-conversation check that must come before it
(gateway-budget.md row 02.57) is recorded as the model's `cache_checked` in the deploy file, and
`compose.validate` refuses `cache: on` without it (rule `cache-unchecked`, `compose/validation.py`, 02.57).
Nothing here reads that record.

How:

- The system marker is a setting. `anthropic_cache_instructions`, set to the TTL, marks the last static
  system block (pydantic_ai 1.107.1 `models/anthropic.py:AnthropicModelSettings` L313-320, `_map_message`
  L1578-1616). `build_model` gives it to each provider model (`settings=`, `cache_settings`), so each
  model of a role's chain carries its own.
- The message markers are `CachePoint`s on a copy of the request. A setting marks only the last block of
  the last message (`anthropic_cache_messages`, L322-331): that block is the layer-7 tail, rendered anew
  on every step (`context/tail.py`), so a cache entry ending there is never read again, and it is one
  marker, not three. A `CachePoint` after a part marks the block that part became (`_map_message`
  L1234-1235, `_add_cache_control_to_last_param` L1797-1824), so one goes after the last history part of
  each of the three newest requests. A `ModelResponse` cannot carry one, so these are the three newest
  user messages, where Hermes marks the three newest of any role; each step's newest marked message is
  the next step's second newest, so each marked prefix is read once more, as in Hermes.
- History is what the run stored: `RunContext.messages`, which the model guard hands the gateway for the
  request (`guard.guarded_run`). A part of the request is history if it is one of those parts, the same
  object (the SDK keeps the part objects from the stored history to the request: `_agent_graph.py:
  ModelRequestNode._prepare_request` L917-946 and `_clean_message_history` L2220-2251). A tool result
  the request tail labelled (layer 7, `context/tail.py`, 02.99) is a copy of a stored result, with the same
  call ID and the same bytes on every request, so it is history too, by its call ID. What a request copy
  adds after the history (the user parts of layers 7 and 8, `context/tail.py`) is never marked. With no
  run (a direct call of the provider model), every part counts as history.
- `CacheMarkers` wraps each Anthropic-wire provider model. On every request it hands the model a copy of
  the messages with the markers in, and the run's settings with the model's own cache keys in place of
  any the run's settings hold, so a model's `cache` setting decides whatever the run's settings carry.
  The SDK merges the agent's model's settings into the run's (`agent/__init__.py:get_model_settings`
  L1428-1432), which would give a fallback model (02.52) the main model's cache keys, not its own: the
  governed model holds no settings (`GovernedModel.settings`, None), so none reach it that way, and each
  model of a chain keeps its own. The SDK caps a request at four markers in any case, keeping the
  system's and the newest messages' (`_limit_cache_points` L1624-1695).

Stored and sent: the history a request sends is the stored history, part for part, except for the
layer-7 labels on untrusted results (`context/tail.py`), which are deterministic, so the cache prefix
still holds. The copy adds `cache_control` keys to some of its blocks, which are not content (the model
reads the same tokens, and the next request's history has the same bytes but for where the keys sit),
and the layer-7 tail, which is never history. Nothing is written back: the stored messages hold no
`CachePoint`.

Benchmark: hermes-agent@0a374d167 agent/prompt_caching.py:apply_anthropic_cache_control (L296-335: the
system marker, then the last `4 - used` non-system messages that can carry one, each on a copy, the
caller's list untouched), `_build_marker` (L84-86: one TTL for all four), `build_prompt_cache_plan`
(L260-293: copy-on-write, per request destination); reference-app@bc909070
backend/app/services/anthropic_cache.py (`marker_mode` L62-64, `_marker_prefix` L73-83: the per-model
switch; `prompt_cache_ttl` L67-70: one TTL, `5m` by default). Not taken: Hermes's strip of earlier
markers (`strip_anthropic_cache_control`, L173-205), which re-decorates a request already marked for
another provider after a failover; here each model marks its own copy of unmarked messages, so there is
nothing to strip. Its static-system-prefix split (`_apply_system_cache_markers`, L145-166): the system
prompt here is static as a whole (layers 1-3, `context/layers.py`). reference's three settings keys
(`prompt_cache_model_settings` L88-111: the tool definitions, the instructions and the last message,
Pi's three), which replaces with Hermes's four.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, Literal, TypeAlias, cast

from pydantic_ai import RunContext
from pydantic_ai.messages import (
    CachePoint,
    ModelMessage,
    ModelRequest,
    ModelRequestPart,
    ModelResponse,
    RetryPromptPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.anthropic import AnthropicModelSettings
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings

from agentogami.contracts import PrincipalKind, RunDeps, RunIdentity
from agentogami.kernel.events.stated import stated_texts
from agentogami.kernel.gateway.guard import guarded_run
from agentogami.kernel.gateway.provider_types import base_url_hostname

__all__ = [
    "MACHINE_TTL",
    "MESSAGE_MARKERS",
    "ONE_SHOT_ROLES",
    "VENDOR_HOSTS",
    "CacheKey",
    "CacheMarkers",
    "CacheMode",
    "CacheTtl",
    "cache_settings",
    "conversation_key",
    "conversation_of",
    "marker_ttl",
    "run_ttl",
    "sends_cache_key",
    "with_cache_points",
]

CacheMode: TypeAlias = Literal["auto", "on", "off"]
"""A deploy model's cache setting."""
CacheTtl: TypeAlias = Literal["5m", "1h"]
"""The deployment's one marker TTL."""

MESSAGE_MARKERS = 3
"""Hermes's message markers: the three newest, beside the system's, four in all."""

VENDOR_HOSTS: dict[str, str] = {"anthropic": "api.anthropic.com", "openai": "api.openai.com"}
"""Each wire's vendor's own API host: where `auto` caches (see the module docstring)."""



# only when the route is the vendor's own, `provider == "anthropic"`), with changes: the vendor's own API is the
# `base_url`'s exact host, as hermes-agent@0a374d16 agent/agent_runtime_helpers.py:anthropic_prompt_cache_policy
# decides it (L1755-1757: `is_native_anthropic` is the Anthropic wire on `api.anthropic.com`; L1793-1794: it caches),
# by its `base_url_hostname` (ported in `provider_types.py`), never a substring of the URL.
def _caches(wire: str, cache: CacheMode, base_url: str) -> bool:
    """Whether a model on `wire` at `base_url` with the setting `cache` asks the provider to cache."""
    if cache == "off":
        return False
    return cache == "on" or base_url_hostname(base_url) == VENDOR_HOSTS.get(wire)



# changes: the route's client class is the wire's (`anthropic` reads Anthropic's keys, `openai` none);
# `auto`'s condition is `_caches`'s; and the result is the TTL (reference's prefix with its TTL, `prompt_cache_ttl`
# L67-70). reference's master switch (`anthropic_cache_control_enabled`) is each model's `off`.
def marker_ttl(wire: str, cache: CacheMode, ttl: CacheTtl, base_url: str) -> CacheTtl | None:
    """The TTL of the markers a model on `wire` at `base_url` with the setting `cache` sends, or None for none
    (see the module docstring)."""
    return ttl if wire == "anthropic" and _caches(wire, cache, base_url) else None



#, with changes: `cache: on` sends it
# on any OpenAI-wire route, `auto` on the vendor's own host only (`_caches`), `off` never.
def sends_cache_key(wire: str, cache: CacheMode, base_url: str) -> bool:
    """Whether a model on `wire` at `base_url` with the setting `cache` sends a `prompt_cache_key` (`CacheKey`)."""
    return wire == "openai" and _caches(wire, cache, base_url)


MACHINE_TTL: CacheTtl = "5m"
"""The TTL of a machine-paced run's markers (see the module docstring)."""

ONE_SHOT_ROLES: frozenset[str] = frozenset({"judge", "summarizer"})
"""The model roles whose every request is one tools-off request with a unique body, never repeated: they send no cache
marker (see the module docstring). The gateway's other rules name the same two (`model.py`: their answers are not
read as a person's, their attempts are stamped)."""


# Ported from hermes-agent@0a374d16 agent/prompt_caching.py:auto_cache_ttl_for_source (L114-128: `5m` for the
# machine-paced sources, subagent, cron, webhook, api and the like, `1h` for everything a human types into), with
# changes: the source is the run's identity (a child run is Hermes's subagent; a trigger's or a service's run its
# cron, webhook or api), and a human run takes the deployment's TTL rather than always `1h`. Hermes's oneshot, batch and
# tool sources are a test-world kernel's runs, which are given `MACHINE_TTL` as their TTL at compose; its
# unknown or blank source is a person's, as a run with no deps here takes the model's own TTL.
def run_ttl(ttl: CacheTtl, deps: object) -> CacheTtl:
    """The TTL a request of the run `deps` sends, given the deployment's `ttl` (see the module docstring)."""
    if not isinstance(deps, RunDeps):
        return ttl
    identity = deps.identity
    human = identity.parent_run_id is None and identity.principal.kind is PrincipalKind.USER
    return ttl if human else MACHINE_TTL


def conversation_of(identity: RunIdentity) -> str:
    """The conversation a run's requests belong to, for the cache: its session, or a child run's own run (a child has
    its own instructions and history, so its own prefix)."""
    return identity.session_id if identity.parent_run_id is None else f"run:{identity.run_id}"


def conversation_key(identity: RunIdentity) -> str:
    """reference's `conv:<id>` key for the run's conversation (`conversation_of`), its id a digest of the client, the
    tenant and the conversation, so no internal name reaches the provider and two tenants never share a key."""
    principal = identity.principal
    raw = "\0".join((principal.client_id, principal.tenant_id, conversation_of(identity)))
    return "conv:" + hashlib.blake2b(raw.encode("utf-8"), digest_size=16).hexdigest()


def cache_settings(ttl: CacheTtl | None) -> ModelSettings:
    """The system marker's setting for markers with `ttl` (`anthropic_cache_instructions`), or none."""
    return cast(ModelSettings, {} if ttl is None else AnthropicModelSettings(anthropic_cache_instructions=ttl))


# Ported from hermes-agent@0a374d167 agent/prompt_caching.py:apply_anthropic_cache_control (L316-335: the
# last `4 - used` messages that can carry a marker, each replaced by a marked copy in a new list), with
# changes: the messages are PydanticAI's, so a marker is a `CachePoint` part after the part it marks; only
# requests carry one; and only a history part is marked, never what a request copy added after it.
def with_cache_points(
    messages: Sequence[ModelMessage], ttl: CacheTtl, history: Sequence[ModelMessage] | None
) -> list[ModelMessage]:
    """A new list of `messages` in which each of the `MESSAGE_MARKERS` newest requests that holds a
    history part that can carry a marker is a copy with a `CachePoint(ttl)` right after that part (its
    last one). `history` is the run's stored messages, whose parts are the history; None counts every
    part as history. Neither `messages` nor any message in it is changed."""
    stored = None if history is None else _History(history)
    marked = list(messages)
    left = MESSAGE_MARKERS
    for index in range(len(marked) - 1, -1, -1):
        message = marked[index]
        if left == 0:
            break
        if not isinstance(message, ModelRequest):
            continue
        at = _last_markable(message.parts, stored)
        if at is None:
            continue
        parts = list(message.parts)
        parts.insert(at + 1, UserPromptPart(content=[CachePoint(ttl=ttl)]))
        marked[index] = replace(message, parts=parts)
        left -= 1
    return marked


class _History:
    """The parts of the run's stored messages, by identity, and the call IDs of their tool results: a result
    the request tail labelled or made canonical (`context/tail.py:labelled`, 02.99; gap 3 of the cache audit) is a
    copy of a stored one, the same call's result in the same place, so it is history too."""

    def __init__(self, history: Sequence[ModelMessage]) -> None:
        parts = [part for message in history for part in message.parts]
        self._ids = {id(part) for part in parts}
        self._results = {part.tool_call_id for part in parts if isinstance(part, ToolReturnPart)}
        # What a stored request stated (its record, `events/stated.py`) is rendered by the request tail as user parts at
        # its end, the same text on every request, so it is history too, and the newest message's marker covers it
        self._stated = {text for message in history for text in stated_texts(message)}

    def __contains__(self, part: ModelRequestPart) -> bool:
        if isinstance(part, UserPromptPart) and isinstance(part.content, str) and part.content in self._stated:
            return True
        return id(part) in self._ids or (isinstance(part, ToolReturnPart) and part.tool_call_id in self._results)


def _last_markable(parts: Sequence[ModelRequestPart], stored: _History | None) -> int | None:
    """The index of the last history part in `parts` that becomes a block that can carry a marker: a
    tool result, a retry, or a user text that is not empty (`models/anthropic.py:_map_message`
    L1229-1312, `_map_user_prompt` L1892-1903; the types of `_add_cache_control_to_last_param` L1816).
    A system prompt part becomes no message block, so it cannot."""
    for index in range(len(parts) - 1, -1, -1):
        part = parts[index]
        if stored is not None and part not in stored:
            continue
        if isinstance(part, (ToolReturnPart, RetryPromptPart)):
            return index
        if isinstance(part, UserPromptPart):
            last = part.content if isinstance(part.content, str) else (part.content[-1] if part.content else None)
            if isinstance(last, str) and last:
                return index
    return None


class CacheMarkers(WrapperModel):
    """An Anthropic-wire provider model that sends its own cache markers (see the module docstring).
    `ttl` is their TTL, None for none: then it sends no marker, whatever cache keys the run's settings
    hold."""

    def __init__(self, wrapped: Model, ttl: CacheTtl | None) -> None:
        super().__init__(wrapped)
        self.ttl: CacheTtl | None = ttl

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        run = guarded_run()
        return await self.wrapped.request(
            self._marked(messages, run), self._own(model_settings, run), model_request_parameters
        )

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        run = guarded_run()
        async with self.wrapped.request_stream(
            self._marked(messages, run), self._own(model_settings, run), model_request_parameters, run_context
        ) as streamed:
            yield streamed

    def _ttl(self, run: RunContext[Any] | None) -> CacheTtl | None:
        """This request's TTL: the model's, or `5m` for a machine-paced run (`run_ttl`)."""
        return None if self.ttl is None else run_ttl(self.ttl, None if run is None else run.deps)

    def _own(self, model_settings: ModelSettings | None, run: RunContext[Any] | None) -> ModelSettings:
        """`model_settings` with this model's cache keys in place of any it holds."""
        kept = {key: value for key, value in (model_settings or {}).items() if not key.startswith("anthropic_cache")}
        return cast(ModelSettings, {**kept, **cache_settings(self._ttl(run))})

    def _marked(self, messages: list[ModelMessage], run: RunContext[Any] | None) -> list[ModelMessage]:
        ttl = self._ttl(run)
        if ttl is None:
            return messages
        return with_cache_points(messages, ttl, None if run is None else run.messages)


class CacheKey(WrapperModel):
    """An OpenAI-wire provider model that sends its run's conversation key as `prompt_cache_key` on every request
    (`openai_prompt_cache_key`, pydantic_ai 1.107.1 `models/openai.py:OpenAIChatModelSettings` L554 and
    `_completions_create` L1032; reference's key, see `sends_cache_key`), in place of any the run's settings hold. With no
    governed run (a direct call of the provider model) it sends none."""

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        return await self.wrapped.request(messages, self._keyed(model_settings), model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        async with self.wrapped.request_stream(
            messages, self._keyed(model_settings), model_request_parameters, run_context
        ) as streamed:
            yield streamed

    def _keyed(self, model_settings: ModelSettings | None) -> ModelSettings | None:
        run = guarded_run()
        if run is None or not isinstance(run.deps, RunDeps):
            return model_settings
        return cast(ModelSettings, {**(model_settings or {}), "openai_prompt_cache_key": conversation_key(run.deps.identity)})
