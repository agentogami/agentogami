"""tests/ring1 helper: the gateway's provider model on a scripted transport (05.75 prep).

Ring-1 replays what a provider answers through the real wire serialization, offline and deterministic. The
legacy `agentogami.cassette` did it for `llm.AnthropicClient`; the gateway does it for `kernel.gateway.build_model`,
whose zero-retry SDK clients take an `httpx.AsyncClient`. `model_on(transport, wire)` builds that model on any
`httpx.AsyncBaseTransport`: the census transport (`agentogami.testing.census.models.CensusTransport`) for plain
answers and tool calls, or a transport that replays recorded wire bodies. No admission runs, so no database:
`run(fn)` hands `fn` a unit-of-work factory on a database nobody listens on, as the gateway tests' `offline` does.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

_GATEWAY_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "gateway")
if _GATEWAY_TESTS not in sys.path:
    sys.path.insert(0, _GATEWAY_TESTS)

from gateway_harness import BASE_URLS, FAKE_KEY, bound, offline, price  # noqa: E402
from budget_harness import RecordingEmit, make_budget  # noqa: E402
from pydantic_ai.messages import ModelMessage, ModelResponse  # noqa: E402
from pydantic_ai.models import Model, ModelRequestParameters  # noqa: E402
from pydantic_ai.tools import ToolDefinition  # noqa: E402

from agentogami.contracts import Secret  # noqa: E402
from agentogami.kernel.gateway import ProviderModel, Wire, build_model  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402

MODELS: dict[str, str] = {"anthropic": "claude-sonnet-4-6", "openai": "gpt-5.5"}
ECHO = ToolDefinition(
    name="echo", description="Echo the given text back.",
    parameters_json_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
)
PARAMETERS = ModelRequestParameters(function_tools=[ECHO])


def model_on(units: SqlUnitOfWorkFactory, transport: httpx.AsyncBaseTransport, wire: Wire) -> Model:
    """The role's model as `build_model` makes it, on `transport`; `.chain[0]` is the link `GovernedModel` sends through."""
    provider = ProviderModel(wire=wire, base_url=BASE_URLS[wire], model_name=MODELS[wire], api_key=Secret(FAKE_KEY),
                             max_output_tokens=4096)
    governed = build_model("client", provider, budget=make_budget(RecordingEmit()), units=units, bound=bound,
                           cost=price, http_client=httpx.AsyncClient(transport=transport))
    return governed.chain[0]


async def ask(model: Model, messages: Sequence[ModelMessage]) -> ModelResponse:
    """One non-streamed request of `model` with the `echo` tool offered."""
    return await model.request(list(messages), None, PARAMETERS)


def run(fn: Callable[[SqlUnitOfWorkFactory], Awaitable[Any]]) -> Any:
    return offline(fn)


class WireReplay(httpx.AsyncBaseTransport):
    """Replays recorded or hand-written Messages API bodies, in order, and keeps each request's JSON body.

    For wire shapes the census transport does not script (a `thinking` or `redacted_thinking` block): the
    reply is the provider's own body, as `agentogami.cassette` stored it, and `sent` is what the gateway's
    model sent, so a test compares it with the body it expects byte for byte."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.sent: list[dict[str, Any]] = []
        self.raw: list[bytes] = []
        self._replies = list(replies)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        self.raw.append(body)
        self.sent.append(json.loads(body))
        if not self._replies:
            raise AssertionError(f"wire replay exhausted: no recorded reply for request {len(self.sent) - 1}")
        return httpx.Response(200, json=self._replies.pop(0), request=request)


def messages_body(*content: dict[str, Any], stop: str = "end_turn", input_tokens: int = 10, output_tokens: int = 5) -> dict[str, Any]:
    """A non-streamed Messages API body holding `content`."""
    return {
        "id": "msg_ring1", "type": "message", "role": "assistant", "model": MODELS["anthropic"],
        "content": list(content), "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }
