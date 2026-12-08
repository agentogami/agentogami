"""tests/ring1 — a ``redacted_thinking`` block inside a tool-use turn goes back unchanged (G7-R1; 05.75 prep).

The owner's answer to the pass-6 checkpoint (2026-10-04), Q4: carry ``redacted_thinking`` blocks
back unchanged, as ``thinking`` blocks already are, with a Ring-1 test inside a tool-use turn.
Card ``context_model``; pack b14 ``51999a6618cdbbb2`` (HE ``a07ebc3``), ``context_model.R3`` /
must rule C3. HE ``tools/harness/provider.py:128-131`` keeps both block kinds for this reason.

Rewritten onto the gateway (05.75 prep): the legacy cassette, loop and ``llm.render_wire`` are replaced by
``kernel.gateway.build_model``'s Anthropic-wire model (its ``ThinkingReplay`` keeps the model's own signed and
redacted blocks, ``provider_types.py``) on a transport that replays the recorded wire (``gateway_replay.WireReplay``;
the census transport scripts text and tool calls, not reasoning blocks). The recorded data is the same: response 1
is a hand-written wire reply (a signed ``thinking`` block, a ``redacted_thinking`` block, a ``tool_use`` block), and
the body request 2 must be is computed from hand-written wire blocks — request 1's body plus the assistant turn exactly
as the provider sent it and the ``tool_result`` turn. So the expected body does not come from the serializer under test:
if the gateway's model drops or alters either reasoning block, request 2 differs from it.
Complements tests/kernel/gateway/test_provider_types.py (`test_thinking_replay[claude]`): that test pins which
blocks go back and which do not across provider types; this one pins the whole tool-use round trip.
"""

from __future__ import annotations

import copy

from gateway_replay import WireReplay, ask, messages_body, model_on, run
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

PROMPT = "please echo hi"
OPAQUE = "EnRedactedRing1Blob+/=never-real-0002"     # a stand-in payload, never real

THINKING = {"type": "thinking", "thinking": "Call echo with hi.", "signature": "sig-ring1-01"}
REDACTED = {"type": "redacted_thinking", "data": OPAQUE}
TOOL_USE = {"type": "tool_use", "id": "toolu_ring1_01", "name": "echo", "input": {"text": "hi"}}
ANSWER = "All done: echo: hi"


def _first_reply(blocks: list[dict]) -> dict:
    return messages_body(*blocks, stop="tool_use", input_tokens=120, output_tokens=40)


def _second_reply() -> dict:
    return messages_body({"type": "text", "text": ANSWER}, input_tokens=180, output_tokens=8)


def _returned() -> ModelRequest:
    return ModelRequest(parts=[ToolReturnPart(tool_name="echo", content="echo: hi", tool_call_id="toolu_ring1_01")])


def _round_trip(blocks: list[dict]) -> tuple[WireReplay, ModelResponse, ModelResponse]:
    """Request 1, then request 2 carrying the stored first response and the tool result."""
    transport = WireReplay(_first_reply(blocks), _second_reply())

    async def go(units) -> tuple[ModelResponse, ModelResponse]:
        model = model_on(units, transport, "anthropic")
        user = ModelRequest(parts=[UserPromptPart(PROMPT)])
        first = await ask(model, [user])
        second = await ask(model, [user, first, _returned()])
        return first, second

    first, second = run(go)
    return transport, first, second


def test_a_redacted_block_inside_a_tool_use_turn_replays() -> None:
    transport, first, second = _round_trip([THINKING, REDACTED, TOOL_USE])
    # The parse keeps both reasoning blocks and the call.
    assert first.parts[:2] == [
        ThinkingPart(content="Call echo with hi.", signature="sig-ring1-01", provider_name="anthropic"),
        ThinkingPart(content="", id="redacted_thinking", signature=OPAQUE, provider_name="anthropic"),
    ]
    assert [p for p in first.parts if isinstance(p, ToolCallPart)][0].tool_call_id == "toolu_ring1_01"
    # The expected request 2 is hand-written: request 1's body, then the assistant turn as the provider sent it
    # and the tool_result turn.
    sent_1, sent_2 = transport.sent
    assistant = sent_2["messages"][-2]
    assert assistant == {"role": "assistant", "content": [THINKING, REDACTED, TOOL_USE]}
    result = sent_2["messages"][-1]
    assert result["role"] == "user"
    assert [(b["type"], b["tool_use_id"], b["content"]) for b in result["content"]] == [
        ("tool_result", "toolu_ring1_01", [{"type": "text", "text": "echo: hi"}])]
    assert sent_2["messages"][:-2] == sent_1["messages"], "the earlier turns go back as they were"
    # The run finishes on the second answer; the opaque payload never surfaces as text.
    assert [p.content for p in second.parts if isinstance(p, TextPart)] == [ANSWER]
    shown = [p.content for response in (first, second) for p in response.parts if isinstance(p, TextPart)]
    assert shown and all(OPAQUE not in text for text in shown)


def test_the_body_would_catch_a_dropped_or_altered_block() -> None:
    # The forbidden requests — the block dropped, its data changed, or turned into a thinking block — each
    # differ from what the provider must receive.
    def second_request(blocks: list[dict], *, mutate=None) -> bytes:
        transport = WireReplay(_first_reply(blocks), _second_reply())

        async def go(units) -> None:
            model = model_on(units, transport, "anthropic")
            user = ModelRequest(parts=[UserPromptPart(PROMPT)])
            first = await ask(model, [user])
            if mutate is not None:
                first = mutate(first)
            await ask(model, [user, first, _returned()])

        run(go)
        return transport.raw[1]

    def drop_redacted(response: ModelResponse) -> ModelResponse:
        return ModelResponse(parts=[p for p in response.parts if getattr(p, "id", None) != "redacted_thinking"])

    def alter_redacted(response: ModelResponse) -> ModelResponse:
        parts = copy.deepcopy(response.parts)
        for part in parts:
            if getattr(part, "id", None) == "redacted_thinking":
                part.signature = OPAQUE + "x"
        return ModelResponse(parts=parts)

    def as_thinking(response: ModelResponse) -> ModelResponse:
        parts = copy.deepcopy(response.parts)
        for part in parts:
            if getattr(part, "id", None) == "redacted_thinking":
                part.id = None
        return ModelResponse(parts=parts)

    blocks = [THINKING, REDACTED, TOOL_USE]
    good = second_request(blocks)
    variants = {good, second_request(blocks, mutate=drop_redacted), second_request(blocks, mutate=alter_redacted),
                second_request(blocks, mutate=as_thinking)}
    assert len(variants) == 4


def test_a_reply_without_the_block_does_not_make_the_recorded_request() -> None:
    # Request 2 built from a reply WITHOUT the redacted block (what an engine that drops it would send)
    # is not the request the provider must receive when the block was there.
    with_block, _, _ = _round_trip([THINKING, REDACTED, TOOL_USE])
    without, _, _ = _round_trip([THINKING, TOOL_USE])
    assert with_block.sent[1] != without.sent[1]
    assert OPAQUE.encode() in with_block.raw[1] and OPAQUE.encode() not in without.raw[1]
