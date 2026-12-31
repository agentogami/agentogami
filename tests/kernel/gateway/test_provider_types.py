"""T02.57: the provider-type rules (gateway-budget.md section 5 row 02.57 L74, section 6 T02.57 L96; 02.57b: ).

A model's provider type is decided once, at build, from what the deploy file says: the wire, the model's
name, the provider's `server`, its `base_url`'s host and the model's `reasoning_echo` opt-in
(`provider_types.provider_type`; Hermes's echo rule table keys the echo on the model's name and the host).
What these tests hold:

- `test_thinking_replay[<type>]`: a history holding a thinking part of that type, and one of another type,
  then the next request's wire bytes (a fake `httpx` transport through the real SDK client: no network).
  The chain's models are called as `GovernedModel` calls them (`model.py` `_request` L270: the link's model;
  `_messages_for` L316-321: a fallback prepares the messages again), with no admission, so no database:
  - `claude`: the signed block and the redacted block go back byte for byte; an unsigned block and another
    type's reasoning go back not at all, where the SDK would send them as text in thinking tags (pydantic_ai
    1.107.1 `models/anthropic.py` L1368-1375); the same history sent to a fallback on the openai wire carries no
    thinking at all;
  - `openai`: an OpenAI model on the openai wire (Chat Completions) gets no reasoning back, its own included,
    where the SDK's `auto` would send its own back in the field and another's as `<think>` text
    (`models/openai.py` L1365-1399). OpenAI's encrypted reasoning item is the Responses API's, a wire not
    built (a carry of this item);
  - `gemini`: the tool call's `extra_content.thought_signature` is kept from the response, streamed or not,
    and sent back on that call, to a Gemini model only (an empty one is not sent);
  - `reasoning_content`: a DeepSeek tool-call turn whose reasoning came back EMPTY (the SDK keeps no part for
    it, `models/openai.py` L1164-1165) goes back with `reasoning_content: " "`; the model's own reasoning goes
    back verbatim; another type's goes back as the pad, never as its text;
  - `local`: a local model's `<think>` never reaches the stored history as text, streamed in any chunking
    (the SDK splits a stream only when each tag is a delta of its own, `_parts_manager.py:handle_text_delta`
    L169, L182), and its thinking is never sent back.
- `test_local_unterminated_think_is_thinking`: a local model's response cut inside its `<think>` block (at its
  output limit), streamed or not, is stored as thinking, never as text (Hermes's unterminated rule).
- `test_thinking_signature_rejection_retries_once_without_signed_thinking` and
  `test_second_thinking_signature_rejection_is_fatal`: a provider that rejects a replayed thinking signature
  gets one retry, a governed attempt on the same model whose request copy holds no signed block; a second
  rejection is `Fatal(bad_request)` (Hermes `agent/turn_recovery.py:_recover_format_errors` L508-532).
- `test_cache_on_only_after_check`: `cache: on` with no recorded `cache_checked` is refused by `validate`
  (rule `cache-unchecked`, with the hint naming the field), on a role's model and on its fallback; with a date
  it passes; `auto` and `off` never need one.
- `test_ollama_requests_carry_no_num_ctx`: no request to a model on an Ollama server carries `options.num_ctx` or any
  `options`: Ollama's OpenAI-compatible endpoint ignores them, so sending the window would only look like setting it
  (the window is read back by the connection test, `tests/kernel/gateway/test_ollama_context.py`). Two requests, the
  second after a tool call, and a fallback's request, as for a model on a gateway.
- `test_ollama_window_is_warned_not_sent`: `validate`'s `ollama-window` warning for a model or fallback on an Ollama
  server, naming the window and how to set it in Ollama; none for a model on a gateway.
- `test_provider_type_of_a_model`: the detector, on model names, the wire, the server, the host and the opt-in.
- The reasoning echo by host (02.57b, Hermes `agent/message_sanitization.py:_REASONING_ECHO_RULES`
  L592-598, `utils.py:base_url_host_matches` L721-729):
  - `test_base_url_host_matches_like_hermes` and `test_reasoning_echo_family_like_hermes`: Hermes's own cases
    for the host test and the rule table (its provider columns left out);
  - `test_qwen_on_the_gateway_gets_no_reasoning_back`: a Qwen model on the gateway (no rule names it) sends no
    `reasoning_content` and no pad; `test_opted_in_model_echoes_reasoning_with_the_pad`: with the deploy
    file's `reasoning_echo` it sends its reasoning verbatim and the pad on a turn with none;
  - `test_kimi_is_echoed_by_its_host_not_its_name`: the same Kimi model, on the gateway and on a look-alike
    host nothing goes back, on the Moonshot host the reasoning does;
  - `test_reasoning_echo_is_refused_where_it_is_ignored`: `validate`'s `echo-unsupported` rule, and the
    strict bool.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from budget_harness import RecordingEmit, make_budget
from gateway_harness import BASE_URLS, FAKE_KEY, BudgetDb, bound, gateway, offline, price, run_deps
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from pydantic import ValidationError
from pydantic_ai import ModelHTTPError, RunContext
from pydantic_ai.messages import (
    ImageUrl,
    InstructionPart,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIStreamedResponse
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import AgentSpec, RunDeps, Secret
from agentogami.kernel.compose import DeploySpec, load_deploy, validate
from agentogami.kernel.gateway import Fallback, Fatal, ProviderModel, Wire, build_model, classify, provider_type
from agentogami.kernel.gateway.provider_types import (
    chat_model,
    ThinkingRefused,
    base_url_host_matches,
    base_url_hostname,
    matches_reasoning_echo_family,
    needs_reasoning_echo,
    reasoning_echo_family,
    thinking_off_settings,
    thinking_settings,
)
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import Error, Text, ToolCall

REPO = Path(__file__).resolve().parents[3]
DEV_DEPLOY = REPO / "deploy" / "dev.yaml"
OPUS = "claude-opus-4-6"
SONNET = "claude-sonnet-4-6"
OPUS_55 = "claude-opus-5-5"
SONNET_55 = "claude-sonnet-5-5"
BUDGET = {"mode": "brake", "currency": "USD", "per_run": 0.5, "per_deployment_day": 50.0}

CLAUDE_THOUGHT = "Let me search for the fox."
CLAUDE_SIGNATURE = "EqQBCkYIBxgCKkBclaude-signature-bytes=="
REDACTED_DATA = "EmwKAhgBEgyredacted-thinking-data=="
CLAUDE_SIGNED = ThinkingPart(content="Claude's own reasoning", signature="sig-claude", provider_name="anthropic")
"""A signed block from a Claude model on the anthropic wire (`models/anthropic.py` L928-929)."""
FOREIGN_FIELD = ThinkingPart(content="another model's reasoning", id="reasoning_content", provider_name="openai")
"""Reasoning another model sent in the openai wire's `reasoning_content` field (`models/openai.py` L1173)."""
LOCAL_TAGS = ThinkingPart(content="a local model's reasoning", id="content", provider_name="openai")
"""A `<think>` block split out of a model's content on the openai wire (`models/openai.py` L1106-1110)."""
PARAMETERS = ModelRequestParameters()
GATEWAY = BASE_URLS["openai"]
"""The anthropic gateway's openai wire: an aggregator, which no echo rule names by host."""
MOONSHOT = "https://api.moonshot.ai/v1"
"""Moonshot's own API: a host Hermes's Kimi rule names (`message_sanitization.py` L593)."""


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------


class Replies(httpx.AsyncBaseTransport):
    """Answers each request with the next scripted reply, a JSON body or (bytes) an event stream, and records
    each request's JSON body."""

    def __init__(self, *replies: dict[str, Any] | bytes) -> None:
        self.sent: list[dict[str, Any]] = []
        self.raw: list[bytes] = []
        self._replies = list(replies)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        self.raw.append(body)
        self.sent.append(json.loads(body))
        reply = self._replies.pop(0)
        if isinstance(reply, bytes):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=reply, request=request)
        return httpx.Response(200, json=reply, request=request)


def _provider(wire: Wire, model_name: str, **changes: Any) -> ProviderModel:
    fields: dict[str, Any] = dict(
        wire=wire, base_url=BASE_URLS[wire], model_name=model_name, api_key=Secret(FAKE_KEY), max_output_tokens=8192,
    )
    return ProviderModel(**{**fields, **changes})


def _chain(units: SqlUnitOfWorkFactory, transport: Replies, main: ProviderModel, *fallbacks: ProviderModel) -> tuple[Model, ...]:
    """The role's models as `build_model` makes them (the links `GovernedModel` sends through)."""
    governed = build_model(
        "brain", main, budget=make_budget(RecordingEmit()), units=units, bound=bound, cost=price,
        fallbacks=[Fallback(provider, bound=bound, cost=price) for provider in fallbacks],
        http_client=httpx.AsyncClient(transport=transport),
    )
    return governed.chain


async def _ask(model: Model, messages: Sequence[ModelMessage], *, stream: bool = False) -> ModelResponse:
    """One request of `model`, streamed (read to its end) or not, and the response the SDK stores."""
    if not stream:
        return await model.request(list(messages), None, PARAMETERS)
    async with model.request_stream(list(messages), None, PARAMETERS) as streamed:
        async for _event in streamed:
            pass
    return streamed.get()


USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def _completion(message: dict[str, Any], finish: str = "stop", usage: dict[str, Any] = USAGE) -> dict[str, Any]:
    """A non-streamed Chat Completions body, reporting `usage`."""
    return {
        "id": "chatcmpl-probe", "object": "chat.completion", "created": 1, "model": "probe",
        "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}],
        "usage": usage,
    }


def _stream(*deltas: dict[str, Any], finish: str = "stop", usage: dict[str, Any] = USAGE) -> bytes:
    """A streamed Chat Completions body: one chunk per delta, the finish chunk, the usage chunk (of `usage`)."""
    chunks: list[dict[str, Any]] = [{"index": 0, "delta": delta, "finish_reason": None} for delta in deltas]
    chunks.append({"index": 0, "delta": {}, "finish_reason": finish})
    events = [
        {"id": "chatcmpl-probe", "object": "chat.completion.chunk", "created": 1, "model": "probe", "choices": [chunk]}
        for chunk in chunks
    ]
    events.append({
        "id": "chatcmpl-probe", "object": "chat.completion.chunk", "created": 1, "model": "probe", "choices": [],
        "usage": usage,
    })
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode() + b"data: [DONE]\n\n"


def _message(*content: dict[str, Any], stop: str = "end_turn") -> dict[str, Any]:
    """A non-streamed Messages API body."""
    return {
        "id": "msg_probe", "type": "message", "role": "assistant", "model": "probe", "content": list(content),
        "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5},
    }


def _call(call_id: str, args: str = '{"q": "fox"}', **extra: Any) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": "search", "arguments": args}, **extra}


def _returned(*call_ids: str) -> ModelRequest:
    return ModelRequest(parts=[ToolReturnPart(tool_name="search", content="a fox", tool_call_id=c) for c in call_ids])


def _user(text: str) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(text)])


def _assistants(body: dict[str, Any]) -> list[Any]:
    return [message for message in body["messages"] if message["role"] == "assistant"]


def _stored(*responses: ModelResponse) -> bytes:
    """What runtime stores of `responses` (the SDK's JSON form of the history)."""
    return ModelMessagesTypeAdapter.dump_json(list(responses))


# --------------------------------------------------------------------------------------------
# Thinking replay, one case per provider type
# --------------------------------------------------------------------------------------------


async def _claude(units: SqlUnitOfWorkFactory) -> None:
    """Claude on the anthropic wire: the SDK replays its own signed blocks (`models/anthropic.py` L1349-1365),
    so the signed and the redacted block go back byte for byte. What it would send as text in thinking tags
    (L1368-1375: an unsigned block, another provider's reasoning) is dropped, and a fallback on the openai
    wire gets none of the blocks."""
    thinking = {"type": "thinking", "thinking": CLAUDE_THOUGHT, "signature": CLAUDE_SIGNATURE}
    redacted = {"type": "redacted_thinking", "data": REDACTED_DATA}
    transport = Replies(
        _message(thinking, redacted, {"type": "tool_use", "id": "toolu_01", "name": "search", "input": {"q": "fox"}},
                 stop="tool_use"),
        _message({"type": "text", "text": "Found it."}),
        _completion({"content": "Found it."}),
    )
    main, fallback = _chain(units, transport, _provider("anthropic", OPUS), _provider("openai", "gpt-5.5"))
    first = await _ask(main, [_user("find the fox")])
    assert first.parts[:2] == [
        ThinkingPart(content=CLAUDE_THOUGHT, signature=CLAUDE_SIGNATURE, provider_name="anthropic"),
        ThinkingPart(content="", id="redacted_thinking", signature=REDACTED_DATA, provider_name="anthropic"),
    ]
    unsigned = ThinkingPart(content="an unsigned block, cut before its signature", provider_name="anthropic")
    earlier = ModelResponse(parts=[FOREIGN_FIELD, unsigned, TextPart("an earlier answer")])
    history = [_user("hello"), earlier, _user("find the fox"), first, _returned("toolu_01")]
    await _ask(main, history)
    replayed = _assistants(transport.sent[1])
    assert replayed[0]["content"] == [{"type": "text", "text": "an earlier answer"}], "no other type's block, no unsigned one"
    assert replayed[1]["content"][:2] == [thinking, redacted], "the signed and the redacted block, byte for byte"
    assert CLAUDE_SIGNATURE.encode() in transport.raw[1] and REDACTED_DATA.encode() in transport.raw[1]
    for dropped in (FOREIGN_FIELD.content, unsigned.content):
        assert dropped.encode() not in transport.raw[1]
    # The fallback crosses types: Claude's blocks never reach the openai wire, not even as text.
    await _ask(fallback, fallback.prepare_messages(history))
    for secret in (CLAUDE_THOUGHT, CLAUDE_SIGNATURE, REDACTED_DATA, FOREIGN_FIELD.content, "<think"):
        assert secret.encode() not in transport.raw[2], secret
    assert all(set(message) <= {"role", "content", "tool_calls"} for message in _assistants(transport.sent[2]))


async def _openai(units: SqlUnitOfWorkFactory) -> None:
    """An OpenAI model on Chat Completions: no reasoning goes back, its own included (a strict endpoint rejects
    the field: Hermes `agent/message_sanitization.py:apply_reasoning_content_policy` L698-703), where the SDK's
    `auto` would send its own back in the field and another type's as `<think>` text (`models/openai.py`
    L1376-1394)."""
    transport = Replies(
        _completion({"content": None, "reasoning_content": "gpt's own summary", "tool_calls": [_call("call_o1")]},
                    finish="tool_calls"),
        _completion({"content": "Found it."}),
    )
    [model] = _chain(units, transport, _provider("openai", "gpt-5.5"))
    first = await _ask(model, [_user("find the fox")])
    assert isinstance(first.parts[0], ThinkingPart) and first.parts[0].id == "reasoning_content"
    claude_turn = ModelResponse(parts=[CLAUDE_SIGNED, TextPart("the fox is near")])
    await _ask(model, [_user("hello"), claude_turn, _user("find the fox"), first, _returned("call_o1")])
    assert [set(message) for message in _assistants(transport.sent[1])] == [
        {"role", "content"}, {"role", "content", "tool_calls"}
    ]
    assert _assistants(transport.sent[1])[0]["content"] == "the fox is near"
    for dropped in ("gpt's own summary", CLAUDE_SIGNED.content, "<think"):
        assert dropped.encode() not in transport.raw[1], dropped


async def _gemini(units: SqlUnitOfWorkFactory) -> None:
    """Gemini on the openai wire: the SDK keeps no `extra_content` from a tool call (`models/openai.py`
    L1111-1122, `_map_tool_call` L1488-1494), and Gemini rejects a replayed call without its
    `thought_signature`. Kept here from the response, streamed or not, and sent back on its call, to a Gemini
    model only (Hermes `agent/chat_completion_helpers.py:_assistant_tool_call_dict` L1658-1662,
    `agent/transports/chat_completions.py:_sanitize_message` L424-427)."""
    signed_1 = {"google": {"thought_signature": "SIG-ONE"}}
    signed_2 = {"google": {"thought_signature": "SIG-TWO"}}
    empty = {"google": {"thought_signature": ""}}
    first_delta = {"role": "assistant", "tool_calls": [{"index": 0, **_call("call_g1", extra_content=signed_1)}]}
    transport = Replies(
        _stream(first_delta, finish="tool_calls"),
        _completion({"content": None, "tool_calls": [_call("call_g2", extra_content=signed_2),
                                                      _call("call_g3", '{"q": "hen"}', extra_content=empty)]},
                    finish="tool_calls"),
        _stream({"role": "assistant", "content": "Found both."}),
        _completion({"content": "Found both."}),
    )
    gemini, other = _chain(units, transport, _provider("openai", "gemini-3-pro-preview"), _provider("openai", "gpt-5.5"))
    first = await _ask(gemini, [_user("find the fox")], stream=True)
    [call] = first.tool_calls
    assert call.provider_details == {"extra_content": signed_1}, "kept from a streamed response"
    history: list[ModelMessage] = [_user("find the fox"), first, _returned("call_g1")]
    second = await _ask(gemini, history)
    assert [c.provider_details for c in second.tool_calls] == [{"extra_content": signed_2}, {"extra_content": empty}]
    assert _assistants(transport.sent[1])[0]["tool_calls"][0]["extra_content"] == signed_1
    history += [second, _returned("call_g2", "call_g3"), ModelResponse(parts=[CLAUDE_SIGNED, TextPart("noted")])]
    await _ask(gemini, history, stream=True)
    sent = [call for message in _assistants(transport.sent[2]) for call in message.get("tool_calls", [])]
    assert [call.get("extra_content") for call in sent] == [signed_1, signed_2, None], "an empty signature is not sent"
    assert CLAUDE_SIGNED.content.encode() not in transport.raw[2]
    # Another type never gets the signatures (Hermes strips them for a non-Gemini model).
    await _ask(other, other.prepare_messages(history))
    assert b"extra_content" not in transport.raw[3] and b"SIG-" not in transport.raw[3]


async def _reasoning_content(units: SqlUnitOfWorkFactory) -> None:
    """DeepSeek on the openai wire, in thinking mode: every assistant turn goes back with `reasoning_content`,
    or the endpoint answers 400. A tool-call turn whose reasoning came back empty has no part in the stored
    history (`models/openai.py` L1164-1165, L3321-3322), so it goes back with the pad `" "` (Hermes
    `agent/chat_completion_helpers.py:build_assistant_message` L1685-1693, `agent/message_sanitization.py:
    apply_reasoning_content_policy` L720-725). Its own reasoning goes back verbatim; another type's is never
    sent as text, and its turn gets the pad."""
    empty_reasoning = {"role": "assistant", "reasoning_content": ""}
    call_delta = {"tool_calls": [{"index": 0, **_call("call_d1")}]}
    transport = Replies(_stream(empty_reasoning, call_delta, finish="tool_calls"), _completion({"content": "Found it."}))
    [model] = _chain(units, transport, _provider("openai", "deepseek-v4-pro"))
    first = await _ask(model, [_user("find the fox")], stream=True)
    assert not [part for part in first.parts if isinstance(part, ThinkingPart)], "the SDK keeps no empty reasoning"
    own = ModelResponse(parts=[ThinkingPart(content="I weighed it.", id="reasoning_content", provider_name="openai"),
                               TextPart("an answer")])
    claude_turn = ModelResponse(parts=[CLAUDE_SIGNED, LOCAL_TAGS, TextPart("the fox is near")])
    history = [_user("hello"), claude_turn, _user("and?"), own, _user("find the fox"), first, _returned("call_d1")]
    await _ask(model, history)
    replayed = _assistants(transport.sent[1])
    assert [message.get("reasoning_content") for message in replayed] == [" ", "I weighed it.", " "]
    assert replayed[0]["content"] == "the fox is near" and replayed[2]["tool_calls"][0]["id"] == "call_d1"
    for dropped in (CLAUDE_SIGNED.content, LOCAL_TAGS.content, "<think"):
        assert dropped.encode() not in transport.raw[1], dropped
    assert not [part for part in first.parts if isinstance(part, ThinkingPart)], "the pad is the request's, never stored"


async def _local(units: SqlUnitOfWorkFactory) -> None:
    """A local model (an Ollama server): its `<think>` never reaches the stored history as text (Hermes
    `agent/chat_completion_helpers.py:_assistant_content_for_storage` L1608-1618 strips it at storage). The SDK
    splits it out of a whole response (`models/openai.py` L1106-1110), and out of a stream only when each tag
    is a delta of its own (`_parts_manager.py:handle_text_delta` L169, L182): here the tags share their deltas
    with text. Its thinking is never sent back, as content or as a field."""
    transport = Replies(
        _stream({"role": "assistant", "content": "<think>\n"}, {"content": "I should greet the user"},
                {"content": "\n</think>\n\n"}, {"content": "Hello there"}),
        _completion({"content": "<think>plan the answer</think>Done."}),
        _stream({"role": "assistant", "content": "<think>"}, {"content": "short"}, {"content": "</think>\n\nOK"}),
        _completion({"content": "Bye."}),
    )
    [model] = _chain(units, transport, _provider("openai", "qwen3:32b", server="ollama", window=65_536))
    first = await _ask(model, [_user("hi")], stream=True)
    second = await _ask(model, [_user("hi"), first, _user("plan")])
    third = await _ask(model, [_user("hi"), first, _user("plan"), second, _user("ok?")], stream=True)
    for response, text in ((first, "Hello there"), (second, "Done."), (third, "OK")):
        texts = [part.content for part in response.parts if isinstance(part, TextPart)]
        assert "".join(texts).strip() == text, response.parts
        assert any(isinstance(part, ThinkingPart) for part in response.parts), response.parts
    assert b"<think>" not in _stored(first, second, third) and b"</think>" not in _stored(first, second, third)
    await _ask(model, [_user("hi"), first, _user("plan"), second, _user("ok?"), third, _user("bye")])
    assert [message["content"].strip() for message in _assistants(transport.sent[3])] == ["Hello there", "Done.", "OK"]
    for dropped in ("<think", "I should greet the user", "plan the answer", "short"):
        assert dropped.encode() not in transport.raw[3], dropped


THINKING_CASES: dict[str, Callable[[SqlUnitOfWorkFactory], Awaitable[None]]] = {
    "claude": _claude,
    "openai": _openai,
    "gemini": _gemini,
    "reasoning_content": _reasoning_content,
    "local": _local,
}


@pytest.mark.parametrize("kind", list(THINKING_CASES))
def test_thinking_replay(kind: str) -> None:
    """One rule per provider type (see the module docstring and each case's)."""
    offline(THINKING_CASES[kind])


def test_local_unterminated_think_is_thinking() -> None:
    """A local model's response cut inside its reasoning block (at its output limit, before the close tag) is
    thinking, not text: Hermes's unterminated rule (`agent/agent_runtime_helpers.py:strip_think_blocks`
    L747-755, `_UNTERMINATED_REASONING_BLOCK_PATTERN` L58-60: an open tag at a block boundary with no close
    runs to the end), where the SDK keeps the rest as text and loses the tag (`_thinking_part.py:
    split_content_into_text_and_thinking`). Streamed, the tag sharing its delta with text, and not. A closed
    block before the cut, and text on a line before it, stay what they were; Hermes's other tag names
    (`<thinking>`, `agent/think_scrubber.py:THINK_TAG_NAMES`) open a block too. None of it is sent back."""

    async def go(units: SqlUnitOfWorkFactory) -> None:
        transport = Replies(
            _stream({"role": "assistant", "content": "<think>\nI should greet"}, {"content": " the user and"},
                    finish="length"),
            _completion({"content": "<think>plan it</think>\n\nStep one.\n<thinking>then step two, cut"}, finish="length"),
            _completion({"content": "Bye."}),
        )
        [model] = _chain(units, transport, _provider("openai", "qwen3:32b", server="ollama", window=65_536))
        first = await _ask(model, [_user("hi")], stream=True)
        assert first.parts == [ThinkingPart(content="\nI should greet the user and", id="content", provider_name="openai")]
        second = await _ask(model, [_user("hi"), first, _user("plan")])
        assert second.parts == [
            ThinkingPart(content="plan it", id="content", provider_name="openai"),
            TextPart("\n\nStep one."),
            ThinkingPart(content="then step two, cut", id="content", provider_name="openai"),
        ]
        assert b"<think" not in _stored(first, second)
        await _ask(model, [_user("hi"), first, _user("plan"), second, _user("bye")])
        for dropped in ("<think", "I should greet", "plan it", "then step two"):
            assert dropped.encode() not in transport.raw[2], dropped

    offline(go)


@pytest.mark.parametrize(("wire", "model_name", "sent"), [
    ("anthropic", "claude-haiku-5-5", {"type": "disabled"}),        # gate 8's judge: thinks when omitted
    ("anthropic", SONNET_55, {"type": "between_tools"}),                    # 400s on `disabled`
    ("anthropic", "claude-sonnet-5", {"type": "disabled"}),
    ("anthropic", OPUS_55, None),                                        # cannot be turned off: omitted
    ("anthropic", "claude-fable-5-1", None),
    ("anthropic", "claude-haiku-4-5", None),                             # legacy: off when omitted
    ("anthropic", "kimi-k2", None),                                      # not a Claude model
    ("openai", "claude-haiku-5-5", None),                           # not the anthropic wire
])
def test_a_judge_model_sends_its_thinking_off_where_the_family_allows(wire: Wire, model_name: str, sent: Any) -> None:
    """P19 (live gate 8): a thinking-only judge answer left no verdict. The evaluation judge's model is built with
    `thinking_off` (compose's `evaluation_judge`): Hermes's disable rule (anthropic_adapter.py:_thinking_kwargs) per
    family; the same model built without it sends no thinking setting."""

    async def go(units: SqlUnitOfWorkFactory) -> None:
        reply = _message({"type": "text", "text": "ok"}) if wire == "anthropic" else _completion({"content": "ok"})
        transport = Replies(reply, reply)
        [judge] = _chain(units, transport, _provider(wire, model_name, thinking_off=True))
        [plain] = _chain(units, transport, _provider(wire, model_name))
        await _ask(judge, [_user("grade it")])
        await _ask(plain, [_user("grade it")])
        assert transport.sent[0].get("thinking") == sent
        assert "thinking" not in transport.sent[1]

    offline(go)


_LEVEL_KEYS = ("thinking", "output_config", "reasoning_effort")


def _level_settings(body: dict[str, Any]) -> dict[str, Any]:
    """What a request body says about thinking: its `thinking` and `output_config` (anthropic wire) and its
    `reasoning_effort` (openai wire), as sent."""
    return {key: body[key] for key in _LEVEL_KEYS if key in body}


@pytest.mark.parametrize(("wire", "model_name", "level", "sent"), [
    # The anthropic wire: `off` is P19's disable rule; a level is adaptive thinking at that effort, the SDK's own
    # translation of a unified level for a model with adaptive thinking (`AnthropicModel._translate_thinking`,
    # `_build_output_config`), sent here as the explicit `anthropic_thinking` and `anthropic_effort` settings.
    ("anthropic", "claude-haiku-5-5", "off", {"thinking": {"type": "disabled"}}),
    ("anthropic", SONNET_55, "off", {"thinking": {"type": "between_tools"}}),
    ("anthropic", "claude-haiku-4-5", "off", {}),                       # legacy: its thinking is off when omitted
    ("anthropic", SONNET, "low", {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}),
    ("anthropic", OPUS, "medium", {"thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}}),
    ("anthropic", "claude-fable-5-2", "high", {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}),
    # The openai wire: `openai_reasoning_effort`, `none` for off where the SDK's profile says the model takes it.
    ("openai", "gpt-5.5", "off", {"reasoning_effort": "none"}),
    ("openai", "gpt-5.5", "low", {"reasoning_effort": "low"}),
    ("openai", "o3", "high", {"reasoning_effort": "high"}),
])
def test_each_thinking_level_sends_its_documented_setting(wire: Wire, model_name: str, level: str, sent: Any) -> None:
    """A role's thinking level is sent as the setting `provider_types.thinking_settings` documents for its wire and
    model; the same model with no level sends no thinking setting at all (today's bytes)."""

    async def go(units: SqlUnitOfWorkFactory) -> None:
        reply = _message({"type": "text", "text": "ok"}) if wire == "anthropic" else _completion({"content": "ok"})
        transport = Replies(reply, reply)
        [levelled] = _chain(units, transport, _provider(wire, model_name, thinking=level))
        [plain] = _chain(units, transport, _provider(wire, model_name))
        await _ask(levelled, [_user("hi")])
        await _ask(plain, [_user("hi")])
        assert _level_settings(transport.sent[0]) == sent
        assert _level_settings(transport.sent[1]) == {}

    offline(go)


@pytest.mark.parametrize(("wire", "model_name", "level", "server", "why"), [
    ("anthropic", OPUS_55, "off", "gateway", "always thinks"),
    ("anthropic", "claude-fable-5-2", "off", "gateway", "always thinks"),
    ("anthropic", "claude-sonnet-4-5", "low", "gateway", "budget"),
    ("anthropic", "kimi-k2", "low", "gateway", "Claude"),
    ("openai", "gpt-4o", "low", "gateway", "no reasoning effort"),
    ("openai", "gpt-5", "off", "gateway", "cannot turn its reasoning off"),
    ("openai", SONNET, "low", "gateway", "claude"),
    ("openai", "gemini-3-pro", "low", "gateway", "gemini"),
    ("openai", "deepseek-v4", "medium", "gateway", "reasoning_content"),
    ("openai", "qwen3", "off", "ollama", "local"),
])
def test_a_level_the_model_cannot_take_is_refused_before_anything_is_sent(
    wire: Wire, model_name: str, level: str, server: str, why: str
) -> None:
    """A level a wire or model cannot take is refused when the
    model is built, with a plain sentence naming the model and the level, never sent and never dropped."""
    transport = Replies()
    changes: dict[str, Any] = {"thinking": level, "server": server}
    if server == "ollama":
        changes["window"] = 32_768

    async def go(units: SqlUnitOfWorkFactory) -> None:
        with pytest.raises(ThinkingRefused, match=why) as refused:
            _chain(units, transport, _provider(wire, model_name, **changes))
        assert model_name in str(refused.value) and repr(level) in str(refused.value)

    offline(go)
    assert transport.sent == []


def test_a_fallback_that_cannot_take_the_roles_level_is_refused_too() -> None:
    """The level is the role's, so every model of its chain sends it; one that cannot is refused as the main one is."""

    async def go(units: SqlUnitOfWorkFactory) -> None:
        with pytest.raises(ThinkingRefused, match="always thinks"):
            _chain(units, Replies(), _provider("anthropic", SONNET_55, thinking="off"),
                   _provider("anthropic", OPUS_55, thinking="off"))

    offline(go)


def test_the_judges_thinking_off_is_the_off_level_where_the_model_allows_it() -> None:
    """The judge's and the summarizer's `thinking_off` is the same mechanism as the `off` level, where its model allows it
    (P19's bytes, unchanged: `test_a_judge_model_sends_its_thinking_off_where_the_family_allows`), and an explicit level for
    the role is sent instead of it."""
    for wire, model_name in [("anthropic", SONNET), ("anthropic", "claude-haiku-5-5"), ("anthropic", OPUS),
                             ("openai", "gpt-5.5"), ("anthropic", "kimi-k2")]:
        try:
            strict = thinking_settings(wire, model_name, "off")
        except ThinkingRefused:
            strict = ModelSettings()
        assert thinking_off_settings(wire, model_name) == (strict if wire == "anthropic" else ModelSettings())

    async def go(units: SqlUnitOfWorkFactory) -> None:
        reply = _message({"type": "text", "text": "ok"})
        transport = Replies(reply)
        [judge] = _chain(units, transport, _provider("anthropic", SONNET, thinking_off=True, thinking="low"))
        await _ask(judge, [_user("grade it")])
        assert _level_settings(transport.sent[0]) == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}

    offline(go)


@pytest.mark.postgres
def test_a_level_change_between_turns_keeps_the_thinking_replay_and_the_prefix_stamp(gateway_db: BudgetDb) -> None:
    """The level is not part of what a thinking block was written after (`thinking.prefix_stamp` digests the tools,
    the instructions and the messages), so a role whose level changes between two turns (a redeploy) still sends the first
    turn's signed thinking back unchanged, and each answer is stamped by the same rule. A provider that rejected the replayed
    signature under the new level would get the gateway's one-shot repair (`without_signed_thinking`), as any rejected
    signature does."""
    from agentogami.kernel.gateway.thinking import PREFIX_KEY

    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        units = SqlUnitOfWorkFactory(engine)
        high = gateway("anthropic", [ToolCall("search", {"q": "fox"}, thinking=CLAUDE_THOUGHT), Text("first")], units,
                       model_name=SONNET, provider_changes={SONNET: {"thinking": "high"}})
        first = await high.agent.run("hi", deps=run_deps(run))
        off = gateway("anthropic", [Text("second")], units, model_name=SONNET, provider_changes={SONNET: {"thinking": "off"}})
        second = await off.agent.run("again", deps=run_deps(run), message_history=first.all_messages())
        return high, off, first, second

    high, off, first, second = gateway_db.run(go)
    sent_high = [json.loads(request.body) for request in high.transport.requests]
    [sent_off] = [json.loads(request.body) for request in off.transport.requests]
    assert {json.dumps(_level_settings(body), sort_keys=True) for body in sent_high} == {
        json.dumps({"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}, sort_keys=True)}
    assert _level_settings(sent_off) == {"thinking": {"type": "disabled"}}
    replayed = [block for message in _assistants(sent_off) for block in message["content"] if block["type"] == "thinking"]
    assert [(block["thinking"], block["signature"]) for block in replayed] == [(CLAUDE_THOUGHT, "census-sig-0")]
    responses = [message for message in second.all_messages() if isinstance(message, ModelResponse)]
    assert all(PREFIX_KEY in (response.metadata or {}) for response in responses)


def _row(case_id: str, expected: str, model_name: str, *, wire: str = "openai", server: str = "gateway",
         base_url: str = GATEWAY, echo: bool = False) -> Any:
    """One case of `test_provider_type_of_a_model`: a model on a wire, a server and a base URL (the
    gateway's, unless the case is about a host), with or without the deploy file's `reasoning_echo`."""
    return pytest.param(wire, model_name, server, base_url, echo, expected, id=case_id)


@pytest.mark.parametrize(
    ("wire", "model_name", "server", "base_url", "echo", "expected"),
    [
        _row("claude-on-the-anthropic-wire", "claude", OPUS, wire="anthropic", base_url=BASE_URLS["anthropic"]),
        _row("claude-on-the-openai-wire", "claude", SONNET),
        _row("gpt", "openai", "gpt-5.5"),
        _row("o-series", "openai", "o3"),
        _row("gemini", "gemini", "gemini-3-pro-preview"),
        _row("gemma", "gemini", "google/gemma-3-27b-it"),
        _row("deepseek", "reasoning_content", "deepseek-v4-pro"),
        _row("deepseek-v4-on-anthropic", "reasoning_content", "deepseek-v4"),
        _row("deepseek-host-with-a-neutral-name", "reasoning_content", "chat-pro", base_url="https://api.deepseek.com"),
        _row("mimo", "reasoning_content", "mimo-v2-flash"),
        _row("mimo-host-with-a-neutral-name", "reasoning_content", "chat-pro", base_url="https://api.xiaomimimo.com/v1"),
        # Kimi is typed by host, as Hermes does ("aggregators re-exporting kimi models reject the
        # echo"), never by name; anthropic is such an aggregator.
        _row("kimi", "openai", "moonshotai/Kimi-K2.5"),
        _row("kimi-bare-slug", "openai", "k3"),
        _row("kimi-on-moonshot", "reasoning_content", "moonshotai/Kimi-K2.5", base_url=MOONSHOT),
        _row("any-model-on-the-kimi-coding-host", "reasoning_content", "gpt-5.5", base_url="https://api.kimi.com/coding/v1"),
        _row("any-model-on-moonshot-cn", "reasoning_content", "gpt-5.5", base_url="https://api.moonshot.cn/v1"),
        _row("moonshot-look-alike-host", "openai", "moonshotai/Kimi-K2.5", base_url="https://moonshot.ai.evil.example/v1"),
        _row("moonshot-in-the-path", "openai", "moonshotai/Kimi-K2.5", base_url="https://evil.example/moonshot.ai/v1"),
        # Qwen leaves the echo table; only the admin's opt-in turns the echo on (Hermes's
        # `model.reasoning_echo`, `reasoning_params.py:_reasoning_echo_opt_in` L175-178), additively.
        _row("qwen", "openai", "qwen3-max"),
        _row("qwen-opted-in", "reasoning_content", "qwen3-max", echo=True),
        _row("gpt-opted-in", "reasoning_content", "gpt-5.5", echo=True),
        _row("kimi-on-anthropic-opted-in", "reasoning_content", "moonshotai/Kimi-K2.5", echo=True),
        _row("claude-opted-in-stays-claude", "claude", OPUS, wire="anthropic", base_url=BASE_URLS["anthropic"], echo=True),
        _row("claude-on-the-openai-wire-opted-in-stays-claude", "claude", SONNET, echo=True),
        _row("gemini-opted-in-stays-gemini", "gemini", "gemini-3-pro-preview", echo=True),
        _row("ollama", "local", "qwen3:32b", server="ollama"),
        _row("ollama-opted-in-stays-local", "local", "qwen3:32b", server="ollama", echo=True),
        _row("vllm", "local", "deepseek-r1", server="vllm"),
        _row("a-local-server-before-the-hosts", "local", "kimi-k2", server="vllm", base_url=MOONSHOT),
    ],
)
def test_provider_type_of_a_model(
    wire: Wire, model_name: str, server: str, base_url: str, echo: bool, expected: str
) -> None:
    """The type is decided from the wire, the model's name, the server, the base URL's host and the model's
    opt-in (`provider_types.provider_type`): a local server first, then the anthropic wire or a Claude model on
    the openai wire (02.55's carry), then Gemini, then `reasoning_content` when Hermes's echo table matches the
    model's name or the host, or the model is opted in (02.57b); any other is `openai`."""
    assert provider_type(wire, model_name, server, base_url, reasoning_echo=echo) == expected  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# The reasoning echo by host and the per-model opt-in (02.57b)
# --------------------------------------------------------------------------------------------

# Hermes's own cases for the host test (hermes-agent@0a374d167 tests/test_base_url_hostname.py and
# tests/hermes_cli/test_base_url_host_identity.py), with the hostnames they print.
HOSTNAMES = (
    ("", ""), (None, ""), ("api.openai.com", "api.openai.com"), ("api.openai.com/v1", "api.openai.com"),
    ("https://api.openai.com./v1", "api.openai.com"),
    ("https://api.openai.com.example/v1", "api.openai.com.example"),
    ("https://api.x.ai.example/v1", "api.x.ai.example"),
    ("https://api.openai.com:443/v1", "api.openai.com"),
    ("http://localhost:11434/v1", "localhost"), ("http://127.0.0.1:1234", "127.0.0.1"),
    ("https://my-localhost-mirror.com/v1", "my-localhost-mirror.com"),
    ("evil.com/moonshot.ai", "evil.com"),
)
HOST_MATCHES = (
    ("https://openrouter.ai/api/v1", "openrouter.ai"), ("https://moonshot.ai", "moonshot.ai"),
    ("https://api.moonshot.ai/v1", "moonshot.ai"), ("https://api.kimi.com/v1", "api.kimi.com"),
    ("https://portal.qwen.ai/v1", "portal.qwen.ai"), ("https://OPENROUTER.AI/api/v1", "openrouter.ai"),
    ("https://inference-api.nousresearch.com/v1", "nousresearch.com"),
    ("https://portal.nousresearch.com", "nousresearch.com"),
    ("https://myres.openai.azure.com/openai/v1", "azure.com"),
    ("https://myres.openai.azure.com/openai/v1", "openai.azure.com"),
    ("https://ollama.com/api/generate", "ollama.com"),
)
HOST_MISSES = (  # a path, a suffix, a prefix or an empty URL is not the host
    ("https://evil.test/moonshot.ai/v1", "moonshot.ai"), ("evil.com/moonshot.ai", "moonshot.ai"),
    ("https://proxy.example.test/openrouter.ai/v1", "openrouter.ai"),
    ("https://proxy/api.kimi.com/v1", "api.kimi.com"),
    ("https://moonshot.ai.evil/v1", "moonshot.ai"), ("https://openrouter.ai.example/v1", "openrouter.ai"),
    ("https://fake-openrouter.ai/v1", "openrouter.ai"), ("", "openrouter.ai"), (None, "openrouter.ai"),
    ("https://proxy.internal/openrouter.ai/v1", "openrouter.ai"),
    ("https://openrouter.ai.evil.com/v1", "openrouter.ai"),
    ("https://nousresearch.com.evil.io/v1", "nousresearch.com"),
    ("https://proxy.example/nousresearch.com/v1", "nousresearch.com"),
    ("https://proxy.corp/openai.azure.com/v1", "azure.com"), ("https://azure.com.evil.net/v1", "azure.com"),
    ("https://notazure.com/v1", "azure.com"),
    ("http://127.0.0.1:9000/ollama.com/v1", "ollama.com"),
    ("http://ollama.com.attacker.test:9000/v1", "ollama.com"),
    ("https://api.moonshot.ai/v1", ""),
)


def test_base_url_host_matches_like_hermes() -> None:
    """Hermes's cases for `base_url_hostname` and `base_url_host_matches` (`utils.py` L678-685, L721-729):
    the base URL's hostname is the domain or a subdomain of it, never a path segment (`evil.com/moonshot.ai`), a
    suffix (`moonshot.ai.evil`) or a prefix (`fake-openrouter.ai`) that merely holds the domain's text."""
    for url, hostname in HOSTNAMES:
        assert base_url_hostname(url) == hostname, url  # type: ignore[arg-type]
    for url, domain in HOST_MATCHES:
        assert base_url_host_matches(url, domain) is True, (url, domain)  # type: ignore[arg-type]
    for url, domain in HOST_MISSES:
        assert base_url_host_matches(url, domain) is False, (url, domain)  # type: ignore[arg-type]


def test_reasoning_echo_family_like_hermes() -> None:
    """Hermes's echo table (`tests/agent/test_message_sanitization_policy.py:TestReasoningEchoFamily`), on the
    columns we keep (the model's substrings and the hosts; its provider columns are Hermes's registry IDs, which
    the deploy file's free provider label is not). A family is matched by the model's lowered name or the host;
    families overlap and are tested independently; an unknown one raises."""
    table = [
        (None, "https://api.kimi.com/v1", "kimi"),
        (None, "https://api.moonshot.ai/v1", "kimi"),
        (None, "https://api.moonshot.cn/v1", "kimi"),
        ("whatever", "https://api.deepseek.com", "deepseek"),
        ("deepseek/deepseek-v3", "https://openrouter.ai", "deepseek"),
        ("DeepSeek-Chat", "https://x", "deepseek"),
        (None, "https://api.deepseek.com", "deepseek"),
        ("MiMo-7B", "https://x", "mimo"),
        (None, "https://api.xiaomimimo.com/v1", "mimo"),
        (None, "https://token-plan.xiaomimimo.com/v1", "mimo"),
        ("gpt-5", "https://api.openai.com/v1", None),
        ("mistral-large", "https://api.mistral.ai/v1", None),
        (None, None, None),
        # What takes from the old rule: a Kimi or Qwen model's name alone matches no family.
        ("moonshotai/Kimi-K2.5", "https://api.openai.com/v1", None),
        ("kimi-k2.5", None, None),
        ("qwen3-max", "https://api.openai.com/v1", None),
    ]
    for model, base_url, family in table:
        assert reasoning_echo_family(model, base_url) == family, (model, base_url)
        assert needs_reasoning_echo(model, base_url) is (family is not None), (model, base_url)
    # A deepseek model pointed at a Kimi host matches both families, each independently.
    assert matches_reasoning_echo_family("kimi", "deepseek-chat", "https://api.kimi.com") is True
    assert matches_reasoning_echo_family("deepseek", "deepseek-chat", "https://api.kimi.com") is True
    assert matches_reasoning_echo_family("mimo", "deepseek-chat", "https://api.kimi.com") is False
    with pytest.raises(KeyError):
        matches_reasoning_echo_family("nope", "m", "https://x")


async def _reasoning_exchange(units: SqlUnitOfWorkFactory, provider: ProviderModel) -> tuple[Replies, list[Any]]:
    """A Qwen-style tool-call turn with its reasoning, then its stored history with an earlier turn that kept
    none sent back through `provider`'s model: the transport and the second request's assistant messages."""
    transport = Replies(
        _completion({"content": None, "reasoning_content": "qwen weighed the search", "tool_calls": [_call("call_q1")]},
                    finish="tool_calls"),
        _completion({"content": "Found it."}),
    )
    [model] = _chain(units, transport, provider)
    first = await _ask(model, [_user("find the fox")])
    assert [p.content for p in first.parts if isinstance(p, ThinkingPart)] == ["qwen weighed the search"]
    earlier = ModelResponse(parts=[TextPart("an earlier answer")])
    await _ask(model, [_user("hello"), earlier, _user("find the fox"), first, _returned("call_q1")])
    return transport, _assistants(transport.sent[1])


def test_qwen_on_the_gateway_gets_no_reasoning_back() -> None:
    """No echo rule names Qwen (Hermes's table has no row for it and strips the key for everyone
    else: `agent/message_sanitization.py:apply_reasoning_content_policy` L698-703), so a Qwen model on the gateway
    gets no `reasoning_content` back, its own reasoning included, and no pad on a turn that kept none: a
    strict endpoint answers 400/422 to the key, even to a single space (L582-583)."""

    async def go(units: SqlUnitOfWorkFactory) -> None:
        transport, assistants = await _reasoning_exchange(units, _provider("openai", "qwen3-max"))
        assert [set(message) for message in assistants] == [{"role", "content"}, {"role", "content", "tool_calls"}]
        assert b"reasoning_content" not in transport.raw[1] and b"qwen weighed" not in transport.raw[1]

    offline(go)


def test_opted_in_model_echoes_reasoning_with_the_pad() -> None:
    """The same history sent by a model whose deploy entry sets `reasoning_echo` goes back as a
    `reasoning_content` model's does: its reasoning verbatim, and the pad `" "` on the turn that kept none
    (Hermes `or self._reasoning_echo_opt_in()`, `agent/reasoning_params.py` L170-171)."""

    async def go(units: SqlUnitOfWorkFactory) -> None:
        provider = _provider("openai", "qwen3-max", reasoning_echo=True)
        transport, assistants = await _reasoning_exchange(units, provider)
        assert [message.get("reasoning_content") for message in assistants] == [" ", "qwen weighed the search"]
        assert assistants[0]["content"] == "an earlier answer" and assistants[1]["tool_calls"][0]["id"] == "call_q1"

    offline(go)


def test_kimi_is_echoed_by_its_host_not_its_name() -> None:
    """The same Kimi model gets its reasoning back on Moonshot's own host and nothing on the
    gateway, an aggregator that re-exports Kimi and rejects the echo (Hermes "Host-driven on purpose",
    `agent/message_sanitization.py` L586-587), nor on a host that merely holds Moonshot's name in its own."""

    async def go(units: SqlUnitOfWorkFactory) -> dict[str, list[Any]]:
        sent = {}
        for base_url in (MOONSHOT, GATEWAY, "https://moonshot.ai.evil.example/v1", "https://evil.example/moonshot.ai/v1"):
            provider = _provider("openai", "moonshotai/Kimi-K2.5", base_url=base_url)
            _transport, sent[base_url] = await _reasoning_exchange(units, provider)
        return sent

    sent = offline(go)
    assert [m.get("reasoning_content") for m in sent[MOONSHOT]] == [" ", "qwen weighed the search"]
    for base_url in sent.keys() - {MOONSHOT}:
        assert all("reasoning_content" not in message for message in sent[base_url]), base_url


# --------------------------------------------------------------------------------------------
# `cache: on` only after the admin's check
# --------------------------------------------------------------------------------------------


def _spec(*, fallback: Sequence[str] = (), model: str = f"anthropic:{OPUS}") -> AgentSpec:
    return AgentSpec.model_validate({
        "spec_version": 1, "name": "cache-probe", "version": "1.0", "profile": "assist",
        "models": {"main": {"model": model, "max_output_tokens": 8192, "fallback": list(fallback)}},
        "instructions": "You probe the cache rule.", "budget": BUDGET,
    })


def _deploy(environment: str, **models: dict[str, Any]) -> DeploySpec:
    """The shipped deploy file in `environment`, each model named in `models` with its fields changed."""
    raw = load_deploy(DEV_DEPLOY).model_dump(mode="json")
    for name, changes in models.items():
        raw["providers"]["anthropic"]["models"][name].update(changes)
    return DeploySpec.model_validate({**raw, "environment": environment})


def test_cache_on_only_after_check() -> None:
    for environment in ("dev", "test", "prod"):
        report = validate(_spec(), _deploy(environment, **{OPUS: {"cache": "on"}}))
        assert [(refusal.rule, refusal.where) for refusal in report.refusals] == [("cache-unchecked", "models.main")]
        [refusal] = report.refusals
        assert f"anthropic:{OPUS}" in refusal.message and "cache_checked" in refusal.hint, refusal
        checked = validate(_spec(), _deploy(environment, **{OPUS: {"cache": "on", "cache_checked": "2026-10-12"}}))
        assert checked.ok, checked.refusals
        for setting in ("auto", "off"):
            assert validate(_spec(), _deploy(environment, **{OPUS: {"cache": setting}})).ok, (environment, setting)
    # A fallback's model is checked too.
    report = validate(_spec(fallback=[f"anthropic:{SONNET}"]), _deploy("dev", **{SONNET: {"cache": "on"}}))
    assert [(refusal.rule, refusal.where) for refusal in report.refusals] == [("cache-unchecked", "models.main.fallback.0")]
    # The date is the deploy file's own field, in `price_date`'s form.
    deploy = _deploy("dev", **{OPUS: {"cache_checked": "2026-10-12"}})
    assert deploy.providers["anthropic"].models[OPUS].cache_checked == date(2026, 10, 12)


def _echo_deploy(provider: str, model: str, *, server: str = "gateway", **changes: Any) -> DeploySpec:
    """The shipped deploy file in `dev` with `model` on `provider`, which `server` serves: a copy of the Opus entry
    with `changes` (the opt-in, usually)."""
    raw = load_deploy(DEV_DEPLOY).model_dump(mode="json")
    raw["environment"] = "dev"
    raw["providers"][provider]["server"] = server
    models = raw["providers"][provider]["models"]
    models[model] = {**next(iter(models.values())), **changes}
    return DeploySpec.model_validate(raw)


def test_reasoning_echo_is_refused_where_it_is_ignored() -> None:
    """The deploy file's `reasoning_echo` turns the echo on for a model on the openai wire's gateway (Hermes
    `model.reasoning_echo`, additive only). Where it would be silently ignored `validate` refuses it, rule
    `echo-unsupported`, with a fix hint (as `cache-unchecked` does): on the anthropic wire, which sends Claude's signed
    blocks; on a local server, whose `<think>` is never sent back; and on a Claude or a Gemini model, which the
    openai wire types before the opt-in. It is a strict bool, like the deploy file's other flags."""
    ignored = [
        ("the anthropic wire", "anthropic", OPUS, "gateway"),
        ("an ollama server", "openai", "qwen3", "ollama"),
        ("a vllm server", "openai", "qwen3", "vllm"),
        ("a claude model on the openai wire", "openai", SONNET, "gateway"),
        ("a gemini model", "openai", "gemini-3-pro-preview", "gateway"),
    ]
    for where, provider, model, server in ignored:
        spec = _spec(model=f"{provider}:{model}")
        refused = validate(spec, _echo_deploy(provider, model, server=server, reasoning_echo=True))
        assert [(r.rule, r.where) for r in refused.refusals] == [("echo-unsupported", "models.main")], where
        [refusal] = refused.refusals
        assert f"{provider}:{model}" in refusal.message and "reasoning_echo" in refusal.hint, refusal
        assert validate(spec, _echo_deploy(provider, model, server=server)).ok, where
    # A fallback is checked too, under its own place.
    fallback = _spec(fallback=["openai:qwen3"])
    refused = validate(fallback, _echo_deploy("openai", "qwen3", server="ollama", reasoning_echo=True))
    assert [(r.rule, r.where) for r in refused.refusals] == [("echo-unsupported", "models.main.fallback.0")]
    # Where the opt-in is honoured it passes: a model the table does not name, and one it names already.
    for model in ("qwen3-max", "deepseek-v4-pro"):
        honoured = _echo_deploy("openai", model, reasoning_echo=True)
        assert validate(_spec(model=f"openai:{model}"), honoured).ok, model
        assert honoured.providers["openai"].models[model].reasoning_echo is True
    shipped = load_deploy(DEV_DEPLOY)
    assert all(not m.reasoning_echo for p in shipped.providers.values() for m in p.models.values()), "off by default"
    # A strict bool: a string or a number is refused at load, naming the field, never read as true or false.
    for bad in ("true", "false", "yes", 1, 0, None):
        with pytest.raises(ValidationError) as invalid:
            _echo_deploy("openai", "qwen3-max", reasoning_echo=bad)
        assert [error["loc"][-1] for error in invalid.value.errors(include_input=False)] == ["reasoning_echo"], bad


# --------------------------------------------------------------------------------------------
# Ollama is sent no `num_ctx`: its OpenAI-compatible endpoint would drop it
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_ollama_requests_carry_no_num_ctx(gateway_db: BudgetDb) -> None:
    """The regression of a field that did nothing: the gateway put `options.num_ctx` (the deploy file's window) in every
    request of a model on an Ollama server, and Ollama's `/v1/chat/completions` ignores it (docs.ollama.com/api/
    openai-compatibility: "The OpenAI API does not have a way of setting the context size for a model"), so the model
    ran with Ollama's own 4,096 tokens while the engine fitted its requests in the declared window. A request that
    pretends to set the window is worse than none, so none is sent: not on the first request, not on the second after
    a tool call, not on a fallback's, and the same bytes as the model on a gateway. Streamed, as runtime drives it."""
    ollama, hosted = gateway_db.seed_run(), gateway_db.seed_run()
    on_ollama = {"census-model": {"server": "ollama", "window": 65_536}, "census-fallback": {"server": "ollama", "window": 131_072}}

    async def go(engine: AsyncEngine) -> list[dict[str, Any]]:
        bodies = []
        for run, changes in ((ollama, on_ollama), (hosted, {})):
            replies = [ToolCall("search", {"q": "fox"}), Error(429, "rate limit exceeded"), Text("the fox is found")]
            gw = gateway("openai", replies, SqlUnitOfWorkFactory(engine), fallbacks=["census-fallback"],
                         provider_changes=changes)

            @gw.agent.tool_plain
            def search(q: str) -> str:
                return f"a {q}"

            async def drain(ctx: RunContext[RunDeps], events: Any) -> None:
                async for _event in events:
                    pass

            result = await gw.agent.run("find the fox", deps=run_deps(run), event_stream_handler=drain)
            assert result.output == "the fox is found"
            bodies += [json.loads(request.body) for request in gw.transport.requests]
        return bodies

    bodies = gateway_db.run(go)
    assert [body["model"] for body in bodies] == ["census-model", "census-model", "census-fallback"] * 2
    assert [body.get("options") for body in bodies] == [None] * 6, "no `options` at all, `num_ctx` least of all"
    assert [message["role"] for message in bodies[1]["messages"]][-1] == "tool", "the second request follows a tool call"


@pytest.mark.parametrize("server", ["ollama", "vllm"])
def test_a_local_server_gets_one_system_message_at_the_start(server: str) -> None:
    """A chat template a local server runs may accept one system message, first, and nothing else: Qwen's answers HTTP 400,
    "System message must be at the beginning.", so a live agent (the engine's text, then its own instructions) answered no
    visitor. The leading ones go as one, and a note the engine puts into a later turn goes as the user's side of that turn,
    each text whole and in its place. A hosted gateway keeps what it was sent before."""
    history = [
        ModelRequest(parts=[SystemPromptPart("engine"), UserPromptPart("hello")]),
        ModelResponse(parts=[TextPart("hi")]),
        ModelRequest(parts=[SystemPromptPart("the agent was updated"), UserPromptPart("and on Sunday?")]),
    ]
    parameters = ModelRequestParameters(instruction_parts=[InstructionPart(content="agent")])

    def sent(kind: str) -> list[tuple[str, Any]]:
        model = chat_model(kind, "local-chat", OpenAIProvider(base_url=GATEWAY, api_key="unused"), ModelSettings())  # type: ignore[arg-type]
        return [(m["role"], m["content"]) for m in asyncio.run(model._map_messages(history, parameters))]  # type: ignore[attr-defined]

    kind = provider_type("openai", "local-chat", server, GATEWAY)  # type: ignore[arg-type]
    assert sent(kind) == [("system", "engine\n\nagent"), ("user", "hello"), ("assistant", "hi"),
                          ("user", "the agent was updated\n\nand on Sunday?")]
    assert [role for role, _ in sent("openai")] == ["system", "system", "user", "assistant", "system", "user"]


@pytest.mark.parametrize("server", ["ollama", "vllm"])
def test_a_local_server_gets_no_strict_tool(server: str) -> None:
    """One tool marked strict makes vLLM write every tool's call by a grammar, and that grammar refuses the way Qwen
    writes a call without arguments: the model then invented an argument (`{"path": "PROJECT.md"}`), which dispatch
    refused each time, until the turn ended. Dispatch checks every argument itself. A hosted gateway keeps the mark."""
    tool = ToolDefinition(name="list_files", parameters_json_schema={"type": "object", "properties": {}}, strict=True)

    def sent(kind: str) -> Any:
        model = chat_model(kind, "local-chat", OpenAIProvider(base_url=GATEWAY, api_key="unused"), ModelSettings())  # type: ignore[arg-type]
        return model._map_tool_definition(tool, ModelSettings())["function"].get("strict")  # type: ignore[attr-defined]

    assert sent(provider_type("openai", "local-chat", server, GATEWAY)) is None  # type: ignore[arg-type]
    assert sent("openai") is True


def test_ollama_window_is_warned_not_sent() -> None:
    """`agentogami check` is where a deploy file's Ollama user meets this: the window is a declaration Ollama must be set
    up to meet, and the warning (not a refusal: `ok` stays true) names the model, the window and the two supported
    ways to set it, so nobody reads `window: 64000` as a setting that took effect. A model on a gateway gets none."""
    for model in ("qwen3", "qwen3-max"):
        deploy = _echo_deploy("openai", model, server="ollama", window=65_536, max_output=16_384)
        report = validate(_spec(model=f"openai:{model}"), deploy)
        assert report.ok, report.refusals
        [warning] = [w for w in report.warnings if w.rule == "ollama-window"]
        assert warning.where == "models.main" and f"openai:{model}" in warning.message and "65,536" in warning.message
        assert "OLLAMA_CONTEXT_LENGTH=65536" in warning.hint and "PARAMETER num_ctx 65536" in warning.hint, warning
    fallback = validate(_spec(fallback=["openai:qwen3"]), _echo_deploy("openai", "qwen3", server="ollama"))
    assert [(w.rule, w.where) for w in fallback.warnings if w.rule == "ollama-window"] == [("ollama-window", "models.main.fallback.0")]
    assert not [w for w in validate(_spec(model="openai:qwen3"), _echo_deploy("openai", "qwen3")).warnings
                if w.rule == "ollama-window"], "a model on a gateway has no Ollama to set up"


# --------------------------------------------------------------------------------------------
# A rejected thinking signature: one repaired retry, then `Fatal` (the 02.57 review's I-1)
# --------------------------------------------------------------------------------------------

SIGNATURE_REJECTED = "messages.1.content.0: Invalid signature in thinking block"
"""Hermes's rejection (tests/agent/test_anthropic_preserved_thinking_replay.py L180), in the anthropic wire's
error body (`invalid_request_error`)."""
THINKING_MODIFIED = "messages.1.content.0: thinking blocks in the latest assistant message cannot be modified"
"""Anthropic's other wording, which Hermes names (agent/anthropic_message_convert.py L507)."""


@pytest.fixture
def unstamped_thinking_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The signed history below is built by hand, with no prefix digest on its responses, so the gateway's rule
    (`gateway/thinking.py`) would leave its thinking out before the provider sees it. These tests are about the provider's
    own repair of a rejected signature, so the rule is set aside here: every block goes to the provider as it was."""
    import agentogami.kernel.gateway.model as governed
    monkeypatch.setattr(governed, "fresh_thinking", lambda messages, parameters: list(messages))


def _signed_history() -> list[ModelMessage]:
    """An earlier turn of a Claude model on the anthropic wire, with its signed and its redacted block."""
    return [
        _user("find the fox"),
        ModelResponse(parts=[
            ThinkingPart(content=CLAUDE_THOUGHT, signature=CLAUDE_SIGNATURE, provider_name="anthropic"),
            ThinkingPart(content="", id="redacted_thinking", signature=REDACTED_DATA, provider_name="anthropic"),
            TextPart("The fox is in the den."),
        ]),
    ]


async def _drain(ctx: RunContext[RunDeps], events: Any) -> None:
    async for _event in events:
        pass


def _purposes(db: BudgetDb, gw: Any, run: Any) -> list[str]:
    """The purpose of each request's reservation, in request order, after the census matched each request to
    exactly one reservation by attempt ID, and each reservation to one request."""
    rows = db.reservations(run)
    assert gw.transport.check(row["attempt_id"] for row in rows) == []
    by_id = {row["attempt_id"]: row for row in rows}
    return [by_id[request.attempt_ids[0]]["purpose"] for request in gw.transport.requests]


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
def test_thinking_signature_rejection_retries_once_without_signed_thinking(
        gateway_db: BudgetDb, stream: bool, unstamped_thinking_kept: None) -> None:
    """Hermes's rejection (`agent/error_classifier.py:_provider_special_cases` L847-850: a 400 that names
    `thinking` and a mutation word) and its one-shot repair (`agent/turn_recovery.py:_recover_format_errors`
    L508-532: retried without the rejected blocks, "canonical messages unchanged"). Here the retry is a governed
    attempt on the same model: admitted `retry`, with no wait (Hermes `continue`s before its backoff,
    `agent/turn_api_error.py` L132-136), matched 1:1 by the census. Its request copy holds no signed block, the
    redacted one included; the stored history keeps both (send = save). Through `request` and the stream."""
    run = gateway_db.seed_run()
    history = _signed_history()
    stored = _stored(*history)

    async def go(engine: AsyncEngine) -> Any:
        replies = [Error(400, SIGNATURE_REJECTED, code="invalid_request_error"), Text("Found the hen.")]
        gw = gateway("anthropic", replies, SqlUnitOfWorkFactory(engine))
        result = await gw.agent.run("and the hen?", message_history=history, deps=run_deps(run),
                                    event_stream_handler=_drain if stream else None)
        return gw, result

    gw, result = gateway_db.run(go)
    assert result.output == "Found the hen."
    first, second = gw.transport.requests
    for signed in (CLAUDE_SIGNATURE, REDACTED_DATA):
        assert signed.encode() in first.body, "the first request replays the signed blocks"
        assert signed.encode() not in second.body, "the retry's copy holds none"
    assert CLAUDE_THOUGHT.encode() not in second.body, "not as text either"
    assert b"The fox is in the den." in second.body, "the rest of the turn is sent"
    assert _purposes(gateway_db, gw, run) == ["main", "retry"]
    assert gw.waits == []
    assert _stored(*history) == stored, "the stored history is never changed"
    assert _stored(*result.all_messages()[:2]) == stored


@pytest.mark.postgres
def test_second_thinking_signature_rejection_is_fatal(gateway_db: BudgetDb, unstamped_thinking_kept: None) -> None:
    """At most once per request (Hermes `agent/turn_retry_state.py:TurnRetryState.thinking_sig_retry_attempted`
    L33): a second rejection, though the retry sent no signed block, is `Fatal(bad_request)`, as any other 400;
    never failed over, though a fallback is set. A Responses-API `thinking_signature_invalid` is not this
    rejection (Hermes L842-846: it "must beat the Anthropic heuristic"): no repair, the plain 400."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        replies = [
            Error(400, SIGNATURE_REJECTED, code="invalid_request_error"),
            Error(400, THINKING_MODIFIED, code="invalid_request_error"),
            Text("never sent"),
        ]
        gw = gateway("anthropic", replies, SqlUnitOfWorkFactory(engine), fallbacks=["census-fallback"])
        with pytest.raises(Fatal) as caught:
            await gw.agent.run("and the hen?", message_history=_signed_history(), deps=run_deps(run))
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert (type(error), error.kind, error.status) == (Fatal, "bad_request", 400)
    assert [request.model for request in gw.transport.requests] == ["census-model", "census-model"]
    assert _purposes(gateway_db, gw, run) == ["main", "retry"]
    assert CLAUDE_SIGNATURE.encode() not in gw.transport.requests[1].body

    async def encrypted(units: SqlUnitOfWorkFactory) -> Any:
        body = Error(400, "The reasoning signature is no longer valid.", code="thinking_signature_invalid")
        with pytest.raises(ModelHTTPError) as caught:
            await gateway("openai", [body], units).model.wrapped.request([_user("hi")], None, PARAMETERS)
        return caught.value

    typed = classify(offline(encrypted), "census-model")
    assert isinstance(typed, Fatal) and (typed.kind, typed.thinking_signature) == ("bad_request", False)


# --------------------------------------------------------------------------------------------
# The cache-write count on the openai wire (02.66 part 2; `_map_usage` is a private SDK name)
# --------------------------------------------------------------------------------------------

WROTE: dict[str, Any] = {
    "prompt_tokens": 53_000, "completion_tokens": 500, "total_tokens": 53_500,
    "prompt_tokens_details": {"cached_tokens": 50_000, "cache_write_tokens": 2_000},
}
"""HE's acceptance call on the openai wire: 53,000 prompt tokens, which hold the 50,000 read from the cache and the
2,000 written to it, and 500 out. pydantic_ai 1.107.1 maps `prompt_tokens`, `cached_tokens` and `completion_tokens`
only (`models/openai.py:_map_usage` L4223-4261), so without the gateway's reader the write count is never set."""
WROTE_COUNTS = (53_000, 50_000, 2_000, 500)
"""The counts of `WROTE` as the SDK reports them: `input_tokens` is the provider's own cache-inclusive total, and
`usage_cost` (`gateway/pricing.py`) takes both cache counts off it."""
WIRE_CLASSES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "openai": ("openai", "gpt-5.5", {}),
    "claude_on_the_openai_wire": ("claude", SONNET, {}),
    "gemini": ("gemini", "gemini-3-pro-preview", {}),
    "reasoning_content": ("reasoning_content", "deepseek-v4-pro", {}),
    "local": ("local", "qwen3:32b", {"server": "ollama", "window": 65_536}),
}
"""Every model class `chat_model` builds on the openai wire, by case: its provider type, a model of that type, and the
provider changes that make the type (`provider_type`)."""


def _counts(response: ModelResponse) -> tuple[int, int, int, int]:
    usage = response.usage
    return usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens, usage.output_tokens


def _usage_seen(usage: dict[str, Any], *, streamed: bool, kind: str = "openai") -> ModelResponse:
    """The response of one request, a whole response or a stream of one text delta, to a model of `WIRE_CLASSES[kind]`
    on the openai wire whose provider reports `usage`."""
    expected, model_name, changes = WIRE_CLASSES[kind]

    async def go(units: SqlUnitOfWorkFactory) -> ModelResponse:
        reply = _stream({"role": "assistant", "content": "ok"}, usage=usage) if streamed else _completion({"content": "ok"}, usage=usage)
        [model] = _chain(units, Replies(reply), _provider("openai", model_name, **changes))
        return await _ask(model, [_user("hi")], stream=streamed)

    assert provider_type("openai", model_name, changes.get("server", "gateway"), GATEWAY) == expected
    return offline(go)


@pytest.mark.parametrize("streamed", [False, True], ids=["response", "stream"])
@pytest.mark.parametrize("kind", list(WIRE_CLASSES))
def test_every_openai_wire_class_reads_the_write_count(kind: str, streamed: bool) -> None:
    """Gateway-budget.md section 5 row 02.66 (part 2), the cost of a call that wrote to the cache is the write
    at the file's write rate, on both wires. Every class `chat_model` builds on the openai wire reads the count the
    SDK does not, from a whole response and from a stream: plain OpenAI and Claude on that wire, Gemini, a
    `reasoning_content` model (behind `ThinkingReplay`) and a local one. The input count is not touched.
    """
    assert _counts(_usage_seen(WROTE, streamed=streamed, kind=kind)) == WROTE_COUNTS


def _details(**fields: Any) -> dict[str, Any]:
    return {"prompt_tokens_details": {"cached_tokens": 50_000, **fields}}


@pytest.mark.parametrize("streamed", [False, True], ids=["response", "stream"])
@pytest.mark.parametrize(
    ("extra", "written"),
    [
        # Hermes's own case: `tests/agent/test_usage_pricing.py:test_normalize_usage_openai_prefers_nested_cache_write_tokens` (L604-617).
        pytest.param({**_details(cache_write_tokens=200, cache_creation_input_tokens=300),
                      "cache_creation_input_tokens": 400, "cache_write_tokens": 500, "_cache_creation_input_tokens": 600},
                     200, id="nested_write_field_first"),
        pytest.param({**_details(cache_write_tokens=0, cache_creation_input_tokens=300), "cache_creation_input_tokens": 400},
                     300, id="a_zero_falls_to_the_next"),
        pytest.param({**_details(cache_creation_input_tokens=300), "cache_creation_input_tokens": 400}, 300,
                     id="nested_creation_before_top_level"),
        pytest.param({**_details(), "cache_creation_input_tokens": 400, "cache_write_tokens": 500}, 400,
                     id="top_level_creation_before_top_level_write"),
        pytest.param({**_details(), "cache_write_tokens": 500, "_cache_creation_input_tokens": 600}, 500,
                     id="top_level_write_before_the_gateway_field"),
        pytest.param({**_details(), "_cache_creation_input_tokens": 600}, 600, id="the_gateway_field_last"),
        # A value that is not a count is skipped, not read: the next field that holds one wins.
        pytest.param({**_details(cache_creation_input_tokens="300"), "cache_write_tokens": 500}, 500, id="a_text_is_skipped"),
        pytest.param({**_details(cache_creation_input_tokens=True), "cache_write_tokens": 500}, 500, id="a_bool_is_skipped"),
        pytest.param({**_details()}, 0, id="no_field_is_none"),
    ],
)
def test_the_first_write_field_that_holds_a_count_wins(extra: dict[str, Any], written: int, streamed: bool) -> None:
    """The fields read, in Hermes's order (`agent/usage_pricing.py:_first_nonzero` L373-375 over `_CHAT_USAGE_SHAPE`'s
    4th tuple, L600-603): `prompt_tokens_details.cache_write_tokens`, `prompt_tokens_details.cache_creation_input_
    tokens`, `cache_creation_input_tokens`, `cache_write_tokens`; then the legacy gateway's `_cache_creation_input_
    tokens` (`agentogami/providers/openai_compat.py:_cache_write_tokens`: the field the gateway's own replies carry).
    The first that holds a count wins, and a zero or a value that is not a count falls through to the next."""
    usage = {"prompt_tokens": 53_000, "completion_tokens": 500, "total_tokens": 53_500, **extra}
    assert _usage_seen(usage, streamed=streamed).usage.cache_write_tokens == written


NOT_A_COUNT: list[Any] = [
    pytest.param(True, id="a_bool"),
    pytest.param(-5, id="negative"),
    pytest.param("2000", id="a_text"),
    pytest.param(None, id="null"),
    pytest.param(2000.5, id="a_fraction"),
]
DECLARED_NOT_A_COUNT = [pytest.param(-5, id="negative"), pytest.param(None, id="null"), pytest.param(2000.5, id="a_fraction")]


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")  # the SDK's model holds a float count
@pytest.mark.parametrize(
    ("where", "bad"),
    [pytest.param(("prompt_tokens_details", "cache_creation_input_tokens"), bad.values[0], id=f"nested_field-{bad.id}")
     for bad in NOT_A_COUNT]
    + [pytest.param(("_cache_creation_input_tokens",), bad.values[0], id=f"gateway_field-{bad.id}") for bad in NOT_A_COUNT]
    + [pytest.param(("prompt_tokens_details", "cache_write_tokens"), bad.values[0], id=f"declared_field-{bad.id}")
       for bad in DECLARED_NOT_A_COUNT],
)
def test_a_streamed_write_count_that_is_not_a_whole_number_is_not_read(where: tuple[str, ...], bad: Any) -> None:
    """A write count that is not a non-negative whole number is not read (a bool is not a count): `true` is not one
    token. On a stream, the chunk reaches the reader as the client built it. Not for the one field openai 2.45.0
    declares, `prompt_tokens_details.cache_write_tokens` (an `int | None`): its client turns `true` into 1 and `"2000"`
    into 2000 when it builds the model (`_models.py:construct_type`), before the hook, on a stream and a response alike
    (and pydantic_ai fails a non-streamed response on a fraction there: `models/openai.py:_validate_completion`
    L1042-1047), so only a negative, a null and a fraction can be tested on it. The price ports hold the plain
    response (`test_legacy_ports.py`)."""
    usage: dict[str, Any] = {**WROTE, "prompt_tokens_details": {"cached_tokens": 50_000}}
    node = usage
    for hop in where[:-1]:
        node = node.setdefault(hop, {})
    node[where[-1]] = bad
    assert _counts(_usage_seen(usage, streamed=True)) == (53_000, 50_000, 0, 500)


def _continuous_stream(usages: list[dict[str, Any]]) -> bytes:
    """A stream of three text chunks that each carry the usage so far (`continuous_usage_stats`), the finish chunk
    with the second-last usage, then the usage-only chunk with the last."""
    head = {"id": "chatcmpl-probe", "object": "chat.completion.chunk", "created": 1, "model": "probe"}
    events = [
        {**head, "choices": [{"index": 0, "delta": {"role": "assistant", "content": word}, "finish_reason": None}],
         "usage": usage}
        for word, usage in zip(("a ", "b ", "c"), usages)
    ]
    events.append({**head, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usages[-2]})
    events.append({**head, "choices": [], "usage": usages[-1]})
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode() + b"data: [DONE]\n\n"


def test_a_streamed_write_count_is_counted_once() -> None:
    """The SDK adds each chunk's usage to the stream's total (`OpenAIStreamedResponse._get_event_iterator` L3229-3240),
    and the reader sets the write count on each chunk's own usage, so the usage chunk's 2,000 is the stream's 2,000,
    not 4,000: once from the usage chunk the SDK asks for (`stream_options.include_usage`), and, when a provider is asked
    for `openai_continuous_usage_stats`, from the last chunk's cumulative usage (the SDK replaces the total there, not
    adds), the reader keeping no count of its own."""
    assert _counts(_usage_seen(WROTE, streamed=True)) == WROTE_COUNTS
    cumulative = [
        {"prompt_tokens": 53_000, "completion_tokens": tokens, "total_tokens": 53_000 + tokens,
         "prompt_tokens_details": {"cached_tokens": 50_000, "cache_write_tokens": written}}
        for tokens, written in ((100, 500), (200, 1_000), (300, 1_500), (500, 2_000), (500, 2_000))
    ]

    async def go(units: SqlUnitOfWorkFactory) -> ModelResponse:
        [model] = _chain(units, Replies(_continuous_stream(cumulative)), _provider("openai", "gpt-5.5"))
        settings: Any = {"openai_continuous_usage_stats": True}
        async with model.request_stream([_user("hi")], settings, PARAMETERS) as streamed:
            async for _event in streamed:
                pass
        return streamed.get()

    assert _counts(offline(go)) == WROTE_COUNTS


def test_a_write_count_the_sdk_mapped_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A release that maps the write count itself is not overridden: the reader
    sets a count only when the SDK's usage holds none. A fake SDK mapping, on the response and on the stream's usage
    chunk."""
    mapped = RequestUsage(input_tokens=53_000, cache_read_tokens=50_000, cache_write_tokens=7, output_tokens=500)
    monkeypatch.setattr(OpenAIChatModel, "_map_usage", lambda self, response: replace(mapped))
    monkeypatch.setattr(
        OpenAIStreamedResponse, "_map_usage",
        lambda self, chunk: replace(mapped) if chunk.usage is not None else RequestUsage(),
    )
    for streamed in (False, True):
        assert _counts(_usage_seen(WROTE, streamed=streamed)) == (53_000, 50_000, 7, 500), streamed


def test_the_sdk_calls_the_usage_hook_once_for_a_response_and_once_for_each_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_map_usage` is a private SDK name, pinned in `tests/contracts/test_sdk_pins.py` (A.1 provider types
    (02.66)), and this is its seam: if the SDK stopped calling it on the response, or on a stream's chunks (as its
    Responses model already calls the module-level helper directly, `models/openai.py` L1871 and L2182), the write
    count would silently stop being read and the call would be priced at the fresh input rate. The fake bodies go
    through the SDK's own paths (the real client parses them into `ChatCompletion` and `ChatCompletionChunk`):
    the hook is reached once for a whole response and once for each chunk of a stream (a text delta, the finish chunk,
    the usage chunk), the last one carrying the usage; a second call on one response would count its usage twice."""
    seen: list[Any] = []
    sdk_response_hook, sdk_chunk_hook = OpenAIChatModel._map_usage, OpenAIStreamedResponse._map_usage

    def response_hook(self: Any, response: Any) -> RequestUsage:
        seen.append(response)
        return sdk_response_hook(self, response)

    def chunk_hook(self: Any, chunk: Any) -> RequestUsage:
        seen.append(chunk)
        return sdk_chunk_hook(self, chunk)

    monkeypatch.setattr(OpenAIChatModel, "_map_usage", response_hook)
    monkeypatch.setattr(OpenAIStreamedResponse, "_map_usage", chunk_hook)
    assert _counts(_usage_seen(WROTE, streamed=False)) == WROTE_COUNTS
    [response] = seen
    assert isinstance(response, ChatCompletion) and response.usage is not None and response.usage.prompt_tokens == 53_000
    seen.clear()
    assert _counts(_usage_seen(WROTE, streamed=True)) == WROTE_COUNTS
    assert len(seen) == 3 and all(isinstance(chunk, ChatCompletionChunk) for chunk in seen)
    assert [chunk.usage is not None for chunk in seen] == [False, False, True]


# --------------------------------------------------------------------------------------------
# One request, one user turn: what the request tail adds rides in the person's own message
# --------------------------------------------------------------------------------------------

PERSON = "Weekly report please.\nweek_start,channel,revenue\n2026-11-16,Online,120.50"
NOTE = "The person writes in English: reply in English.\n\nToday is 2026-11-28 (UTC)."
"""What the request tail appends to a request as user parts after the person's message (`context/tail.py:with_stated`): the
reply-language line and the date, as the round-3 Terra agents received them (model-gap review 2026-11-29, 2.1)."""


def _openai_sent(kind: str, messages: Sequence[ModelMessage]) -> dict[str, Any]:
    """The Chat Completions body a model of `WIRE_CLASSES[kind]` sends for `messages`."""
    _, model_name, changes = WIRE_CLASSES[kind]
    transport = Replies(_completion({"content": "ok"}))

    async def go(units: SqlUnitOfWorkFactory) -> None:
        [model] = _chain(units, transport, _provider("openai", model_name, **changes))
        await _ask(model, messages)

    offline(go)
    [body] = transport.sent
    return body


@pytest.mark.parametrize("kind", list(WIRE_CLASSES))
def test_the_persons_message_and_the_tail_are_one_user_message_on_the_openai_wire(kind: str) -> None:
    """A request whose last message holds the person's text and the tail's note went out
    on the openai wire as two user messages, the note last, while the anthropic wire sends one user turn of two blocks. A model
    that read the note as the person's latest message took the person's own message for "the one before" and passed the reserved
    file reference `message-1` instead of `message`: 90 refusals for Terra agents, none for Sonnet ones. Now every class
    on the openai wire sends one request's user parts as one user message, as Hermes adds its turn context to the user message's
    own content (hermes-agent@89a6e05d agent/turn_context.py:compose_user_api_content: `content + "\\n\\n" + injection`).
    An earlier turn's request and its own note merge the same way; a tool result stays a tool message, before the note."""
    call = ToolCallPart("weekly_total", {"export": "message"}, tool_call_id="call_1")
    history: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart("Hello"), UserPromptPart(NOTE)]),
        ModelResponse(parts=[TextPart("Hi, paste the export.")]),
        ModelRequest(parts=[UserPromptPart(PERSON), UserPromptPart(NOTE)]),
        ModelResponse(parts=[call]),
        ModelRequest(parts=[ToolReturnPart("weekly_total", "200.00", tool_call_id="call_1"), UserPromptPart("Step note.")]),
    ]
    body = _openai_sent(kind, history)
    turns = [(message["role"], message.get("content")) for message in body["messages"] if message["role"] != "system"]
    assert [role for role, _ in turns] == ["user", "assistant", "user", "assistant", "tool", "user"], turns
    assert turns[0][1] == "Hello\n\n" + NOTE
    assert turns[2][1] == PERSON + "\n\n" + NOTE
    assert turns[4][1] == "200.00" and turns[5][1] == "Step note."
    # the first request of a turn: the person's message is the last user message, whole, with the note in it
    first = _openai_sent(kind, history[2:3])
    users = [message for message in first["messages"] if message["role"] == "user"]
    assert len(users) == 1 and users[0]["content"] == PERSON + "\n\n" + NOTE, first["messages"]


def test_a_user_message_with_a_file_keeps_its_parts_and_takes_the_note_as_one_more_text_part() -> None:
    """Content that is already a list of parts (a file the person attached) is not flattened: the note is one more text
    part of the same user message, after the person's parts (Hermes's list path: the context rides as a text part)."""
    image = ImageUrl("https://files.example.test/receipt.png")
    body = _openai_sent("openai", [ModelRequest(parts=[UserPromptPart(["Total this receipt.", image]), UserPromptPart(NOTE)])])
    [user] = [message for message in body["messages"] if message["role"] == "user"]
    assert user["content"] == [
        {"type": "text", "text": "Total this receipt."},
        {"type": "image_url", "image_url": {"url": "https://files.example.test/receipt.png"}},
        {"type": "text", "text": NOTE},
    ]
