"""Tool names on a wire that restricts them.

OpenAI's Chat Completions API, and the OpenAI-compatible gateways that copy its validation, refuse a whole request
when one function name falls outside `^[a-zA-Z0-9_-]{1,64}$` (live run 2026-11-23: HTTP 400 "Invalid 'tools[4].name'"
for `brain.build_agent`). Our tool names are wider: a `ToolSpec` name is any non-blank string, and the brain's
`brain.build_agent` has a dot. Anthropic's Messages API states the same rule for a tool's name (its tool-use reference:
"must match the regex `^[a-zA-Z0-9_-]{1,64}$`"). Some backends behind a gateway let a dotted name through, which is why
this wire was left alone at first; one that keeps the rule refuses the whole request (live run 2026-11-26: HTTP
400 "Invalid tool use format." for every designer request that offered `brain.build_agent`).

`ToolNames` wraps a provider model on either wire (`build._provider_model`) and, for each request:

- sends every name in its accepted form, `wire_name(name)`: an accepted name unchanged (so most requests are the
  same bytes as without it), any other with each refused character as `_`, shortened with a digest of the whole name
  when it is longer than 64. A pure function of the name, so a conversation's requests send the same names and the
  prompt cache keeps its prefix. It is applied to the request's tool definitions (function and output tools), to the
  `tool_choice` setting, and to the calls in the history the request replays;
- maps every call that comes back, in a response or in a stream's parts and events, from its wire name to the real
  name, before the governed model, dispatch, the records or a viewer see it. Only the names this request OFFERED are
  mapped back: a wire name that would map onto a tool the request did not offer (one only in the history, or one
  the run hides) stays as the model sent it, so the SDK treats it as a tool it does not know;
- refuses to send (`ToolNameCollision`, before anything goes out) when two offered names share a wire name, rather
  than guess which one a call meant. A name only in the history whose wire form an offered tool already holds is sent
  in its digest form instead, so a made-up name a model once sent never blocks a conversation.

A model that sends a real name itself (`brain.build_agent`) keeps it: it is not a wire name of anything, since no wire
name has a refused character.

Precedent: hermes-agent@0a374d167 agent/message_sanitization.py:coerce_tool_name (an accepted name is returned as it
is, "prompt-cache safe"; the others have refused characters as `_`, cut at 64) and tools/mcp_tool_schema.py:
mcp_prefixed_tool_name (a name over 64 is cut with an 8-hex sha256 suffix). Not copied: Hermes renames tools at
registration and coerces only replayed names; here the real name stays the platform's everywhere and only the wire sees
the other form, with the way back.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai._parts_manager import ModelResponsePartsManager
from pydantic_ai.messages import ModelMessage, ModelResponse, ModelResponseStreamEvent, PartStartEvent, ToolCallPart
from pydantic_ai.models import ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings, ToolOrOutput

ACCEPTED = re.compile(r"[A-Za-z0-9_-]{1,64}")
"""OpenAI's rule for a function name (its API reference: "a-z, A-Z, 0-9, or contain underscores and dashes, with a
maximum length of 64"); REFERENCE-PARAMETERS "tool name on the openai wire"."""
MAX_LENGTH = 64
DIGEST_HEX = 8
"""The digest suffix of a shortened name: Hermes's `_MCP_TOOL_NAME_HASH_LENGTH`."""
_REFUSED = re.compile(r"[^A-Za-z0-9_-]")


class ToolNameCollision(ValueError):
    """Two tools offered in one request would go on the wire under one name: nothing is sent."""


def wire_name(name: str) -> str:
    """`name` in the form the openai wire accepts (see the module docstring): unchanged when accepted."""
    if ACCEPTED.fullmatch(name):
        return name
    safe = _REFUSED.sub("_", name)
    if safe and len(safe) <= MAX_LENGTH:
        return safe
    return _digested(name, safe)


def _digested(name: str, safe: str) -> str:
    digest = hashlib.sha256(name.encode("utf-8", errors="replace")).hexdigest()[:DIGEST_HEX]
    return f"{(safe or 'tool')[:MAX_LENGTH - DIGEST_HEX - 1]}_{digest}"


@dataclass(frozen=True)
class _Names:
    """One request's names: `wire` for every name it sends, `real` back for the offered ones only."""

    wire: Mapping[str, str]
    real: Mapping[str, str]

    @property
    def unchanged(self) -> bool:
        return all(name == sent for name, sent in self.wire.items())

    def to_wire(self, name: str) -> str:
        return self.wire.get(name, name)

    def to_real(self, name: str) -> str:
        return self.real.get(name, name)


def _names(messages: Sequence[ModelMessage], parameters: ModelRequestParameters) -> _Names:
    wire: dict[str, str] = {}
    real: dict[str, str] = {}
    for tool in (*parameters.function_tools, *parameters.output_tools):
        sent = wire_name(tool.name)
        if real.get(sent, tool.name) != tool.name:
            raise ToolNameCollision(
                f"the tools {real[sent]!r} and {tool.name!r} would both be sent as {sent!r} on a wire that accepts only "
                "names of letters, digits, '_' and '-' (at most 64): rename one of them"
            )
        wire[tool.name], real[sent] = sent, tool.name
    taken = set(real)
    for message in messages:
        if isinstance(message, ModelResponse):
            for call in message.tool_calls:
                if call.tool_name not in wire:
                    sent = wire_name(call.tool_name)
                    if sent in taken:
                        sent = _digested(call.tool_name, _REFUSED.sub("_", call.tool_name))
                    wire[call.tool_name] = sent
                    taken.add(sent)
    return _Names(wire, real)


class ToolNames(WrapperModel):
    """An openai-wire provider model whose requests carry only accepted tool names (see the module docstring)."""

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        names = _names(messages, model_request_parameters)
        if names.unchanged:
            return await self.wrapped.request(messages, model_settings, model_request_parameters)
        response = await self.wrapped.request(
            _wire_messages(messages, names), _wire_settings(model_settings, names), _wire_parameters(model_request_parameters, names)
        )
        return replace(response, parts=[
            replace(part, tool_name=names.to_real(part.tool_name)) if isinstance(part, ToolCallPart) else part
            for part in response.parts
        ])

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        names = _names(messages, model_request_parameters)
        if names.unchanged:
            async with self.wrapped.request_stream(messages, model_settings, model_request_parameters, run_context) as streamed:
                yield streamed
            return
        async with self.wrapped.request_stream(
            _wire_messages(messages, names), _wire_settings(model_settings, names),
            _wire_parameters(model_request_parameters, names), run_context,
        ) as streamed:
            _read_in_real_names(streamed, names)
            yield streamed


def _wire_messages(messages: Sequence[ModelMessage], names: _Names) -> list[ModelMessage]:
    """A copy of the history whose replayed calls carry their wire names (the caller's messages are not changed)."""
    return [
        replace(message, parts=[
            replace(part, tool_name=names.to_wire(part.tool_name)) if isinstance(part, ToolCallPart) else part
            for part in message.parts
        ]) if isinstance(message, ModelResponse) and message.tool_calls else message
        for message in messages
    ]


def _wire_parameters(parameters: ModelRequestParameters, names: _Names) -> ModelRequestParameters:
    return replace(
        parameters,
        function_tools=[replace(tool, name=names.to_wire(tool.name)) for tool in parameters.function_tools],
        output_tools=[replace(tool, name=names.to_wire(tool.name)) for tool in parameters.output_tools],
    )


def _real_parameters(parameters: ModelRequestParameters, names: _Names) -> ModelRequestParameters:
    return replace(
        parameters,
        function_tools=[replace(tool, name=names.to_real(tool.name)) for tool in parameters.function_tools],
        output_tools=[replace(tool, name=names.to_real(tool.name)) for tool in parameters.output_tools],
    )


def _wire_settings(model_settings: ModelSettings | None, names: _Names) -> ModelSettings | None:
    """The settings with a `tool_choice` that names tools (a list, or `ToolOrOutput`) in wire names."""
    choice = (model_settings or {}).get("tool_choice")
    if isinstance(choice, list):
        return {**model_settings, "tool_choice": [names.to_wire(name) for name in choice]}  # type: ignore[misc, typeddict-item]
    if isinstance(choice, ToolOrOutput):
        return {**model_settings, "tool_choice": ToolOrOutput(function_tools=[names.to_wire(n) for n in choice.function_tools])}  # type: ignore[misc, typeddict-item]
    return model_settings


@dataclass
class _RealNameParts(ModelResponsePartsManager):
    """The stream's parts manager, which names each tool call it starts by the real name: the `PartStartEvent` a viewer
    gets, the part the response is built from (`get_parts`, which also catches a name the provider sent in pieces), and
    the final-result check, which reads the stream's parameters (put back in real names)."""

    real: Mapping[str, str] = field(default_factory=dict)

    def handle_tool_call_delta(self, **kwargs: Any) -> ModelResponseStreamEvent | None:
        return self._named(super().handle_tool_call_delta(**kwargs))

    def handle_tool_call_part(self, *, tool_name: str, **kwargs: Any) -> ModelResponseStreamEvent:
        return super().handle_tool_call_part(tool_name=self.real.get(tool_name, tool_name), **kwargs)

    def get_parts(self) -> list[Any]:
        for part in self._parts:
            self._rename(part)
        return super().get_parts()

    def _named(self, event: ModelResponseStreamEvent | None) -> ModelResponseStreamEvent | None:
        if isinstance(event, PartStartEvent):
            self._rename(event.part)
        return event

    def _rename(self, part: Any) -> None:
        # In place: the event's part is the manager's own object, and the gateway renames call IDs on the parts
        # `get()` returns, in place (`GovernedModel._stream`, step 4). Mapping twice is a no-op: a real name that was
        # mapped has a refused character, so it is never a wire name.
        if isinstance(part, ToolCallPart) and part.tool_name in self.real:
            part.tool_name = self.real[part.tool_name]


def _read_in_real_names(streamed: StreamedResponse, names: _Names) -> None:
    """`streamed`, not yet read (the SDK only peeked at its first chunk), reads its tool calls in real names."""
    if streamed.__dict__.get("_parts_manager") is not None and streamed._parts_manager.get_parts():
        raise RuntimeError("a stream's parts were read before its tool names were mapped back")
    real = _real_parameters(streamed.model_request_parameters, names)
    streamed.model_request_parameters = real
    streamed.__dict__["_parts_manager"] = _RealNameParts(model_request_parameters=real, real=dict(names.real))
