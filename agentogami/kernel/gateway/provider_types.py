"""Provider types: the thinking each model gets back (work item 02.57; gateway-budget.md section 5 row 02.57 L74; design section 4.5; 02.57b: ).

A provider model's type is decided once, at build, from what the deploy file says: its wire, its model's
name, its provider's `server`, the host of its provider's `base_url` and its own `reasoning_echo` opt-in
(`provider_type`). There is no network probe. Hermes keys the same rules on the model's family and the endpoint
(hermes-agent@0a374d167); here the endpoint is the deploy file's `server`, plus the `base_url`'s host for the
reasoning echo only (Hermes's echo table names the Kimi, DeepSeek and MiMo hosts). The kernel still
picks no provider: it knows a wire quirk of named hosts, as it already knows the `deepseek` and `mimo`
families by name.

What each type gets back of the stored history's thinking. The rule is the request's: the stored
history keeps each part as the SDK made it, and each model sends its own copy, so a fallback of another
type (02.52) applies its own rule to the same history.

- `claude`: a Claude model. On the anthropic wire its own signed blocks go back byte for byte, the
  redacted ones included: the SDK replays a `ThinkingPart` from its own provider that has a signature
  (pydantic_ai 1.107.1 `models/anthropic.py:_map_message` L1349-1365). Any other thinking part is
  dropped (`ThinkingReplay`), where the SDK would send its text in thinking tags (L1368-1375): an
  unsigned block (a stream cut before its signature) and another type's reasoning. Hermes keeps the
  signed blocks on the vendor's API and drops all thinking through a third-party gateway
  (`agent/anthropic_message_convert.py:_manage_thinking_signatures` L573-602,
  `agent/anthropic_thinking_policy.py:anthropic_thinking_route` L60-69); replays them unchanged.
- `openai`, `gemini`, `local`, and `claude` on the openai wire: no thinking goes back, theirs or
  another's. Chat Completions has no field for a signed block, and a strict endpoint rejects
  `reasoning_content` (Hermes `agent/message_sanitization.py:apply_reasoning_content_policy` L698-703,
  the strict side). The model's profile says so: `openai_chat_send_back_thinking_parts=False`, on which
  the SDK's mapper drops the part (`models/openai.py:_map_response_thinking_part` L1365-1399: no branch
  for False; `profiles/openai.py` L75-90), where its default `auto` sends the model's own back in its
  field and any other as tags in the text. OpenAI's own reasoning goes back only as the Responses API's
  encrypted item (Hermes `agent/codex_responses_adapter.py:_replay_reasoning_items` L407-445), a wire
  not built here.
- `gemini`, also: a Gemini model's tool call carries `extra_content.thought_signature`, which it must get
  back on that call. The SDK keeps no `extra_content` (`_process_response` L1111-1122, `_map_tool_call`
  L1488-1494), so `GeminiChatModel` keeps it in the call's `provider_details`, from a response and from
  a stream, and sends it back when it holds a signature. Another model sends it to no one: the SDK's
  `_map_tool_call` reads no `provider_details` (Hermes strips it for a non-Gemini model,
  `agent/transports/chat_completions.py:ChatCompletionsTransport.convert_messages` L448-459).
- `reasoning_content`: a model in thinking mode that answers 400 when an assistant turn comes back without
  `reasoning_content`. Hermes's echo table says which (`agent/message_sanitization.py:_REASONING_ECHO_RULES`
  L592-598): DeepSeek and MiMo by the model's name; Kimi, DeepSeek and MiMo by the `base_url`'s host (Kimi
  is host-driven on purpose, since an aggregator that re-exports a Kimi model rejects the echo, L586-587);
  and any other model the deploy file opts in with `reasoning_echo` (Hermes's `model.reasoning_echo`,
  `agent/reasoning_params.py:_reasoning_echo_opt_in` L175-178, additive only). Qwen has no row, nor has Kimi by
  name: on a gateway they get nothing back, as every model the table does not name. Reasoning in
  that field from this wire goes back in it, verbatim (the SDK's `auto`, as Hermes keeps an existing
  `reasoning_content`, L714-716), and every turn that kept none gets the pad `" "` (`ThinkingReplay`): a
  tool-call turn whose reasoning came back empty, which the SDK keeps no part for (`_process_thinking`
  L1164-1165, `OpenAIStreamedResponse._map_thinking_delta` L3321-3322), and a turn of another type, whose
  thinking is dropped, not sent.
- `local`: a model on an Ollama or vLLM server. Its `<think>` block is reasoning, never text: the SDK
  splits it out of a whole response (`_process_response` L1106-1110) but out of a stream only when each
  tag arrives as a delta of its own (`_parts_manager.py:ModelResponsePartsManager.handle_text_delta`
  L169, L182), so `LocalChatModel`'s stream splits its whole content again at its end, as the response
  path does. A reasoning tag that opens a line and is never closed (a reply cut in its reasoning) makes
  the rest of the content thinking, on both paths, where the SDK keeps it as text without its tag
  (`_thinking_part.py:split_content_into_text_and_thinking` L24-27); Hermes's rule and tag names
  (`_split_local`). Hermes strips the block at storage (`agent/chat_completion_helpers.py:
  _assistant_content_for_storage` L1608-1618); here it is kept as a thinking part, which goes back to
  no one. Its chat template may accept one system message, the first, and answer HTTP 400 to any other (Qwen's does), so
  the leading ones go as one (the SDK's `openai_chat_supports_multiple_system_messages=False`) and a later one goes as
  the user's side of its turn (`LocalChatModel._map_messages`). No tool goes marked `strict`: one such mark
  makes vLLM hold every tool's call to a grammar (`tool_parsers/structural_tag_registry.py:resolve_tool_strictness`),
  and xgrammar's for Qwen refuses the call without arguments as the model writes it, so the model invents an argument.
  Dispatch checks every argument itself.

A provider that rejects a replayed thinking block's signature gets the request once more without the
signed thinking (`without_signed_thinking`; the gateway's one-shot repair, `model.py`).

Ollama's window: the engine cannot set it. Ollama's OpenAI-compatible endpoint, the one the `local` type talks to,
ignores a request's `options.num_ctx` (`ollama_context.py` says where that is documented), and runs a model with the
server's own context, 4,096 tokens on a machine under 24 GiB of VRAM unless it is configured. The model's `window` in
the deploy file is what Ollama must be set up to give it; the connection test reads what it gave (`ollama_context`).

The cache-write count (work item 02.66 part 2). pydantic_ai 1.107.1 never reads a cache-write count on
the openai wire: `models/openai.py:_map_usage` (L4223-4261) maps `prompt_tokens`, `cached_tokens` and
`completion_tokens` only, so a call that wrote to the cache would settle those tokens at the fresh input rate (the
Anthropic wire's same call settles at the file's write rate). Every class built on the openai wire is a
`_CacheWriteChatModel` and streams a `_CacheWriteStream` (`GeminiChatModel` and `LocalChatModel`, and their streams,
extend them; `chat_model` builds no plain `OpenAIChatModel`): they override `_map_usage`, the SDK's own hook on the
response and on each streamed chunk (private: pinned in `tests/contracts/test_sdk_pins.py`, A.1 provider types
(02.66), with a seam test), and set `RequestUsage.cache_write_tokens` from the provider's usage. `input_tokens` is never
touched: the openai wire's `prompt_tokens` already holds the cached tokens and the written ones, and `pricing.usage_cost`
takes both off it. The fields read are Hermes's (`agent/usage_pricing.py:_CHAT_USAGE_SHAPE` L600-603), the first that
holds a count winning, then the legacy reader's own field (`_cache_creation_input_tokens`, which a gateway fronting an
Anthropic model puts beside the counts: agentogami `providers/openai_compat.py:_cache_write_tokens` L113-123; whether
anthropic does is for 02.55's recorded live run to show); a value that is not a non-negative whole number is not read
(a bool is not a count).

One request, one user turn (model-gap review 2026-11-29, 2.1). The request tail appends what a request states (the
reply-language line, the date, a client's volatile sections, `context/tail.py`) as user parts after the person's message, in
the same `ModelRequest`. The anthropic wire sends a request's parts as one user turn of several blocks; the SDK's Chat
Completions mapper sends each user part as a user message of its own (`models/openai.py:_map_user_message` L1526-1561), so a
model on the openai wire saw the note as the person's latest message and the person's own as the one before, and passed the
reserved file reference `message-1` for data pasted in the latest one. `_CacheWriteChatModel._map_user_message`
joins each run of user messages one request makes into one: texts with a blank line between them, as Hermes adds its turn
context to the user message's content, and content that is already a list of parts (a file) with the text as one more part.
A tool message breaks the run, so the tool results stay where the SDK put them and the note comes after them, as one user
message. The join is the same for every request, so the bytes of an earlier request stay the same on every later one.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Literal, TypeAlias, cast
from urllib.parse import ParseResult, urlparse

from openai.types import chat
from openai.types.chat import chat_completion_chunk
from openai.types.chat.chat_completion_message_function_tool_call import ChatCompletionMessageFunctionToolCall
from openai.types.chat.chat_completion_message_function_tool_call_param import (
    ChatCompletionMessageFunctionToolCallParam,
)
from pydantic_ai import RunContext
from pydantic_ai._thinking_part import split_content_into_text_and_thinking
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelResponsePart,
    ModelResponseStreamEvent,
    TextPart,
    ThinkingPart,
    ToolCallPart,
)
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIStreamedResponse
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.profiles.anthropic import AnthropicModelProfile, anthropic_model_profile
from pydantic_ai.profiles.openai import OpenAIModelProfile, openai_model_profile
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

__all__ = [
    "REASONING_PAD",
    "GeminiChatModel",
    "LocalChatModel",
    "ProviderType",
    "Server",
    "THINKING_LEVELS",
    "ThinkingLevel",
    "ThinkingRefused",
    "ThinkingReplay",
    "base_url_host_matches",
    "base_url_hostname",
    "chat_model",
    "matches_reasoning_echo_family",
    "needs_reasoning_echo",
    "provider_type",
    "reasoning_echo_family",
    "thinking_off_settings",
    "thinking_settings",
    "without_signed_thinking",
]

Server: TypeAlias = Literal["gateway", "ollama", "vllm"]
"""What serves a provider's wire: a gateway (anthropic, the default) or a local server."""
ProviderType: TypeAlias = Literal["claude", "openai", "gemini", "reasoning_content", "local"]
"""A provider model's type: which thinking it gets back (see the module docstring)."""

REASONING_FIELD = "reasoning_content"
"""The field a `reasoning_content` model's reasoning comes and goes back in (the SDK's part `id`)."""
REASONING_PAD = " "
"""The pad of a turn that kept no reasoning: `""` is refused too (Hermes, DeepSeek V4, #17341)."""


# Ported from hermes-agent@0a374d167 agent/transports/chat_completions.py:_model_consumes_thought_signature
# (L250-256).
def _model_consumes_thought_signature(model: Any) -> bool:
    """True for Gemini-family targets, which require tool-call ``extra_content`` (thought_signature) replay."""
    m = str(model or "").lower()
    return "gemini" in m or "gemma" in m


# Ported from hermes-agent@0a374d167 utils.py:_parse_base_url (L668-671), _hostname_of (L674-675),
# base_url_hostname (L678-685) and base_url_host_matches (L721-729).
def _parse_base_url(base_url: str) -> ParseResult | None:
    """``urlparse`` that tolerates a bare ``host[:port][/path]`` (no scheme)."""
    raw = (base_url or "").strip()
    return urlparse(raw if "://" in raw else f"//{raw}") if raw else None


def _hostname_of(parsed: ParseResult | None) -> str:
    return (parsed.hostname or "").lower().rstrip(".") if parsed else ""


def base_url_hostname(base_url: str) -> str:
    """Lowercased hostname for a base URL, or ``""`` if absent.

    Compare exact hostnames against provider hosts instead of substring-matching the raw URL:
    ``https://api.openai.com.example/v1`` or ``https://proxy.test/api.openai.com/v1`` would
    otherwise pass as native endpoints and mis-route api_mode and auth.
    """
    return _hostname_of(_parse_base_url(base_url))


def base_url_host_matches(base_url: str, domain: str) -> bool:
    """True when the base URL's hostname is ``domain`` or a subdomain.

    Safer than ``domain in base_url`` (``evil.com/moonshot.ai`` / ``moonshot.ai.evil`` must not
    match). Accepts bare hosts, full URLs, and URLs with paths.
    """
    hostname = base_url_hostname(base_url)
    domain = (domain or "").strip().lower().rstrip(".")
    return bool(hostname and domain) and (hostname == domain or hostname.endswith("." + domain))


# Ported from hermes-agent@0a374d167 agent/message_sanitization.py:_REASONING_ECHO_RULES (L592-597),
# _REASONING_ECHO_RULE_BY_FAMILY (L598), matches_reasoning_echo_family (L601-611), reasoning_echo_family
# (L614-618) and needs_reasoning_echo (L621-623), with changes: Hermes's two provider columns (the exact
# provider IDs `kimi-coding`, `kimi-coding-cn`, `deepseek`, `xiaomi`) are left out, and the functions take no
# provider. Those are Hermes's provider-registry IDs; the deploy file's provider name is the admin's own
# label, so the rule keys on the model's substrings and the base URL's host only.
# Require side (echo-back enforced; replays 400 without the field): the families below. Kimi is host-driven
# on purpose (aggregators re-exporting kimi models reject the echo, `message_sanitization.py` L586-587), so it
# has no model substring; DeepSeek V4 rejects empty-string pads, hence the " " pad (#17341). Strict side
# (400/422 "Extra inputs are not permitted"): everyone else; the key is not sent at all.
_REASONING_ECHO_RULES: tuple = (
    # (family, model substrings (lowered), hosts)
    ("kimi", (), ("api.kimi.com", "moonshot.ai", "moonshot.cn")),
    ("deepseek", ("deepseek",), ("api.deepseek.com",)),
    ("mimo", ("mimo",), ("api.xiaomimimo.com", "xiaomimimo.com")),
)
_REASONING_ECHO_RULE_BY_FAMILY = {rule[0]: rule for rule in _REASONING_ECHO_RULES}


def matches_reasoning_echo_family(family: str, model: Any, base_url: Any) -> bool:
    """True when (model, base_url) matches one echo-back family (families can overlap;
    membership is tested independently). Raises KeyError for an unknown family."""
    _, model_subs, hosts = _REASONING_ECHO_RULE_BY_FAMILY[family]
    model_lower = (model or "").lower()
    return any(sub in model_lower for sub in model_subs) or any(base_url_host_matches(base_url, host) for host in hosts)


def reasoning_echo_family(model: Any, base_url: Any) -> "str | None":
    """``"kimi"`` / ``"deepseek"`` / ``"mimo"`` (first match in table order) when the
    endpoint enforces reasoning_content echo-back, else ``None`` (strip side)."""
    families = (rule[0] for rule in _REASONING_ECHO_RULES)
    return next((f for f in families if matches_reasoning_echo_family(f, model, base_url)), None)


def needs_reasoning_echo(model: Any, base_url: Any) -> bool:
    """True when the endpoint requires reasoning_content echo-back."""
    return reasoning_echo_family(model, base_url) is not None


def provider_type(
    wire: str, model_name: str, server: Server, base_url: str, reasoning_echo: bool = False
) -> ProviderType:
    """The type of the model `model_name` on `wire`, served by `server` at `base_url`: a local server's model is
    `local`; then a Claude model, by its wire or its name, so a Claude model on the openai wire too; then
    Gemini; then `reasoning_content` when Hermes's echo table matches the model's name or the base URL's host,
    or when the deploy file opts the model in (`reasoning_echo`: Hermes's `model.reasoning_echo`, additive only,
    `agent/reasoning_params.py:_needs_thinking_reasoning_pad` L170-171); any other is `openai`."""
    if server != "gateway":
        return "local"
    model = model_name.lower()
    # Hermes's Claude test: agent/anthropic_thinking_policy.py:model_preserves_prior_thinking (L51).
    if wire == "anthropic" or "claude" in model:
        return "claude"
    if wire == "gemini" or _model_consumes_thought_signature(model):
        return "gemini"
    if needs_reasoning_echo(model, base_url) or reasoning_echo:
        return "reasoning_content"
    return "openai"


# P19 (live gate 8). Ported from hermes-agent@0a374d16 agent/anthropic_adapter.py:_thinking_kwargs (its `enabled is
# False` branch: "Adaptive models think by DEFAULT, so omitting the parameter is not a disable") and
# _accepts_thinking_disable with _LEGACY_MANUAL_THINKING_CLAUDE_SUBSTRINGS and _MANDATORY_THINKING_CLAUDE_SUBSTRINGS
# (L90-104, L183-197), with changes: the current families' rules from Anthropic's model notes (Claude Opus 5.5 and
# Claude Fable/Mythos answer 400 on a disable, so they keep the omission; Claude Sonnet 5.5 answers 400 on `disabled`
# and turns thinking off with `between_tools`; Claude Haiku 5.5 accepts `disabled` at its default effort), and the
# anthropic wire only. Hermes's rule stands: a family missing from the mandatory list answers 400 on every request,
# a spurious entry only leaves thinking on.
_LEGACY_MANUAL_THINKING = (
    "claude-3", "claude-opus-4-0", "claude-opus-4-1", "claude-opus-4-5", "claude-sonnet-4-0", "claude-sonnet-4-5",
    "claude-haiku-4-5", "claude-opus-4-2025", "claude-sonnet-4-2025",
)
_MANDATORY_THINKING = ("claude-fable", "claude-mythos", "claude-opus-5-5")
_BETWEEN_TOOLS_OFF = ("claude-sonnet-5-5",)


ThinkingLevel: TypeAlias = Literal["off", "low", "medium", "high"]
"""A model role's thinking level, from `deploy/<env>.thinking.yaml` (`hosts/thinking_levels.py`) (unset: the provider's default, nothing sent)."""
THINKING_LEVELS: tuple[ThinkingLevel, ...] = ("off", "low", "medium", "high")

# Claude families that take an effort level (`output_config.effort`) with adaptive thinking beyond the ones the pinned
# SDK's profile names (`profiles/anthropic.py:anthropic_model_profile`, `anthropic_supports_effort`: Fable and Mythos 5, Opus
# 4.5 to 4.8, Sonnet 4.6), which predates them: the 5.x families of P19's model notes ("Claude Haiku 5.5 accepts `disabled` at
# its default effort"). A family missing here is refused a level, never sent one it may reject (`thinking_settings`).
_EFFORT_FAMILIES = ("claude-opus-5", "claude-sonnet-5", "claude-haiku-5")


class ThinkingRefused(ValueError):
    """A thinking level the model's wire or family cannot take, refused when the model is built (compose time), with a
    plain sentence; nothing is sent."""


def thinking_settings(
    wire: str, model_name: str, level: ThinkingLevel, kind: ProviderType | None = None, *, where_possible: bool = False
) -> ModelSettings:
    """The setting that sends `level` to `model_name` on `wire` (`kind`, its provider type, `provider_type`'s; None: read
    from the wire and the name on the gateway), or `ThinkingRefused` when the wire or the model cannot take it.
    `where_possible` (the judge's and the summarizer's `thinking_off`, P19) answers no setting where a strict level is refused.

    - the anthropic wire, a Claude model: `off` is P19's rule, `{"type": "disabled"}`, or `{"type": "between_tools"}` for Sonnet
      5.5 (400 on `disabled`), or nothing for a legacy model whose thinking is off when omitted; a family that always thinks is
      refused. `low`, `medium`, `high` are adaptive thinking at that effort, `anthropic_thinking={"type": "adaptive"}` and
      `anthropic_effort=<level>` (`output_config.effort`: the SDK's `BetaThinkingConfigAdaptiveParam` and `AnthropicEffort`;
      the SDK's own translation of a unified level, `AnthropicModel._translate_thinking` and `_build_output_config`), for a
      family that takes an effort (the SDK's profile, or `_EFFORT_FAMILIES`); a legacy model, which takes a token budget, and
      any other family are refused;
    - the openai wire, a model typed `openai`: `openai_reasoning_effort` (the SDK's `ReasoningEffort`), `none` for `off`, where
      the SDK's profile (`profiles/openai.py:openai_model_profile`) says the model reasons (`openai_supports_reasoning`) and,
      for `off`, takes `none` (`openai_supports_reasoning_effort_none`, GPT-5.1 and later); any other is refused;
    - any other model (a non-Claude model on the anthropic wire; a Claude, Gemini, `reasoning_content` or local model on the
      openai wire): refused, since no setting of theirs is known here."""
    name = model_name.lower().replace(".", "-")
    if kind is None:
        kind = provider_type(wire, model_name, "gateway", "")
    try:
        return _thinking_settings(wire, model_name, name, level, kind)
    except ThinkingRefused:
        if where_possible:
            return ModelSettings()
        raise


def _thinking_settings(wire: str, model_name: str, name: str, level: ThinkingLevel, kind: ProviderType) -> ModelSettings:
    said = f"thinking level {level!r} for {model_name} on the {wire} wire"
    if level not in THINKING_LEVELS:
        raise ThinkingRefused(f"{said}: the levels are {', '.join(THINKING_LEVELS)}")
    if wire == "anthropic":
        if "claude" not in name:
            raise ThinkingRefused(f"{said}: only a Claude model takes a thinking level on the anthropic wire")
        legacy = any(family in name for family in _LEGACY_MANUAL_THINKING)
        if level == "off":
            if any(family in name for family in _MANDATORY_THINKING):
                raise ThinkingRefused(f"{said}: this model always thinks, so its thinking cannot be turned off")
            if legacy:
                return ModelSettings()   # its thinking is off when no setting is sent
            off = "between_tools" if any(family in name for family in _BETWEEN_TOOLS_OFF) else "disabled"
            return ModelSettings(anthropic_thinking={"type": off})  # type: ignore[typeddict-item]
        if legacy:
            raise ThinkingRefused(f"{said}: this model takes a thinking budget in tokens, not a level")
        profile = AnthropicModelProfile.from_profile(anthropic_model_profile(name.rsplit("/", 1)[-1]))
        if not (profile.anthropic_supports_effort or any(family in name for family in _EFFORT_FAMILIES)):
            raise ThinkingRefused(f"{said}: no effort level is known for this model")
        return ModelSettings(anthropic_thinking={"type": "adaptive"}, anthropic_effort=level)  # type: ignore[typeddict-unknown-key]
    if wire == "gemini":
        if "gemini" not in name:
            raise ThinkingRefused(f"{said}: only a Gemini model takes a thinking level on the gemini wire")
        if level == "off":
            if "gemini-2-5-pro" in name or ("gemini-3" in name and "pro" in name):
                raise ThinkingRefused(f"{said}: this model always thinks, so its thinking cannot be turned off")
            if "gemini-2-5" in name or "gemini-3" in name:
                return ModelSettings(google_thinking_config={"thinking_budget": 0})  # type: ignore[typeddict-unknown-key]
            return ModelSettings()
        if "gemini-3" in name:
            return ModelSettings(
                google_thinking_config={"include_thoughts": True, "thinking_level": level.upper()}  # type: ignore[typeddict-unknown-key]
            )
        if "gemini-2-5" in name:
            budgets = {"low": 1024, "medium": 4096, "high": 16384}
            return ModelSettings(
                google_thinking_config={"include_thoughts": True, "thinking_budget": budgets[level]}  # type: ignore[typeddict-unknown-key]
            )
        raise ThinkingRefused(f"{said}: no thinking level is known for this model")
    if kind != "openai":
        raise ThinkingRefused(f"{said}: no thinking setting is known for a {kind} model on this wire")
    profile = OpenAIModelProfile.from_profile(openai_model_profile(model_name.rsplit("/", 1)[-1]))
    if not profile.openai_supports_reasoning:
        raise ThinkingRefused(f"{said}: this model takes no reasoning effort")
    if level == "off":
        if not profile.openai_supports_reasoning_effort_none:
            raise ThinkingRefused(f"{said}: this model cannot turn its reasoning off")
        return ModelSettings(openai_reasoning_effort="none")  # type: ignore[typeddict-unknown-key]
    return ModelSettings(openai_reasoning_effort=level)  # type: ignore[typeddict-unknown-key]


def thinking_off_settings(wire: str, model_name: str) -> ModelSettings:
    """The setting that turns a model's own thinking off where its wire and family allow it (an evaluation judge needs
    none), or none: a model off the anthropic/gemini wires, a non-Claude/Gemini model, a legacy one whose thinking is
    already off when omitted, and a family whose thinking cannot be turned off."""
    if wire not in ("anthropic", "gemini"):
        return ModelSettings()
    return thinking_settings(wire, model_name, "off", where_possible=True)


# Ported from hermes-agent@0a374d167 agent/usage_pricing.py:_usage_field (L355-370) and _first_nonzero (L373-375),
# with changes: a value that is not a non-negative whole number is not read, where Hermes coerces it (`int(obj or 0)`
# reads `True` as 1, `"2000"` as 2000 and 2000.5 as 2000): the legacy reader's rule (agentogami
# `providers/openai_compat.py:_cache_write_tokens` L113-123, "a bool is not a count"). A hop that is absent or null ends
# the path at 0.
def _usage_count(obj: Any, *path: str) -> int:
    """The count at `obj.<path[0]>.<path[1]>...`, or 0. Hops read mappings and attribute objects alike (the OpenAI SDK's
    usage models keep a field they do not declare as an attribute)."""
    for hop in path:
        if obj is None:
            return 0
        obj = obj.get(hop) if isinstance(obj, dict) else getattr(obj, hop, None)
    return obj if isinstance(obj, int) and not isinstance(obj, bool) and obj > 0 else 0


# Ported from hermes-agent@0a374d167 agent/usage_pricing.py:_CHAT_USAGE_SHAPE (L597-603, the 4th tuple: where an
# OpenAI-compatible provider reports the cache-write count; the first path that holds one wins), with changes: the
# legacy reader's field `_cache_creation_input_tokens` (agentogami `providers/openai_compat.py:_cache_write_tokens`) is
# read last. reference's `cached_creation_tokens` (reference-app backend/app/services/openai_usage_model.py:
# _inject_cache_write) is not read: no legacy case or reference test of ours reports it.
_CACHE_WRITE_PATHS: tuple[tuple[str, ...], ...] = (
    ("prompt_tokens_details", "cache_write_tokens"),
    ("prompt_tokens_details", "cache_creation_input_tokens"),
    ("cache_creation_input_tokens",),
    ("cache_write_tokens",),
    ("_cache_creation_input_tokens",),
)


def _cache_write_tokens(usage: Any) -> int:
    """The cache-write count a provider's `usage` reports, or 0 (see the module docstring)."""
    return next((n for n in (_usage_count(usage, *path) for path in _CACHE_WRITE_PATHS) if n), 0)



# count is read by `_cache_write_tokens` (Hermes's fields, strict counts), not from the two fields reference accepts.
def _with_cache_write(response: Any, mapped: RequestUsage) -> RequestUsage:
    """`mapped`, the SDK's usage of `response` (a completion or a streamed chunk), with the provider's cache-write count
    copied into `cache_write_tokens`. Never touches `input_tokens`: OpenAI's `prompt_tokens` is the cache-INCLUSIVE
    total, and `pricing.usage_cost` takes the cache counts off it."""
    if mapped.cache_write_tokens:
        return mapped  # a release that maps the count itself: trust it
    written = _cache_write_tokens(getattr(response, "usage", None))
    if written:
        mapped.cache_write_tokens = written
    return mapped


class _CacheWriteChatModel(OpenAIChatModel):
    """A model on the openai wire that reads the provider's cache-write count and sends one request's user parts as one
    user message (see the module docstring). Every openai-wire class `chat_model` builds is this one or extends it."""

    def _map_usage(self, response: chat.ChatCompletion) -> RequestUsage:
        return _with_cache_write(response, super()._map_usage(response))

    async def _map_user_message(self, message: ModelRequest) -> AsyncIterator[chat.ChatCompletionMessageParam]:
        """The SDK's messages for `message`, each run of user messages in a row joined into one (`_one_user_turn`)."""
        held: chat.ChatCompletionUserMessageParam | None = None
        async for item in super()._map_user_message(message):
            if item["role"] == "user":
                held = item if held is None else _one_user_turn(held, item)
                continue
            if held is not None:
                yield held
                held = None
            yield item
        if held is not None:
            yield held

    @property
    def _streamed_response_cls(self) -> type[OpenAIStreamedResponse]:
        return _CacheWriteStream


def _one_user_turn(
    first: chat.ChatCompletionUserMessageParam, second: chat.ChatCompletionUserMessageParam
) -> chat.ChatCompletionUserMessageParam:
    """Two user messages of one request as one, `second`'s content after `first`'s: two texts joined by a blank line,
    otherwise one list of parts, a text becoming a text part (see the module docstring)."""
    # Pattern from hermes-agent@89a6e05d agent/turn_context.py:compose_user_api_content (L121-132): the turn's ephemeral
    # context rides in the user message's own content, `content + "\n\n" + injection`, and list content takes it as a text part.
    a, b = first["content"], second["content"]
    if isinstance(a, str) and isinstance(b, str):
        return chat.ChatCompletionUserMessageParam(role="user", content=f"{a}\n\n{b}")

    def parts(content: Any) -> list[Any]:
        return [chat.ChatCompletionContentPartTextParam(type="text", text=content)] if isinstance(content, str) else list(content)

    return chat.ChatCompletionUserMessageParam(role="user", content=[*parts(a), *parts(b)])


@dataclass
class _CacheWriteStream(OpenAIStreamedResponse):
    """The stream of a `_CacheWriteChatModel`: the SDK sums the usage of each chunk (`_get_event_iterator` L3229-3240),
    and the count is set on the chunk's own usage, so it is summed as the input is, once for the usage chunk."""

    def _map_usage(self, response: chat_completion_chunk.ChatCompletionChunk) -> RequestUsage:
        return _with_cache_write(response, super()._map_usage(response))


def chat_model(kind: ProviderType, model_name: str, provider: OpenAIProvider, settings: ModelSettings) -> Model:
    """The openai wire's model of type `kind` (see the module docstring)."""
    if kind == "reasoning_content":
        return ThinkingReplay(_CacheWriteChatModel(model_name, provider=provider, settings=settings), kind)
    profile = replace(
        OpenAIModelProfile.from_profile(provider.model_profile(model_name)), openai_chat_send_back_thinking_parts=False
    )
    if kind == "local":
        profile = replace(
            profile, openai_chat_supports_multiple_system_messages=False, openai_supports_strict_tool_definition=False
        )
    model_class = {"gemini": GeminiChatModel, "local": LocalChatModel}.get(kind, _CacheWriteChatModel)
    return model_class(model_name, provider=provider, profile=profile, settings=settings)


class ThinkingReplay(WrapperModel):
    """A provider model that sends a copy of the history holding only the thinking its type gets back:
    for `claude` on the anthropic wire, its own signed blocks; for `reasoning_content`, the reasoning in
    its field from this wire, and the pad on each turn with text or tool calls that kept none (see the
    module docstring). Requests are passed on as they are: they hold no thinking.

    "Its own" is the part's `provider_name`, which the SDK sets to the wire's name (`self.system`), so
    every model on a wire shares it: `"anthropic"` on the anthropic wire, `"openai"` on the openai one.
    So another `reasoning_content` model's reasoning from this wire goes back too (a fallback of the
    same wire, 02.52), as Hermes keeps an existing `reasoning_content` verbatim, whichever model made it
    (`agent/message_sanitization.py:apply_reasoning_content_policy` L714-716)."""

    def __init__(self, wrapped: Model, kind: ProviderType) -> None:
        super().__init__(wrapped)
        self.kind: ProviderType = kind

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        return await self.wrapped.request(self._replayed(messages), model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        async with self.wrapped.request_stream(
            self._replayed(messages), model_settings, model_request_parameters, run_context
        ) as streamed:
            yield streamed

    def _replayed(self, messages: list[ModelMessage]) -> list[ModelMessage]:
        """A new list of `messages` in which each response is a copy with this type's thinking only."""
        return [replace(m, parts=self._parts(m.parts)) if isinstance(m, ModelResponse) else m for m in messages]

    def _parts(self, parts: Sequence[ModelResponsePart]) -> list[ModelResponsePart]:
        kept = [part for part in parts if not isinstance(part, ThinkingPart) or self._kept(part)]
        if self.kind != "reasoning_content" or any(isinstance(part, ThinkingPart) for part in kept):
            return kept
        if not any(isinstance(part, (TextPart, ToolCallPart)) for part in kept):
            return kept  # nothing the SDK sends: no message (`_into_message_param` L1341-1342)
        # Ported from hermes-agent@0a374d167 agent/message_sanitization.py:apply_reasoning_content_policy
        # (L704-725: the require side; no `reasoning_content` on the turn, the pad " ") and
        # agent/chat_completion_helpers.py:build_assistant_message (L1685-1693: a tool-call turn without
        # reasoning, the pad), with changes: the pad is a thinking part in the request's copy, which the
        # SDK sends in its field (`auto`); and another type's reasoning is never promoted to the field
        # (Hermes promotes it on a turn without tool calls, L717-719): sends no thinking across types.
        pad = ThinkingPart(content=REASONING_PAD, id=REASONING_FIELD, provider_name=self.system)
        return [pad, *kept]

    def _kept(self, part: ThinkingPart) -> bool:
        if part.provider_name != self.system:
            return False
        if self.kind == "reasoning_content":
            return part.id == REASONING_FIELD and bool(part.content)
        # DECISION-NEEDED: Hermes strips all thinking on a third-party Anthropic endpoint, which anthropic is
        # (`anthropic_thinking_route` L60-69, `_manage_thinking_signatures` L597); replays Claude's signed
        # blocks unchanged. Built per the end-to-end phase's live run shows whether the gateway takes them.
        # Pattern from hermes-agent@0a374d167 agent/anthropic_message_convert.py:_keep_valid_thinking (L555-570:
        # a block is kept when it holds its signature, a redacted one its `data`, which pydantic_ai keeps as
        # the part's signature, `models/anthropic.py` L924-926) and `_replay_redacted_thinking` (L298-299:
        # none without `data`).
        return bool(part.signature)


def without_signed_thinking(messages: list[ModelMessage]) -> list[ModelMessage]:
    """A new list of `messages` in which each response is a copy without its signed thinking (the parts
    with a signature: Claude's signed blocks and its redacted ones), for the attempt after a provider
    rejected a thinking signature (the gateway's one-shot repair, `model.py`). The stored history is not
    changed: the copies are new objects."""
    # Pattern from hermes-agent@0a374d167 agent/anthropic_thinking_replay.py:strip_rejected_thinking
    # (L119-150: drop the thinking and redacted_thinking blocks, `_THINKING_TYPES` L30, from one request
    # copy; the canonical lists are never mutated) as remember_rejected_thinking calls it (L166-191), with
    # changes: every signed block goes, as Hermes's strip-all when it holds no fingerprint (L182-185); the
    # fingerprints it keeps for the rest of the session are not kept (a carry: per-session state).
    return [
        replace(m, parts=[p for p in m.parts if not (isinstance(p, ThinkingPart) and p.signature)])
        if isinstance(m, ModelResponse)
        else m
        for m in messages
    ]


def _attr_or_model_extra(obj: Any, name: str) -> Any:
    """``obj.<name>``, else the same key from pydantic ``model_extra`` (some SDKs park fields there)."""
    # Ported from hermes-agent@0a374d167 agent/transports/chat_completions.py:_attr_or_model_extra (L292-297).
    value = getattr(obj, name, None)
    if value is None and hasattr(obj, "model_extra"):
        value = (obj.model_extra if isinstance(obj.model_extra, dict) else {}).get(name)
    return value


def _dump_extra_content(extra: Any) -> Any:
    """Plain-dict form of a pydantic ``extra_content``; older pydantic lacks ``warnings=``, so retry without it."""
    # Ported from hermes-agent@0a374d167 agent/transports/chat_completions.py:_dump_extra_content (L300-310).
    if hasattr(extra, "model_dump"):
        for dump_kwargs in ({"warnings": False}, {}):
            try:
                return extra.model_dump(**dump_kwargs)
            except TypeError:
                continue
            except Exception:
                break
    return extra


def _has_replayable_thought_signature(extra_content: Any) -> bool:
    """Whether OpenRouter's Gemini sidecar contains a usable thought signature.

    Gemini accepts the signature either directly or under its ``google``
    namespace.  Replaying an empty or non-string value makes a multimodal
    request fail with ``Corrupted thought signature``; omit that sidecar while
    leaving the stored history untouched.
    """
    # Ported from hermes-agent@0a374d167 agent/transports/chat_completions.py:_has_replayable_thought_signature
    # (L275-290).
    if not isinstance(extra_content, dict):
        return False
    candidate = extra_content.get("thought_signature")
    google = extra_content.get("google")
    if candidate is None and isinstance(google, dict):
        candidate = google.get("thought_signature")
    return isinstance(candidate, str) and bool(candidate.strip())


def _extra_content_details(extra: Any) -> dict[str, Any] | None:
    """A tool call's `provider_details` holding its `extra_content`, or None when it has none."""
    return None if extra is None else {"extra_content": _dump_extra_content(extra)}


class GeminiChatModel(_CacheWriteChatModel):
    """A Gemini model on the openai wire: each tool call keeps its `extra_content` (the thought signature)
    in its `provider_details`, and gets it back when it holds a signature (see the module docstring)."""

    def _process_response(self, response: chat.ChatCompletion | str) -> ModelResponse:
        processed = super()._process_response(response)
        if isinstance(response, chat.ChatCompletion) and response.choices:
            # Pattern from hermes-agent@0a374d167 agent/chat_completion_helpers.py:_assistant_tool_call_dict
            # (L1658-1662: "Preserve extra_content (Gemini thought_signature) or Gemini 3 thinking models 400
            # on the next request"). The SDK made one `ToolCallPart` per function tool call, in order.
            message = response.choices[0].message
            calls = [c for c in message.tool_calls or [] if isinstance(c, ChatCompletionMessageFunctionToolCall)]
            parts = [part for part in processed.parts if isinstance(part, ToolCallPart)]
            for part, call in zip(parts, calls):
                details = _extra_content_details(_attr_or_model_extra(call, "extra_content"))
                if details is not None:
                    part.provider_name, part.provider_details = self.system, details
        return processed

    @property
    def _streamed_response_cls(self) -> type[OpenAIStreamedResponse]:
        return _GeminiStream

    @staticmethod
    def _map_tool_call(t: ToolCallPart) -> ChatCompletionMessageFunctionToolCallParam:
        param = OpenAIChatModel._map_tool_call(t)
        extra = (t.provider_details or {}).get("extra_content")
        # Hermes sends a Gemini model the sidecar only when it holds a signature
        # (agent/transports/chat_completions.py:_sanitize_message L424-427).
        if _has_replayable_thought_signature(extra):
            cast(dict[str, Any], param)["extra_content"] = extra
        return param


@dataclass
class _GeminiStream(_CacheWriteStream):
    """A Gemini model's stream: each tool call keeps the `extra_content` its delta carries."""

    def _map_tool_call_delta(self, choice: chat_completion_chunk.Choice) -> Iterable[ModelResponseStreamEvent]:
        # The SDK's own (pydantic_ai 1.107.1 `models/openai.py:OpenAIStreamedResponse._map_tool_call_delta`
        # L3357-3370), with the delta's `extra_content` in the call's `provider_details`. Pattern from
        # hermes-agent@0a374d167 agent/chat_completion_helpers.py (L2841-2845: the stream accumulator keeps
        # a tool-call delta's `extra_content`, from the attribute or `model_extra`).
        for dtc in choice.delta.tool_calls or []:
            details = _extra_content_details(_attr_or_model_extra(dtc, "extra_content"))
            maybe_event = self._parts_manager.handle_tool_call_delta(
                vendor_part_id=dtc.index,
                tool_name=dtc.function and dtc.function.name,
                args=dtc.function and dtc.function.arguments,
                tool_call_id=dtc.id,
                provider_name=None if details is None else self.provider_name,
                provider_details=details,
            )
            if maybe_event is not None:
                yield maybe_event


class LocalChatModel(_CacheWriteChatModel):
    """A model on a local server: a `<think>` block is reasoning, however a stream cut it into deltas, and
    so is a reasoning block never closed; and one system message is sent, the first (see the module docstring)."""

    async def _map_messages(
        self, messages: Sequence[ModelMessage], model_request_parameters: ModelRequestParameters, *,
        model_settings: ModelSettings | None = None,
    ) -> list[chat.ChatCompletionMessageParam]:
        first, *later = await super()._map_messages(messages, model_request_parameters, model_settings=model_settings)
        sent = [first]
        for item in later:
            if item["role"] == "system":
                item = chat.ChatCompletionUserMessageParam(role="user", content=cast(str, item["content"]))
            before = sent[-1]
            if item["role"] == "user" and before["role"] == "user":
                sent[-1] = _one_user_turn(before, item)
            else:
                sent.append(item)
        return sent

    def _process_response(self, response: chat.ChatCompletion | str) -> ModelResponse:
        processed = super()._process_response(response)
        if not isinstance(response, chat.ChatCompletion) or not response.choices:
            return processed
        content = response.choices[0].message.content or ""
        return _split_again(processed, content, self.profile.thinking_tags, self.system)

    @property
    def _streamed_response_cls(self) -> type[OpenAIStreamedResponse]:
        return _LocalStream


@dataclass
class _LocalStream(_CacheWriteStream):
    """A local model's stream: its content, whole, is split into text and thinking at its end."""

    _content: list[str] = field(default_factory=list, init=False)

    def _map_text_delta(self, choice: chat_completion_chunk.Choice) -> Iterable[ModelResponseStreamEvent]:
        if choice.delta.content:
            self._content.append(choice.delta.content)
        return super()._map_text_delta(choice)

    def get(self) -> ModelResponse:
        """The SDK's response, its parts from the content made again from the whole content, as the
        response path makes them (`_split_again`)."""
        return _split_again(
            super().get(), "".join(self._content), self._model_profile.thinking_tags, self.provider_name
        )


def _split_again(
    response: ModelResponse, content: str, thinking_tags: tuple[str, str], provider_name: str
) -> ModelResponse:
    """`response` with its parts from the content (its text, and thinking split from tags) made again
    from the whole `content` (`_split_local`), where the first one was, the thinking marked as the SDK
    marks it (`_process_response` L1106-1110). Every other part is the response's own object
    (`GovernedModel` renames the tool calls' IDs in place)."""
    from_content = [_from_content(part) for part in response.parts]
    if not content or not any(from_content):
        return response
    split = [
        replace(part, id="content", provider_name=provider_name) if isinstance(part, ThinkingPart) else part
        for part in _split_local(content, thinking_tags)
    ]
    at = from_content.index(True)
    rest = [part for part, made in zip(response.parts, from_content) if not made]
    return replace(response, parts=[*rest[:at], *split, *rest[at:]])


# Ported from hermes-agent@0a374d167 agent/think_scrubber.py:THINK_TAG_NAMES (L22-25).
# The one list of model reasoning tag names. Every surface that hides reasoning (this scrubber,
# the CLI stream filter, the gateway stream filter, the final-response regex stripper) binds to
# these; a tag added here is covered everywhere. Consumers match case-insensitively, so the
# literal tags are lowercase. The CJK names cover models (MiniMax-M3) that emit Chinese reasoning
# tags: 思考 (think), 反思 (reflect), 推理 (reason), 推敲 (deliberate).
THINK_TAG_NAMES: tuple[str, ...] = (
    "think", "thinking", "reasoning", "thought", "REASONING_SCRATCHPAD",
    "思考", "反思", "推理", "推敲",
)
# Ported from hermes-agent@0a374d167 agent/agent_runtime_helpers.py (L44-46: `_REASONING_BLOCK_PATTERNS`;
# L58-60: `_UNTERMINATED_REASONING_BLOCK_PATTERN`).
_REASONING_BLOCK_PATTERNS = tuple(
    re.compile(rf"<{name}>.*?</{name}>", re.DOTALL | re.IGNORECASE) for name in THINK_TAG_NAMES
)
_UNTERMINATED_REASONING_BLOCK_PATTERN = re.compile(
    rf'(?:^|\n)[ \t]*<(?:{"|".join(THINK_TAG_NAMES)})\b[^>]*>.*$', re.DOTALL | re.IGNORECASE
)


def _split_local(content: str, thinking_tags: tuple[str, str]) -> list[ThinkingPart | TextPart]:
    """A local model's `content` split into text and thinking: the SDK's split on the profile's tags,
    and a reasoning tag that opens a line and is never closed makes the rest of the content thinking (a
    reply cut in its reasoning, which the SDK keeps as text without its tag)."""
    # Ported from hermes-agent@0a374d167 agent/agent_runtime_helpers.py:strip_think_blocks (L747-755, its
    # order `_THINK_STRIP_PATTERNS` L736-743: closed pairs first, then the unterminated block), with
    # changes: the unterminated block is kept as a thinking part, not removed; the closed pairs are
    # blanked, not removed, so the match's place is the content's own, and those before the tag on its
    # line stay in the head.
    blanked = content
    for pattern in _REASONING_BLOCK_PATTERNS:
        blanked = pattern.sub(lambda m: " " * len(m.group()), blanked)
    unterminated = _UNTERMINATED_REASONING_BLOCK_PATTERN.search(blanked)
    if unterminated is None:
        return split_content_into_text_and_thinking(content, thinking_tags)
    tag = blanked.index("<", unterminated.start())
    head = content[: unterminated.start()] + content[unterminated.start() : tag].strip()
    reasoning = content[blanked.index(">", tag) + 1 :]
    return [*split_content_into_text_and_thinking(head, thinking_tags), ThinkingPart(content=reasoning)]


def _from_content(part: ModelResponsePart) -> bool:
    """Whether the stream made `part` from the content (`_map_text_delta` L3338-3355)."""
    return isinstance(part, TextPart) or (isinstance(part, ThinkingPart) and part.id == "content")
