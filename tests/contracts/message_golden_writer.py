"""Writes the message goldens of the installed (pinned) PydanticAI (work item 01.18; spec 01 section 4.2).

    python tests/contracts/message_golden_writer.py

Each golden is a history from a real agent run on ``FunctionModel`` (no model call, no network), so
the shapes are the SDK's own. Only the run's clock and ids are replaced (``_freeze``) so that the
files are the same on every run: every timestamp of message ``i`` becomes the ``i``-th fixed instant,
and each run id and conversation id becomes ``run-<n>`` in order of first appearance, so messages
that shared a run still share it. The result goes through ``ModelMessagesTypeAdapter`` once more, so
the file holds the SDK's own canonical JSON.

The goldens land in ``golden/messages/pydantic-ai-slim-<version>/``, one folder per SDK version, and
the script refuses to run unless the installed SDK is the pin in ``pyproject.toml``. A pin move adds
a folder beside the old one (see test_message_goldens.py); older folders are never touched.

``build_goldens`` is also what ``test_goldens_are_what_the_pinned_sdk_writes`` runs, to prove that
the committed files are what the pinned SDK writes.

Tool call ids are fixed by the scripted model (``call-weather-1``), as a provider would give them.
The deferral scenarios raise ``ApprovalRequired`` from the tool body, as dispatch does in its hook
(spec 01 Appendix A.1), and read ``ctx.tool_call_approved`` only to stand in for dispatch on the
resume; the kernel never trusts that flag (A.1, G3). The paused history is dumped and loaded again
before it is resumed, the way the runtime will read it back from its rows.

"""

from __future__ import annotations

import asyncio
import base64
import json
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any

from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.exceptions import ApprovalRequired
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults, ToolApproved, ToolDenied

SDK_PACKAGE = "pydantic-ai-slim"
GOLDEN_ROOT = Path(__file__).resolve().parent / "golden" / "messages"

# A 1x1 PNG, so that the bytes golden holds real image bytes.
PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


# ---------------------------------------------------------------------------
# Fixing the clock and the ids
# ---------------------------------------------------------------------------


def _tick(index: int) -> str:
    return f"2026-10-12T00:{index // 60:02d}:{index % 60:02d}Z"


def _freeze(messages: list[ModelMessage]) -> list[dict[str, Any]]:
    """The SDK's JSON for ``messages``, with timestamps, run ids and conversation ids made fixed.

    All timestamps of message ``i`` (its own and its parts') become ``_tick(i)``: the SDK stamps a
    message and its parts a few microseconds apart, so which of them are equal differs from run to
    run. A run id or conversation id becomes the next fixed name, in order of first appearance.
    """
    raw = json.loads(ModelMessagesTypeAdapter.dump_json(messages))
    runs: dict[str, str] = {}
    conversations: dict[str, str] = {}
    for index, message in enumerate(raw):
        for holder in (message, *message["parts"]):
            if holder.get("timestamp") is not None:
                holder["timestamp"] = _tick(index)
        if message.get("run_id") is not None:
            message["run_id"] = runs.setdefault(message["run_id"], f"run-{len(runs) + 1}")
        if message.get("conversation_id") is not None:
            message["conversation_id"] = conversations.setdefault(
                message["conversation_id"], f"conversation-{len(conversations) + 1}"
            )
    # Through the adapter once more: the file holds the SDK's own canonical form of the fixed values.
    canonical = ModelMessagesTypeAdapter.validate_json(json.dumps(raw).encode("utf-8"))
    return json.loads(ModelMessagesTypeAdapter.dump_json(canonical))


def _golden(
    name: str,
    description: str,
    messages: list[ModelMessage],
    tool_call_ids: tuple[str, ...],
    pending: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "sdk_version": installed_version(SDK_PACKAGE),
        "scenario": name,
        "description": description,
        "tool_call_ids": list(tool_call_ids),
        "pending_tool_call_ids": list(pending),
        "messages": _freeze(messages),
    }


# ---------------------------------------------------------------------------
# The scenarios: scripted models, so every run gives the same history
# ---------------------------------------------------------------------------


def _responses(messages: list[ModelMessage]) -> int:
    return sum(isinstance(message, ModelResponse) for message in messages)


def weather_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    if not _responses(messages):
        return ModelResponse(
            parts=[
                TextPart("I will check the weather."),
                ToolCallPart("get_weather", {"city": "Paris"}, tool_call_id="call-weather-1"),
            ]
        )
    return ModelResponse(parts=[TextPart("It is 18 C and clear in Paris.")])


async def tool_call() -> dict[str, Any]:
    agent = Agent(FunctionModel(weather_model), system_prompt="You answer weather questions.", instructions="Be brief.")

    @agent.tool_plain
    def get_weather(city: str) -> dict[str, Any]:
        """The weather in a city."""
        return {"city": city, "temp_c": 18, "sky": "clear"}

    result = await agent.run("What is the weather in Paris?")
    return _golden(
        "tool_call",
        "A system prompt and instructions, a response with text and a tool call, the tool's return, a final answer.",
        result.all_messages(),
        ("call-weather-1",),
    )


def adding_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls = _responses(messages)
    if calls == 0:  # a bad argument: "b" is not an integer
        return ModelResponse(parts=[ToolCallPart("add", {"a": 1, "b": "two"}, tool_call_id="call-add-1")])
    if calls == 1:
        return ModelResponse(parts=[ToolCallPart("add", {"a": 1, "b": 2}, tool_call_id="call-add-2")])
    return ModelResponse(parts=[TextPart("1 + 2 = 3.")])


async def retry_bad_arguments() -> dict[str, Any]:
    agent = Agent(FunctionModel(adding_model))

    @agent.tool_plain
    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    result = await agent.run("What is 1 + 2?")
    return _golden(
        "retry_bad_arguments",
        "A tool call with a bad argument, the RetryPromptPart with the validation errors, the corrected call and its return.",
        result.all_messages(),
        ("call-add-1", "call-add-2"),
    )


def city_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls = _responses(messages)
    if calls == 0:
        return ModelResponse(parts=[ToolCallPart("lookup_city", {"name": "Pariss"}, tool_call_id="call-city-1")])
    if calls == 1:
        return ModelResponse(parts=[ToolCallPart("lookup_city", {"name": "Paris"}, tool_call_id="call-city-2")])
    return ModelResponse(parts=[TextPart("Paris is in France.")])


async def retry_model_retry() -> dict[str, Any]:
    agent = Agent(FunctionModel(city_model))

    @agent.tool_plain
    def lookup_city(name: str) -> str:
        """The country of a city."""
        if name != "Paris":
            raise ModelRetry(f"unknown city {name!r}; try Paris")
        return "France"

    result = await agent.run("Which country is Paris in?")
    return _golden(
        "retry_model_retry",
        "A tool that raises ModelRetry, the RetryPromptPart with its text, the second call and its return.",
        result.all_messages(),
        ("call-city-1", "call-city-2"),
    )


def work_order_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    if not _responses(messages):  # a free read and a write that needs approval, in one response
        return ModelResponse(
            parts=[
                ToolCallPart("get_order", {"order_id": "A-1001"}, tool_call_id="call-order-1"),
                ToolCallPart(
                    "create_work_order",
                    {"order_id": "A-1001", "note": "Replace the pump."},
                    tool_call_id="call-work-order-1",
                ),
            ]
        )
    answers = [part for part in messages[-1].parts if isinstance(part, ToolReturnPart)]
    if any(part.outcome == "denied" for part in answers):
        return ModelResponse(parts=[TextPart("I did not create the work order.")])
    return ModelResponse(parts=[TextPart("The work order WO-77 was created.")])


def work_order_agent() -> Agent[None, str | DeferredToolRequests]:
    agent: Agent[None, str | DeferredToolRequests] = Agent(
        FunctionModel(work_order_model), output_type=[str, DeferredToolRequests], instructions="Be brief."
    )

    @agent.tool_plain
    def get_order(order_id: str) -> dict[str, Any]:
        """Read an order."""
        return {"order_id": order_id, "status": "open"}

    @agent.tool
    def create_work_order(ctx: RunContext[None], order_id: str, note: str) -> dict[str, Any]:
        """Create a work order; it needs approval."""
        if not ctx.tool_call_approved:
            raise ApprovalRequired()
        return {"work_order_id": "WO-77", "order_id": order_id}

    return agent


async def _pause(agent: Agent[None, str | DeferredToolRequests]) -> list[ModelMessage]:
    result = await agent.run("Raise a work order for order A-1001.")
    assert isinstance(result.output, DeferredToolRequests)
    assert [call.tool_call_id for call in result.output.approvals] == ["call-work-order-1"]
    # The runtime stores these messages and loads them back before it resumes.
    stored = ModelMessagesTypeAdapter.dump_json(result.all_messages())
    return ModelMessagesTypeAdapter.validate_json(stored)


async def _resume(
    agent: Agent[None, str | DeferredToolRequests], paused: list[ModelMessage], decision: ToolApproved | ToolDenied
) -> list[ModelMessage]:
    results = DeferredToolResults(approvals={"call-work-order-1": decision})
    result = await agent.run(message_history=paused, deferred_tool_results=results)
    assert isinstance(result.output, str)
    return result.all_messages()


async def deferral_pending() -> dict[str, Any]:
    paused = await _pause(work_order_agent())
    return _golden(
        "deferral_pending",
        "A run paused for approval: two parallel calls, one answered, and create_work_order still waiting.",
        paused,
        ("call-order-1", "call-work-order-1"),
        pending=("call-work-order-1",),
    )


async def deferral_approved() -> dict[str, Any]:
    agent = work_order_agent()
    resumed = await _resume(agent, await _pause(agent), ToolApproved())
    return _golden(
        "deferral_approved",
        "The paused history resumed with ToolApproved: the approved call runs and is answered, then the final text.",
        resumed,
        ("call-order-1", "call-work-order-1"),
    )


async def denial() -> dict[str, Any]:
    agent = work_order_agent()
    resumed = await _resume(agent, await _pause(agent), ToolDenied("The requester declined this work order."))
    return _golden(
        "denial",
        "The paused history resumed with ToolDenied: the call is answered by a ToolReturnPart with outcome denied.",
        resumed,
        ("call-order-1", "call-work-order-1"),
    )


def image_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[TextPart("The image is a single pixel.")])


async def binary_content() -> dict[str, Any]:
    agent = Agent(FunctionModel(image_model))
    result = await agent.run(["What is in this image?", BinaryContent(data=PIXEL_PNG, media_type="image/png")])
    return _golden(
        "binary_content",
        "A user prompt that carries image bytes (base64 in the JSON), and the answer.",
        result.all_messages(),
        (),
    )


SCENARIOS = (tool_call, retry_bad_arguments, retry_model_retry, deferral_pending, deferral_approved, denial, binary_content)


async def build_goldens() -> dict[str, dict[str, Any]]:
    """Run every scenario on the installed SDK: scenario name -> the golden's content."""
    goldens = [await scenario() for scenario in SCENARIOS]
    return {golden["scenario"]: golden for golden in goldens}


def main() -> None:
    from test_sdk_pins import kernel_pins  # the pin, read from pyproject.toml

    installed = installed_version(SDK_PACKAGE)
    pinned = kernel_pins()[SDK_PACKAGE]
    if installed != pinned:
        raise SystemExit(f"{SDK_PACKAGE} {installed} is installed, but the kernel extra pins {pinned}: goldens come from the pin")
    folder = GOLDEN_ROOT / f"{SDK_PACKAGE}-{installed}"
    folder.mkdir(parents=True, exist_ok=True)
    for name, golden in asyncio.run(build_goldens()).items():
        (folder / f"{name}.json").write_text(json.dumps(golden, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"wrote {folder / f'{name}.json'}")


if __name__ == "__main__":
    main()
