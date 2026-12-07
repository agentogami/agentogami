"""tests/ring1 — record/replay conformance over the gateway (ENGINE-LAWS L10; 05.75 prep).

Ring-1 sits above Ring-0 in the eval ladder (seam -> replays -> judge -> benchmark). These tests send
the real provider serialization (`kernel.gateway.build_model`, on each wire) through the census transport
(`agentogami.testing.census.models.CensusTransport`) — offline, deterministic, zero paid calls — and prove the
adapter boundary is replay-stable: the same history gives the same wire bytes, a scripted answer replays to
the same parts every time, a tool result goes back paired to its call, and a script that runs out fails by
name. They replace the tests of the legacy `agentogami.cassette` (record/replay through the old loop and
`llm.render_wire`), which is deleted with it (05.75); the recorded wire data under tests/fixtures/cassettes
stays as data.
"""

from __future__ import annotations

import json

import pytest
from gateway_replay import MODELS, ask, model_on, run
from pydantic_ai import ModelAPIError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from agentogami.testing.census.models import CensusTransport, Text, ToolCall

WIRES = ("anthropic", "openai")
PROMPT = "please echo hi"


def _user(text: str = PROMPT) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(text)])


def _script() -> list:
    """A two-turn conversation: call echo, then a final answer."""
    return [
        ToolCall("echo", {"text": "hi"}, text="calling echo"),
        Text("All done - the greeting echoed back."),
    ]


def _shape(response: ModelResponse) -> list:
    """Structural projection of a response, without run-scoped ids (mirrors Ring-0 L10)."""
    out: list = []
    for part in response.parts:
        if isinstance(part, ToolCallPart):
            out.append(("tool", part.tool_name, json.dumps(part.args_as_dict(), sort_keys=True)))
        else:
            out.append((part.part_kind, part.content))
    return out


def _converse(wire: str) -> tuple[list, list, CensusTransport]:
    transport = CensusTransport(wire, _script())

    async def go(units) -> tuple[list, list]:
        model = model_on(units, transport, wire)
        first = await ask(model, [_user()])
        call = next(p for p in first.parts if isinstance(p, ToolCallPart))
        returned = ModelRequest(parts=[ToolReturnPart(tool_name="echo", content="echo: hi", tool_call_id=call.tool_call_id)])
        second = await ask(model, [_user(), first, returned])
        return _shape(first), _shape(second)

    first, second = run(go)
    return first, second, transport


# --------------------------------------------------------------------------- #
# Wire stability: the same history is the same bytes
# --------------------------------------------------------------------------- #

class TestRequestBody:
    @pytest.mark.parametrize("wire", WIRES)
    def test_same_history_gives_the_same_wire_bytes(self, wire: str) -> None:
        transport = CensusTransport(wire, [Text("a"), Text("b")])

        async def go(units) -> None:
            model = model_on(units, transport, wire)
            await ask(model, [_user("hello")])
            await ask(model, [_user("hello")])

        run(go)
        assert transport.requests[0].body == transport.requests[1].body

    @pytest.mark.parametrize("wire", WIRES)
    def test_body_differs_on_semantic_change(self, wire: str) -> None:
        transport = CensusTransport(wire, [Text("a"), Text("b")])

        async def go(units) -> None:
            model = model_on(units, transport, wire)
            await ask(model, [_user("hello")])
            await ask(model, [_user("goodbye")])

        run(go)
        assert transport.requests[0].body != transport.requests[1].body

    @pytest.mark.parametrize("wire", WIRES)
    def test_body_covers_tool_args(self, wire: str) -> None:
        bodies = []
        for text in ("a", "b"):
            transport = CensusTransport(wire, [Text("done")])
            call = ToolCallPart("echo", {"text": text}, tool_call_id="call_1")
            returned = ModelRequest(parts=[ToolReturnPart(tool_name="echo", content="x", tool_call_id="call_1")])

            async def go(units) -> None:
                await ask(model_on(units, transport, wire), [_user(), ModelResponse(parts=[call]), returned])

            run(go)
            bodies.append(transport.requests[0].body)
        assert bodies[0] != bodies[1]

    @pytest.mark.parametrize("wire", WIRES)
    def test_the_request_names_the_model_and_the_tool(self, wire: str) -> None:
        transport = CensusTransport(wire, [Text("a")])
        run(lambda units: ask(model_on(units, transport, wire), [_user()]))
        body = json.loads(transport.requests[0].body)
        assert body["model"] == MODELS[wire]
        tools = body["tools"]
        names = [t["name"] if wire == "anthropic" else t["function"]["name"] for t in tools]
        assert names == ["echo"]


# --------------------------------------------------------------------------- #
# Scripted answers replay through the real wire
# --------------------------------------------------------------------------- #

class TestReplay:
    @pytest.mark.parametrize("wire", WIRES)
    def test_scripted_conversation_replays_identically(self, wire: str) -> None:
        first, second, transport = _converse(wire)
        assert first == [("text", "calling echo"), ("tool", "echo", '{"text": "hi"}')]
        assert second == [("text", "All done - the greeting echoed back.")]
        assert len(transport.requests) == 2

    @pytest.mark.parametrize("wire", WIRES)
    def test_replay_is_deterministic_across_two_runs(self, wire: str) -> None:
        one = _converse(wire)[:2]
        two = _converse(wire)[:2]
        assert one == two

    @pytest.mark.parametrize("wire", WIRES)
    def test_replay_pairing_is_valid(self, wire: str) -> None:
        # The second request carries the tool result under the id the first answer gave its call.
        _, _, transport = _converse(wire)
        second = json.loads(transport.requests[1].body)
        calls = _call_ids(wire, second)
        results = _result_ids(wire, second)
        assert calls and calls == results, (calls, results)


def _call_ids(wire: str, body: dict) -> list[str]:
    ids: list[str] = []
    for message in body["messages"]:
        if message["role"] != "assistant":
            continue
        if wire == "anthropic":
            ids += [b["id"] for b in message["content"] if b["type"] == "tool_use"]
        else:
            ids += [c["id"] for c in message.get("tool_calls", [])]
    return ids


def _result_ids(wire: str, body: dict) -> list[str]:
    ids: list[str] = []
    for message in body["messages"]:
        if wire == "anthropic" and message["role"] == "user" and isinstance(message["content"], list):
            ids += [b["tool_use_id"] for b in message["content"] if b["type"] == "tool_result"]
        elif wire == "openai" and message["role"] == "tool":
            ids.append(message["tool_call_id"])
    return ids


# --------------------------------------------------------------------------- #
# A script that runs out
# --------------------------------------------------------------------------- #

class TestScriptRobustness:
    @pytest.mark.parametrize("wire", WIRES)
    def test_exhausted_script_fails_by_name_at_the_transport(self, wire: str) -> None:
        # The legacy cassette raised CassetteMiss at the client seam. The census transport records the request
        # that found no reply and raises; the SDK client turns it into its connection error.
        transport = CensusTransport(wire, [])
        with pytest.raises(ModelAPIError):
            run(lambda units: ask(model_on(units, transport, wire), [_user("unrecorded")]))
        assert len(transport.requests) == 1

    def test_the_census_names_an_exhausted_script(self) -> None:
        import asyncio

        import httpx

        transport = CensusTransport("anthropic", [])
        request = httpx.Request("POST", "https://anthropic.test/api/anthropic/v1/messages", content=b"{}")
        with pytest.raises(AssertionError, match="census exhausted"):
            asyncio.run(transport.handle_async_request(request))
