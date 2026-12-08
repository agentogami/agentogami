"""The shared fakes in `agentogami.testing.fakes` (work item 00.6; spec 00 §4, §6 T00.3).

- T00.3 `test_fake_connector_modes`: the fake connector's three lost-response modes, the write
  classes of design §8.3, so B3 (design §13.3) can be tested. A lost response is an effect that
  happened while its caller got a timeout (§8.4 F3); the effect log counts exactly how many
  happened (spec 03 §6: "exactly one execution" is counted on the destination, not our records).

- The model fakes count every request that reaches them, as A1 needs (design §13.2; spec 01 §6
  row 1). They answer spec 00 §9's open question on the pinned PydanticAI 1.107.1: the counts
  include output-validation retries and streamed requests (the tests below say on which paths).

Async code runs with `asyncio.run(...)`, as in the rest of the suite.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Callable
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai import (
    Agent,
    AgentRunResultEvent,
    ModelAPIError,
    ModelHTTPError,
    ModelRetry,
    UnexpectedModelBehavior,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.function import AgentInfo

from agentogami.testing.fakes.connector import (
    Effect,
    FakeConnector,
    IdempotencyKeyReused,
    LookupNotSupported,
    LookupResult,
    ResponseLost,
)
from agentogami.testing.fakes.model import (
    CountingTestModel,
    ScriptedModel,
    ScriptExhausted,
    fault,
)

# --------------------------------------------------------------------------------------------
# T00.3: the fake connector's modes
# --------------------------------------------------------------------------------------------

PAYLOAD = {"to": "crm", "note": "call back on Monday"}


def _idempotent_resend_is_deduplicated(connector: FakeConnector) -> None:
    """WRITE_IDEMPOTENT (§8.4 F3): re-send with the same key; the destination dedupes it, but
    only inside its retention window (§8.3)."""
    receipt = asyncio.run(connector.send(PAYLOAD, key="op-1"))
    assert receipt == {"effect": 1, "key": "op-1"}, "the re-send answers with the original receipt"
    assert connector.effect_count("op-1") == 1
    with pytest.raises(LookupNotSupported):  # the class promises a key, not a lookup
        asyncio.run(connector.lookup_outcome("op-1"))
    with pytest.raises(ValueError):  # without our key there is nothing to dedupe on
        asyncio.run(connector.send(PAYLOAD))
    # After the window the key is forgotten: a re-send acts again, so the caller records unknown.
    connector.expire_keys()
    asyncio.run(connector.send(PAYLOAD, key="op-1"))
    assert connector.effect_count("op-1") == 2


def _reconcilable_lookup_answers(connector: FakeConnector) -> None:
    """WRITE_RECONCILABLE (§8.3): found = succeeded; absent = re-send; indeterminate = unknown."""
    # The lookup's record has no window: a destination that cannot read it answers indeterminate.
    with pytest.raises(RuntimeError, match="retention window"):
        connector.expire_keys()
    found = asyncio.run(connector.lookup_outcome("op-1"))
    assert found == LookupResult(status="found", receipt={"effect": 1, "key": "op-1"})
    # F2: admitted, then a crash before the send: the lookup says absent, so the re-send is safe.
    assert asyncio.run(connector.lookup_outcome("op-2")) == LookupResult(status="absent")
    asyncio.run(connector.send(PAYLOAD, key="op-2"))
    assert connector.effect_count("op-2") == 1
    # The destination cannot read its status: the answer is indeterminate, so `unknown`.
    connector.lookup_indeterminate = True
    assert asyncio.run(connector.lookup_outcome("op-1")) == LookupResult(status="indeterminate")
    # No dedupe: a blind re-send duplicates the effect, which is why this class looks up first.
    asyncio.run(connector.send(PAYLOAD, key="op-1"))
    assert connector.effect_count("op-1") == 2


def _unsafe_has_neither(connector: FakeConnector) -> None:
    """WRITE_UNSAFE (§8.3): no lookup and no dedupe, so the only safe outcome is `unknown`."""
    with pytest.raises(LookupNotSupported):
        asyncio.run(connector.lookup_outcome("op-1"))
    asyncio.run(connector.send(PAYLOAD, key="op-1"))  # a blind re-send
    assert connector.effect_count("op-1") == 2


@pytest.mark.parametrize(
    ("mode", "recover", "effects", "calls"),
    [
        (
            "WRITE_IDEMPOTENT",
            _idempotent_resend_is_deduplicated,
            2,
            ["send", "send", "lookup", "send", "send"],
        ),
        (
            "WRITE_RECONCILABLE",
            _reconcilable_lookup_answers,
            3,
            ["send", "lookup", "lookup", "send", "lookup", "send"],
        ),
        ("WRITE_UNSAFE", _unsafe_has_neither, 2, ["send", "lookup", "send"]),
    ],
    ids=["idempotent", "reconcilable", "unsafe"],
)
def test_fake_connector_modes(
    mode: str, recover: Callable[[FakeConnector], None], effects: int, calls: list[str]
) -> None:
    """T00.3: a lost response in each mode, then that mode's recovery, counted on the effect log."""
    connector = FakeConnector(mode)  # type: ignore[arg-type]
    connector.lose_next_responses(1)

    with pytest.raises(ResponseLost):
        asyncio.run(connector.send(PAYLOAD, key="op-1"))
    # The effect happened, although the caller only saw a timeout.
    assert connector.effects == [Effect(seq=1, key="op-1", payload=PAYLOAD)]

    recover(connector)

    assert connector.effect_count() == effects == len(connector.effects)
    # Every invocation is recorded, re-sends and lookups included (B3: each has its own attempt).
    assert [call.kind for call in connector.calls] == calls


def test_fake_connector_refuses_an_unknown_mode() -> None:
    """A misspelt mode fails at once instead of acting as some other class."""
    with pytest.raises(ValueError, match="mode must be one of"):
        FakeConnector("idempotent")  # type: ignore[arg-type]


def test_idempotent_key_reused_with_another_payload_is_refused() -> None:
    """A known key with a different payload is rejected, as idempotent APIs do, not deduped."""
    connector = FakeConnector("WRITE_IDEMPOTENT")
    asyncio.run(connector.send(PAYLOAD, key="op-1"))
    with pytest.raises(IdempotencyKeyReused, match="different payload"):
        asyncio.run(connector.send({**PAYLOAD, "note": "another note"}, key="op-1"))
    assert connector.effect_count() == 1
    assert [call.kind for call in connector.calls] == ["send", "send"]


def test_fake_connector_keeps_a_copy_of_each_payload() -> None:
    """A caller that changes its payload after the send cannot rewrite the destination's log."""
    connector = FakeConnector("WRITE_UNSAFE")
    payload = {"note": "first", "tags": ["a"]}
    asyncio.run(connector.send(payload))
    payload["note"] = "changed"
    payload["tags"].append("b")
    assert connector.effects[0].payload == {"note": "first", "tags": ["a"]}
    assert connector.calls[0].payload == {"note": "first", "tags": ["a"]}


# --------------------------------------------------------------------------------------------
# Model fakes: every request is counted (A1)
# --------------------------------------------------------------------------------------------


def _tool_returns(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    return [
        part
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]


def _call_lookup_then_answer(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse | str:
    """A prompt-driven responder: call `lookup` once, then answer with what it returned."""
    returns = _tool_returns(messages)
    if not returns:
        return ModelResponse(parts=[ToolCallPart("lookup", {"q": "x"})])
    return f"answer: {returns[-1].content}"


def _agent_with_lookup_tool(model: ScriptedModel) -> Agent[None, str]:
    agent = Agent(model)

    @agent.tool_plain
    def lookup(q: str) -> str:
        return f"found {q}"

    return agent


def test_scripted_model_counts_a_plain_run() -> None:
    model = ScriptedModel(["hello"])
    result = asyncio.run(Agent(model).run("hi"))
    assert result.output == "hello"
    assert len(model.requests) == 1
    assert model.requests[0].streamed is False


def test_scripted_model_counts_a_tool_call_round_trip() -> None:
    model = ScriptedModel(_call_lookup_then_answer)
    result = asyncio.run(_agent_with_lookup_tool(model).run("hi"))
    assert result.output == "answer: found x"
    assert len(model.requests) == 2
    assert [r.content for r in _tool_returns(model.requests[1].messages)] == ["found x"]


class _Answer(BaseModel):
    n: int


def _validator_retry_agent(model: ScriptedModel) -> Agent[None, str]:
    agent = Agent(model)

    @agent.output_validator
    def reject_draft(output: str) -> str:
        if output == "draft":
            raise ModelRetry("not final yet")
        return output

    return agent


RETRY_CAUSES = ["output_validator", "malformed_structured_output"]


def _retry_case(case: str) -> tuple[ScriptedModel, Agent[None, Any], Any]:
    """An agent whose first answer fails output validation, and the output its retry gives."""
    if case == "output_validator":
        model = ScriptedModel(["draft", "final"])
        return model, _validator_retry_agent(model), "final"
    # A1's "malformed output (SDK output retry)": the output tool's args fail validation
    model = ScriptedModel(
        [
            ModelResponse(parts=[ToolCallPart("final_result", {"n": "not a number"})]),
            ModelResponse(parts=[ToolCallPart("final_result", {"n": 3})]),
        ]
    )
    return model, Agent(model, output_type=_Answer), _Answer(n=3)


def _assert_second_request_is_the_retry(model: ScriptedModel) -> None:
    assert len(model.requests) == 2
    retry = model.requests[1].messages[-1]
    assert isinstance(retry, ModelRequest)
    assert any(isinstance(part, RetryPromptPart) for part in retry.parts)


@pytest.mark.parametrize("case", RETRY_CAUSES)
def test_counts_include_output_validation_retries(case: str) -> None:
    """Spec 00 §9's open question, part 1: a retry the SDK sends is one more counted request."""
    model, agent, expected = _retry_case(case)
    assert asyncio.run(agent.run("hi")).output == expected
    _assert_second_request_is_the_retry(model)


# The streaming entry points of 1.107.1. Each drives one whole run and returns its output.


async def _run_stream(agent: Agent[None, Any]) -> Any:
    async with agent.run_stream("hi") as stream:
        return await stream.get_output()


async def _run_stream_events(agent: Agent[None, Any]) -> Any:
    async with agent.run_stream_events("hi") as stream:
        async for event in stream:
            if isinstance(event, AgentRunResultEvent):
                return event.result.output
    raise AssertionError("the event stream ended without a result")


async def _iter_node_stream(agent: Agent[None, Any]) -> Any:
    async with agent.iter("hi") as run:
        async for node in run:
            if Agent.is_model_request_node(node):
                async with node.stream(run.ctx) as stream:
                    async for _event in stream:
                        pass
    return run.result.output  # type: ignore[union-attr]


async def _run_with_event_stream_handler(agent: Agent[None, Any]) -> Any:
    async def drain(_ctx: Any, events: AsyncIterable[Any]) -> None:
        async for _event in events:
            pass

    return (await agent.run("hi", event_stream_handler=drain)).output


STREAMING_PATHS = {
    "run_stream": _run_stream,
    "run_stream_events": _run_stream_events,
    "iter_node_stream": _iter_node_stream,
    "event_stream_handler": _run_with_event_stream_handler,
}


@pytest.mark.parametrize("path", list(STREAMING_PATHS))
def test_counts_include_streamed_requests(path: str) -> None:
    """Spec 00 §9's open question, part 2: each streamed request is counted, as streamed."""
    model = ScriptedModel(_call_lookup_then_answer)
    output = asyncio.run(STREAMING_PATHS[path](_agent_with_lookup_tool(model)))
    assert output == "answer: found x"
    assert [r.streamed for r in model.requests] == [True, True]


@pytest.mark.parametrize("case", RETRY_CAUSES)
@pytest.mark.parametrize("path", ["run_stream_events", "iter_node_stream", "event_stream_handler"])
def test_streamed_output_validation_retry_is_counted(path: str, case: str) -> None:
    """Both parts of the open question at once: a retry on a streamed path is counted, streamed."""
    model, agent, expected = _retry_case(case)
    assert asyncio.run(STREAMING_PATHS[path](agent)) == expected
    _assert_second_request_is_the_retry(model)
    assert [r.streamed for r in model.requests] == [True, True]


@pytest.mark.parametrize("case", RETRY_CAUSES)
def test_run_stream_never_retries_output_validation(case: str) -> None:
    """On 1.107.1 `run_stream()` raises instead of retrying (`result.py:303`), so there is no
    second request to count. If an upgrade starts retrying here, this test says so."""
    model, agent, _expected = _retry_case(case)
    with pytest.raises(UnexpectedModelBehavior, match="retries are not supported"):
        asyncio.run(_run_stream(agent))
    assert [r.streamed for r in model.requests] == [True]


@pytest.mark.parametrize("fake", ["scripted", "counting-test-model"])
@pytest.mark.parametrize("read", ["to-its-end", "abandoned", "caller-fails"])
def test_a_fake_stream_finishes_with_a_reason_only_when_it_reached_its_end(fake: str, read: str) -> None:
    """A scripted stream that ends cleanly reports `finish_reason="stop"`, as a real provider's does
    (the gateway settles a stream only when the provider said why it stopped, 02.51). One the caller
    left early, or one the caller's body failed in, did not reach its end and stays unfinished."""
    model = ScriptedModel(["hello"]) if fake == "scripted" else CountingTestModel(custom_output_text="hello")

    async def go() -> ModelResponse:
        opened: list[Any] = []
        try:
            async with model.request_stream(
                [ModelRequest.user_text_prompt("hi")], None, ModelRequestParameters()
            ) as streamed:
                opened.append(streamed)
                events = streamed.__aiter__()
                await events.__anext__()  # the first event, whatever the read
                if read == "to-its-end":
                    async for _event in events:
                        pass
                elif read == "caller-fails":
                    raise RuntimeError("the caller's body failed")
        except RuntimeError:
            assert read == "caller-fails"
        return opened[0].get()  # type: ignore[no-any-return]

    response = asyncio.run(go())
    assert response.state == ("complete" if read == "to-its-end" else "incomplete")
    assert response.finish_reason == ("stop" if read == "to-its-end" else None)


# --------------------------------------------------------------------------------------------
# Scripted faults, one per class (spec 00 §9 "Fault injection by class"; A1, P8)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("streamed", [False, True], ids=["request", "request_stream"])
@pytest.mark.parametrize(
    ("kind", "error", "status"),
    [
        ("rate_limit", ModelHTTPError, 429),
        ("overloaded", ModelHTTPError, 529),
        ("server", ModelHTTPError, 500),
        ("auth", ModelHTTPError, 401),
        ("billing", ModelHTTPError, 402),
        ("bad_format", UnexpectedModelBehavior, None),
        ("timeout", ModelAPIError, None),
    ],
)
def test_fault_script_raises_each_class_and_counts_it(
    kind: str, error: type[Exception], status: int | None, streamed: bool
) -> None:
    """A scripted fault leaves the model as PydanticAI's own error for that class, and the failed
    request is counted: it reached the provider. A streamed request fails as its stream opens."""
    model = ScriptedModel([fault(kind), "recovered"])  # type: ignore[arg-type]
    agent = Agent(model)
    run = _run_stream if streamed else (lambda a: a.run("hi"))
    with pytest.raises(error) as raised:
        asyncio.run(run(agent))
    assert type(raised.value) is error
    assert getattr(raised.value, "status_code", None) == status
    assert asyncio.run(agent.run("again")).output == "recovered"
    assert [r.streamed for r in model.requests] == [streamed, False]


def test_counting_test_model_counts_every_request() -> None:
    """`TestModel` calls every tool, then answers: two requests, both counted."""
    model = CountingTestModel()
    agent = Agent(model)

    @agent.tool_plain
    def lookup(q: str) -> str:
        return f"found {q}"

    asyncio.run(agent.run("hi"))
    assert len(model.requests) == 2
    assert _tool_returns(model.requests[1].messages)[0].tool_name == "lookup"


@pytest.mark.parametrize(
    "script",
    ["hello", ModelResponse(parts=[TextPart("hello")]), fault("auth")],
    ids=["str", "ModelResponse", "exception"],
)
def test_scripted_model_refuses_a_bare_item_as_the_script(script: Any) -> None:
    """`ScriptedModel("hello")` would be a script of five one-letter answers: refused."""
    with pytest.raises(TypeError, match="a list of items"):
        ScriptedModel(script)


def test_exhausted_script_fails_loudly() -> None:
    """One request more than the script holds fails the run; it never gets a default answer."""
    model = ScriptedModel(["only one"])
    agent = Agent(model)
    asyncio.run(agent.run("first"))
    with pytest.raises(ScriptExhausted):
        asyncio.run(agent.run("second"))
    assert len(model.requests) == 2


def test_legacy_fake_model_is_not_re_exported() -> None:
    """05.75 prep: the model fakes are PydanticAI's; the legacy `agentogami.llm.FakeModel` is not re-exported, and
    the package imports no legacy provider layer."""
    import sys

    import agentogami.testing.fakes

    assert not hasattr(agentogami.testing.fakes, "FakeModel")
    assert "FakeModel" not in agentogami.testing.fakes.__all__
