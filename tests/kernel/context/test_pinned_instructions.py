"""A built agent's pinned documents reach each request as one STATIC instruction part after the instructions, never stored.

The request tail (`context/tail.py`) owns what a request carries beyond what is stored. Its `pinned` port (compose's, the host's
retrieval port bound to the spec's pins, `compose/composer._pinned_block`) is read before every request with the run's identity, and
its text becomes the last instruction part, marked static (`InstructionPart(dynamic=False)`), so the provider's system cache marker
(on the last static part, `models/anthropic.py:_map_message`) covers it. It is not a user part and never reaches the history:

- `test_the_pinned_text_is_the_last_static_instruction_part_and_nothing_else_changes`
- `test_the_same_pinned_text_gives_the_same_parameters_on_every_request`
- `test_no_pinned_text_sends_the_request_as_it_came` (an agent with no pins: the very same request object)
- `test_a_port_that_returns_something_else_fails_closed`
- `test_the_documents_placed_are_recorded_before_the_first_request_and_not_again`
- `test_a_request_whose_documents_cannot_be_recorded_is_not_sent`
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

from compose_harness import SeededRun, run_deps  # noqa: E402
from pydantic_ai import RunContext  # noqa: E402
from pydantic_ai.messages import InstructionPart, ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart  # noqa: E402
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from pydantic_ai.usage import RunUsage  # noqa: E402

from agentogami.contracts import Limits, RunFence, RunScope  # noqa: E402
from agentogami.kernel.context.in_view import InView  # noqa: E402
from agentogami.kernel.context.tail import RequestTail, VolatileStateFailed  # noqa: E402

PINNED = '<untrusted_tool_result source="pinned_documents">\nRefunds within 14 days.\n</untrusted_tool_result>'
DOCUMENTS = (("src-1", "refunds.pdf"),)
INSTRUCTIONS = [InstructionPart(content="You answer for Blue Door Bakery.", dynamic=False)]


def _deps() -> Any:
    run = SeededRun(run_id="run-1", segment_id="seg-1", fence=RunFence(run_id="run-1", generation=1))
    limits = Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=500_000)
    return run_deps(run, RunScope(allowed_tools=frozenset({"t"}), limits=limits, depth=0,
                                  deadline=datetime(2030, 1, 1, tzinfo=timezone.utc)))


def _send(tail: RequestTail, messages: list[ModelMessage], parameters: ModelRequestParameters, *, step: int = 1, sent=None):
    model = TestModel()
    seen: list[ModelRequestContext] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        seen.append(context)
        if sent is not None:
            sent.append("sent")
        return ModelResponse(parts=[TextPart("ok")])

    request = ModelRequestContext(model=model, messages=messages, model_settings=None, model_request_parameters=parameters)
    ctx = RunContext(deps=_deps(), model=model, usage=RunUsage(), messages=messages, run_step=step)
    asyncio.run(tail.wrap_model_request(ctx, request_context=request, handler=handler))
    return request, seen


def _question() -> list[ModelMessage]:
    return [ModelRequest(parts=[UserPromptPart(content="How long do I have for a refund?")])]


def test_the_pinned_text_is_the_last_static_instruction_part_and_nothing_else_changes() -> None:
    asked = []

    async def pinned(identity):
        asked.append(identity.run_id)
        return InView(PINNED, DOCUMENTS)
    messages = _question()
    parameters = ModelRequestParameters(instruction_parts=list(INSTRUCTIONS))
    request, [sent] = _send(RequestTail(pinned=pinned), messages, parameters)
    parts = sent.model_request_parameters.instruction_parts
    assert parts == [*INSTRUCTIONS, InstructionPart(content=PINNED, dynamic=False)]
    assert asked == ["run-1"]
    # never a user part, and nothing of it in the history the run stores or in the request it was given
    assert sent.messages == messages and all(PINNED not in str(message) for message in sent.messages)
    assert request.model_request_parameters.instruction_parts == INSTRUCTIONS and parameters.instruction_parts == INSTRUCTIONS


def test_the_same_pinned_text_gives_the_same_parameters_on_every_request() -> None:
    async def pinned(identity):
        return InView(PINNED, DOCUMENTS)
    first = _send(RequestTail(pinned=pinned), _question(), ModelRequestParameters(instruction_parts=list(INSTRUCTIONS)))[1][0]
    second = _send(RequestTail(pinned=pinned), _question(), ModelRequestParameters(instruction_parts=list(INSTRUCTIONS)))[1][0]
    assert first.model_request_parameters == second.model_request_parameters


def test_no_pinned_text_sends_the_request_as_it_came() -> None:
    async def pinned(identity):
        return None
    for tail in (RequestTail(), RequestTail(pinned=pinned)):
        request, [sent] = _send(tail, _question(), ModelRequestParameters(instruction_parts=list(INSTRUCTIONS)))
        assert sent is request


def test_a_port_that_returns_something_else_fails_closed() -> None:
    for other in (PINNED, {"text": PINNED}):
        async def pinned(identity, other=other):
            return other
        with pytest.raises(VolatileStateFailed, match="pinned documents"):
            _send(RequestTail(pinned=pinned), _question(), ModelRequestParameters(instruction_parts=list(INSTRUCTIONS)))


def test_the_documents_placed_are_recorded_before_the_first_request_and_not_again() -> None:
    order: list[Any] = []

    async def pinned(identity):
        return InView(PINNED, DOCUMENTS)

    async def record(identity, documents):
        order.append((identity.run_id, documents))
    tail = RequestTail(pinned=pinned, record_in_view=record)
    for step in (1, 2, 3):
        _send(tail, _question(), ModelRequestParameters(instruction_parts=list(INSTRUCTIONS)), step=step, sent=order)
    assert order == [("run-1", DOCUMENTS), "sent", "sent", "sent"]


def test_a_request_whose_documents_cannot_be_recorded_is_not_sent() -> None:
    order: list[Any] = []

    async def pinned(identity):
        return InView(PINNED, DOCUMENTS)

    async def record(identity, documents):
        raise RuntimeError("the run moved on")
    with pytest.raises(RuntimeError, match="moved on"):
        _send(RequestTail(pinned=pinned, record_in_view=record), _question(),
              ModelRequestParameters(instruction_parts=list(INSTRUCTIONS)), sent=order)
    assert order == []
