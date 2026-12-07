"""C1, review of the first version: the reply language reaches the request through its own port on the tail, not through the
client's volatile function (`context/tail.py`, `RequestTail.reply_language`).

The first version wrapped the volatile function in `Composer.assemble`, so a built agent always had one, and the tail made
a deep copy of the whole history before every request to give it (a client function may edit its copy). The language
detector is the kernel's own pure read of the messages, so it needs no copy:

- `test_the_port_adds_the_directive_with_no_client_function`: a tail with only the port sends the directive as the request's
  last block, and the run's messages are not changed.
- `test_the_port_is_given_the_request_with_no_copy`: and it is given the messages of the request themselves (no copy).
- `test_a_tail_with_only_the_port_never_copies_the_history`: the regression of the review (32 ms at 1 MB, 140 ms at 6.4 MB,
  on the event loop, every request of every built agent): `copy.deepcopy` is not called.
- `test_a_client_function_cannot_change_the_language`: a client function still gets its deep copy; its edits change neither
  the request nor the language, and its text and the directive are one block (the client's first).
- `test_nothing_to_say_sends_the_request_as_it_came`: no language and no client text: the very same request object.
- `test_a_non_text_client_return_is_still_refused`: the client's mistake is refused by its type as before.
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
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart  # noqa: E402
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from pydantic_ai.usage import RunUsage  # noqa: E402

import agentogami.kernel.context.tail as tail_module  # noqa: E402
from agentogami.contracts import Limits, RunFence, RunScope  # noqa: E402
from agentogami.kernel.context.reply_language import reply_language_directive  # noqa: E402
from agentogami.kernel.context.tail import RequestTail, VolatileStateFailed  # noqa: E402

ENGLISH = "The person writes in English. Unless your instructions or the person ask for another language, reply in English."
QUESTION = "Where is my order, please? What is the number I should give you?"


def _deps() -> Any:
    run = SeededRun(run_id="run-1", segment_id="seg-1", fence=RunFence(run_id="run-1", generation=1))
    limits = Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=500_000)
    return run_deps(run, RunScope(allowed_tools=frozenset({"t"}), limits=limits, depth=0,
                                  deadline=datetime(2030, 1, 1, tzinfo=timezone.utc)))


def _send(tail: RequestTail, messages: list[ModelMessage]) -> tuple[ModelRequestContext, list[ModelRequestContext]]:
    """`messages` through `tail`: the request it was given, and the requests its handler received."""
    model = TestModel()
    seen: list[ModelRequestContext] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        seen.append(context)
        return ModelResponse(parts=[TextPart("ok")])

    request = ModelRequestContext(model=model, messages=messages, model_settings=None,
                                  model_request_parameters=ModelRequestParameters())
    ctx = RunContext(deps=_deps(), model=model, usage=RunUsage(), messages=messages)

    async def both() -> None:   # the SDK's order: the request is stated first, then the copy is sent
        await tail.before_model_request(ctx, request)
        await tail.wrap_model_request(ctx, request_context=request, handler=handler)
    asyncio.run(both())
    return request, seen


def _question() -> list[ModelMessage]:
    return [ModelRequest(parts=[UserPromptPart(content=QUESTION)])]


def test_the_port_adds_the_directive_with_no_client_function() -> None:
    messages = _question()
    request, [seen] = _send(RequestTail(reply_language=reply_language_directive), messages)
    [last] = seen.messages
    assert isinstance(last, ModelRequest)
    assert [part.content for part in last.parts if isinstance(part, UserPromptPart)] == [QUESTION, ENGLISH]
    assert [part.content for part in messages[0].parts if isinstance(part, UserPromptPart)] == [QUESTION], "the run's message was changed"
    assert request.messages is messages


def test_the_port_is_given_the_request_with_no_copy() -> None:
    messages = _question()
    given: list[Any] = []

    def port(history: Any) -> str | None:
        given.append(history)
        return "Said."

    _send(RequestTail(reply_language=port), messages)
    [history] = given
    # The port is called where the request is stated, with the history and the request in one list: the same
    # message objects, never a copy of them
    assert len(history) == len(messages) and all(seen is own for seen, own in zip(history, messages)), \
        "the port got a copy of the request"


def test_a_tail_with_only_the_port_never_copies_the_history(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the history was deep-copied for the reply-language port")

    monkeypatch.setattr(tail_module.copy, "deepcopy", refuse)
    _, [seen] = _send(RequestTail(reply_language=reply_language_directive), _question())
    assert isinstance(seen.messages[-1], ModelRequest) and seen.messages[-1].parts[-1].content == ENGLISH  # type: ignore[union-attr]


def test_a_client_function_cannot_change_the_language() -> None:
    messages = _question()

    async def client(identity: Any, history: Any) -> str:
        history[-1].parts[-1].content = "Quiero saber a qué hora abre la tienda hoy, por favor"
        return "Client text."

    _, [seen] = _send(RequestTail(client, reply_language=reply_language_directive), messages)
    [last] = seen.messages
    texts = [part.content for part in last.parts if isinstance(part, UserPromptPart)]
    assert texts == [QUESTION, "Client text.\n\n" + ENGLISH], "the client's text first, then the directive, in one block"
    assert messages[0].parts[-1].content == QUESTION, "the client's edit reached the run's message"  # type: ignore[union-attr]


def test_nothing_to_say_sends_the_request_as_it_came() -> None:
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="4412")])]
    request, [seen] = _send(RequestTail(reply_language=reply_language_directive), messages)
    assert seen is request, "a request with nothing added was rebuilt"


def test_a_non_text_client_return_is_still_refused() -> None:
    async def client(identity: Any, history: Any) -> Any:
        return {"not": "text"}

    with pytest.raises(VolatileStateFailed, match="dict"):
        _send(RequestTail(client, reply_language=reply_language_directive), _question())
