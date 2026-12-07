"""Model fakes that count every request they receive.

Work item 00.6 (spec 00 §4, the `agentogami/testing/fakes/` row). They serve design §12.5 (unit and
agent-run tests, the census) and §13.2 A1, where every model request must match one attempt
record, and spec 01 §6 row 1 (T01.12), where the fake's requests must equal the probe's records.

- `ScriptedModel`, on PydanticAI's `FunctionModel`, answers each request from a script: a list of
  items taken in order, or one responder called with what was sent.
- `CountingTestModel` is PydanticAI's `TestModel` (it calls every tool, then answers), counted.
- `RequestRecorder` is the counting mixin. A fake records each request on entry, before it
  answers, so a request that fails (a scripted fault) is counted too: it reached the "provider".
  A streamed answer that reaches its end reports `finish_reason="stop"`, as a real provider's does
  (the gateway settles only a stream that says why it stopped, 02.51); one left early or failed stays
  unfinished.
- `fault(kind)` makes one provider failure of a class (429, 529, 5xx, auth, billing, bad format,
  timeout) as PydanticAI's own exception, for a script (spec 00 §9, "Fault injection by class").

What the counts include on 1.107.1 (spec 00 §9's open question; `tests/test_testing_fakes.py`):
- output-validation retries, from an output validator's `ModelRetry` or a malformed structured
  output: yes, on `run`, `iter`, `run_stream_events` and `run(event_stream_handler=...)`;
- streamed requests: yes, on all four streaming paths, each recorded with `streamed=True`;
- but `run_stream()` never retries output validation: it raises `UnexpectedModelBehavior`
  instead (`result.py:303-306`), so there is no second request to count;
- `count_tokens` (`_agent_graph.py:957`, only with `UsageLimits.count_tokens_before_request`)
  and `compact_messages` (OpenAI compaction, `models/openai.py:4138`) also reach a provider.
  These fakes inherit `Model`'s `NotImplementedError` for both, so a run that tries them fails.

The counter sits in the fake, the innermost model, so it sees every request a provider would:
`request` (`_agent_graph.py:801`) and `request_stream` (`_agent_graph.py:651`) on 1.107.1. It
records the arguments as the agent sent them, before the model's `prepare_request` merges its
own settings and resolves the output mode (`models/__init__.py:337-407`). The SDK's own
`usage.requests` is no substitute: it also counts requests a capability skipped with
`SkipModelRequest` (`_agent_graph.py:788-793`), which reach no model.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any, Literal, Union

from pydantic_ai import ModelAPIError, ModelHTTPError, RunContext, UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import ModelRequestParameters, StreamedResponse
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.settings import ModelSettings

ScriptItem = Union[str, ModelResponse, BaseException]
"""One scripted answer: text, a whole `ModelResponse`, or an exception to raise (a fault)."""

Responder = Callable[[list[ModelMessage], AgentInfo], ScriptItem]
"""Answers each request from what was sent: prompt-driven, so it survives a process restart."""


@dataclass(frozen=True)
class RecordedRequest:
    """One request as the agent sent it, before the model's `prepare_request` (module docstring)."""

    messages: list[ModelMessage]
    """The history sent with the request (a copy of the list)."""
    model_settings: ModelSettings | None
    """The settings sent with the request, `extra_headers` included (02.50's attempt ID)."""
    parameters: ModelRequestParameters
    """The tools and output mode offered on this request."""
    streamed: bool
    """True for `request_stream`, False for `request`."""


class ScriptExhausted(AssertionError):
    """A request arrived after the script ran out: more requests than the test scripted."""


class RequestRecorder:
    """Mixin for a PydanticAI `Model`: records every request in `self.requests` before answering."""

    requests: list[RecordedRequest]

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        self._record(messages, model_settings, model_request_parameters, streamed=False)
        return await super().request(  # type: ignore[misc]
            messages, model_settings, model_request_parameters
        )

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        self._record(messages, model_settings, model_request_parameters, streamed=True)
        async with super().request_stream(  # type: ignore[misc]
            messages, model_settings, model_request_parameters, run_context
        ) as response:
            try:
                yield response
            finally:
                # A stream that ended by itself says why it stopped, as a real provider's does; the SDK's
                # fakes leave it `None`. Only the SDK's word that it reached its end counts
                # (`state == "complete"`): an abandoned, failed or cancelled-by-`cancel()` stream is not.
                if response.finish_reason is None and response.get().state == "complete":
                    response.finish_reason = "stop"

    def _record(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        parameters: ModelRequestParameters,
        *,
        streamed: bool,
    ) -> None:
        self.requests.append(
            RecordedRequest(list(messages), model_settings, parameters, streamed=streamed)
        )


# Ported from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:FakeLLMServer (with changes):
# the script is a list taken in order or one responder (`_next_main`), and every request is
# recorded (`requests`). In-process on FunctionModel instead of an HTTP server; an exhausted
# script raises instead of answering `default_text`, so an unexpected extra request fails the test.
class ScriptedModel(RequestRecorder, FunctionModel):
    """A `FunctionModel` that answers from a script and records every request (module docstring)."""

    def __init__(self, script: Sequence[ScriptItem] | Responder, *, model_name: str = "scripted"):
        if isinstance(script, (str, ModelResponse, BaseException)):
            raise TypeError(
                f"the script is a list of items or a responder, not one {type(script).__name__}:"
                " wrap it in a list"
            )
        super().__init__(self._respond, stream_function=self._stream, model_name=model_name)
        self.requests = []
        self._responder: Responder | None = script if callable(script) else None
        self._script: list[ScriptItem] = [] if callable(script) else list(script)

    def _next(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if self._responder is not None:
            item = self._responder(messages, info)
        elif self._script:
            item = self._script.pop(0)
        else:
            raise ScriptExhausted(f"request {len(self.requests)} found the script empty")
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            return ModelResponse(parts=[TextPart(item)])
        return replace(item)  # FunctionModel sets the name and usage on the object it returns

    async def _respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return self._next(messages, info)

    async def _stream(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        """The same script, streamed: one text delta per text part, one per tool call.

        A scripted fault raises before the first delta, so the stream fails as it opens, as an
        HTTP error status would.
        """
        for index, part in enumerate(self._next(messages, info).parts):
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                yield {
                    index: DeltaToolCall(
                        name=part.tool_name,
                        json_args=part.args_as_json_str(),
                        tool_call_id=part.tool_call_id,
                    )
                }
            else:
                raise TypeError(f"ScriptedModel cannot stream a {type(part).__name__}")


class CountingTestModel(RequestRecorder, TestModel):
    """PydanticAI's `TestModel` (it calls every tool, then answers), recording every request."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.requests = []


FaultKind = Literal[
    "rate_limit", "overloaded", "server", "auth", "billing", "bad_format", "timeout"
]
"""The provider failure classes a script can inject (spec 00 §9; spec 02 gateway-budget §4)."""

_FAULT_STATUS: dict[str, int] = {
    "rate_limit": 429,
    "overloaded": 529,
    "server": 500,
    "auth": 401,
    "billing": 402,
}


# Ported from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:Error, Raw (with changes): the
# scripted error status and the non-JSON body ("this is not json") become the exceptions that
# PydanticAI's own provider models raise for them, since this fake has no HTTP layer.
def fault(kind: FaultKind, *, model_name: str = "scripted") -> Exception:
    """A new provider failure of one class, as PydanticAI's provider models raise it on 1.107.1.

    - `rate_limit` 429, `overloaded` 529, `server` 500, `auth` 401, `billing` 402:
      `ModelHTTPError(status_code)` (`models/anthropic.py:250`; `models/openai.py:189`).
    - `bad_format`, a body that is not a valid response: `UnexpectedModelBehavior`
      (`models/openai.py:1078`).
    - `timeout`, no response at all: `ModelAPIError` (`models/anthropic.py:253`). It has no
      `__cause__`, where a provider's chains the SDK's connection error (`from e`), and it is no
      `TimeoutError`: classify it by its type, not by its cause.

    Put it in a script; the request that meets it raises it and is still counted. For another
    status (403, 404, 400), put `ModelHTTPError(status_code=..., model_name=...)` in the script.
    """
    if kind in _FAULT_STATUS:
        return ModelHTTPError(
            status_code=_FAULT_STATUS[kind],
            model_name=model_name,
            body={"error": {"message": f"scripted {kind}"}},
        )
    if kind == "bad_format":
        return UnexpectedModelBehavior(
            "Invalid response from the provider: scripted bad format", body="this is not json"
        )
    if kind == "timeout":
        return ModelAPIError(model_name=model_name, message="scripted timeout: no response")
    raise ValueError(f"unknown fault kind {kind!r}")
