"""The history carries assistant thinking blocks (empty text plus a signature)
although no thinking parameter is set. With `cache: on`, a cached prefix holds them, so they must go back
byte-identical on every call: within a run (the stored parts themselves) and after the history is reloaded from the
database for the next turn (a JSON round trip of the stored messages).

Precautions: the claude rule's own copy (`ThinkingReplay._replayed`, own signed blocks byte for byte, unsigned
ones dropped) and the SDK's own Anthropic mapping (`AnthropicModel._map_message`, pinned SDK 1.107.1); an unsigned
block is dropped the same way both times, so the prefix does not move either.
"""
from __future__ import annotations

import asyncio
import json

from pydantic_ai.messages import (ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, ThinkingPart,
                                  ToolCallPart, ToolReturnPart, UserPromptPart)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from agentogami.kernel.gateway.provider_types import ThinkingReplay


def _wire(messages) -> str:
    model = AnthropicModel("claude-test", provider=AnthropicProvider(api_key="test"))
    replay = ThinkingReplay(model, "claude")
    _, params = asyncio.run(model._map_message(replay._replayed(list(messages)), ModelRequestParameters(), {}))
    return json.dumps(params, sort_keys=True, default=str)


def _history():
    return [
        ModelRequest(parts=[UserPromptPart("Design it")]),
        ModelResponse(parts=[ThinkingPart(content="", signature="c2lnbmVk", provider_name="anthropic"),
                             ThinkingPart(content="cut before its signature", provider_name="anthropic"),
                             ToolCallPart("record_needs", {"statements": "Answer FAQs"}, tool_call_id="c1")],
                      provider_name="anthropic"),
        ModelRequest(parts=[ToolReturnPart("record_needs", "recorded S1", tool_call_id="c1")]),
        ModelResponse(parts=[ThinkingPart(content="", signature="c2lnbmVkMg==", provider_name="anthropic"),
                             TextPart("Here is the draft.")], provider_name="anthropic"),
    ]


def test_signed_thinking_goes_back_byte_identical_within_a_run_and_after_a_reload():
    history = _history()
    first, again = _wire(history), _wire(history)
    reloaded = _wire(ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(history)))
    assert first == again == reloaded
    sent = json.loads(first)
    thinking = [block for message in sent for block in message["content"]
                if isinstance(block, dict) and block.get("type") == "thinking"]
    assert thinking == [{"signature": "c2lnbmVk", "thinking": "", "type": "thinking"},
                        {"signature": "c2lnbmVkMg==", "thinking": "", "type": "thinking"}]
    assert "cut before its signature" not in first  # unsigned: dropped, every time


def test_a_longer_history_starts_with_the_same_bytes():
    """The prefix property itself: the next call's messages begin with exactly the previous call's."""
    history = _history()
    before = json.loads(_wire(history[:3]))
    after = json.loads(_wire(history + [ModelRequest(parts=[UserPromptPart("and now?")])]))
    assert after[:len(before)] == before
