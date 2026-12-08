"""A tool name every provider wire accepts.

OpenAI's Chat Completions API, and the OpenAI-compatible gateways that copy it, refuse a request whose tool names fall
outside `^[a-zA-Z0-9_-]{1,64}$` (HTTP 400 "Invalid 'tools[4].name'", live run 2026-11-23: `brain.build_agent`). On that
wire the gateway sends each name in an accepted form (`tool_names.wire_name`) and maps every call that comes back to the
real name before anything else sees it. The Anthropic wire is left as it is.

Levels:
- the pure rule (`wire_name`): accepted names unchanged, others mapped, stable and within the limit;
- a chain link of `build_model` on the census transport, called as `GovernedModel` calls it (no admission, no database):
  what goes on the wire, what comes back, streamed or not, a parallel pair, a replayed history, a collision, the attack;
- the engine compose builds, with dispatch's kernel capability, on a migrated schema (`postgres`): a call of the wire name
  runs the real tool once, streamed or not, and the stored history holds the real name.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
from budget_harness import RecordingEmit, make_budget
from gateway_harness import BudgetDb, FAKE_KEY, BASE_URLS, bound, gateway, price, run_deps
from pydantic import BaseModel
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    PartStartEvent,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    ApprovalNever,
    AuthorizedAction,
    EffectClass,
    RunDeps,
    Secret,
    ToolContext,
    ToolOutcome,
    ToolSpec,
)
from agentogami.kernel.compose.engine import build_engine
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, sdk_tool, tool
from agentogami.kernel.gateway import ProviderModel, Wire, build_model
from agentogami.kernel.gateway.tool_names import ToolNameCollision, ToolNames, wire_name
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import CensusTransport, Minted, Ran, Recorded, Text, ToolCall, ToolCensus

ACCEPTED = re.compile(r"[a-zA-Z0-9_-]{1,64}")
"""OpenAI's documented rule for a function name, which the relay enforced in the live run."""
BUILD = "brain.build_agent"
LONG = "mcp_" + "x" * 70 + ".read"


def _tool(name: str) -> ToolDefinition:
    return ToolDefinition(name=name, description=f"the {name} tool", parameters_json_schema={"type": "object", "properties": {}})


def _parameters(*names: str) -> ModelRequestParameters:
    return ModelRequestParameters(function_tools=[_tool(name) for name in names])


def _link(transport: CensusTransport, wire: Wire = "openai") -> Model:
    """The main model of a role's chain as `build_model` makes it: the link `GovernedModel` sends through."""
    provider = ProviderModel(wire=wire, base_url=BASE_URLS[wire], model_name="census-model", api_key=Secret(FAKE_KEY),
                             max_output_tokens=8192)
    governed = build_model("brain", provider, budget=make_budget(RecordingEmit()), units=None, bound=bound, cost=price,  # type: ignore[arg-type]
                           http_client=httpx.AsyncClient(transport=transport))
    return governed.chain[0]


async def _ask(model: Model, messages: list[ModelMessage], parameters: ModelRequestParameters, *, stream: bool = False
               ) -> tuple[ModelResponse, list[Any]]:
    if not stream:
        return await model.request(messages, None, parameters), []
    seen: list[Any] = []
    async with model.request_stream(messages, None, parameters) as streamed:
        async for event in streamed:
            seen.append(event)
    return streamed.get(), seen


def _body(transport: CensusTransport, index: int = -1) -> dict[str, Any]:
    return json.loads(transport.requests[index].body)


def _sent_names(body: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The tool names a Chat Completions body offers, and the names of the calls its history replays."""
    offered = [tool["function"]["name"] for tool in body.get("tools", [])]
    replayed = [call["function"]["name"] for message in body["messages"] if message["role"] == "assistant"
                for call in message.get("tool_calls") or []]
    return offered, replayed


def _user(text: str) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(text)])


def _run(coro: Any) -> Any:
    from agentogami.kernel.state import run_async
    return run_async(coro)


# --------------------------------------------------------------------------------------------
# The rule
# --------------------------------------------------------------------------------------------


def test_an_accepted_name_is_sent_as_it_is_and_another_in_an_accepted_form() -> None:
    for name in ("search", "propose_agent_ops", "mcp__crm__get-order", "a" * 64):
        assert wire_name(name) == name
    assert wire_name(BUILD) == "brain_build_agent"
    assert wire_name("multi_tool_use.parallel") == "multi_tool_use_parallel"
    for name in (BUILD, LONG, "a" * 65, "", "naïve tool", "x/y:z"):
        assert ACCEPTED.fullmatch(wire_name(name)), name
        assert wire_name(name) == wire_name(name)  # a pure function of the name: stable across requests
    assert wire_name(LONG) != wire_name(LONG.replace(".read", ".list")), "a shortened name keeps a digest of the whole"


# --------------------------------------------------------------------------------------------
# A chain link on the openai wire
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
def test_the_openai_wire_carries_only_accepted_names_and_calls_come_back_under_the_real_name(stream: bool) -> None:
    """The live run's request: a dotted name and a long one among plain ones. Every name on the wire is accepted; the
    parallel pair the model answers with, by wire name, comes back as the real tools, and so does every streamed start."""
    transport = CensusTransport("openai", [ToolCall("brain_build_agent", {"spec": "s1"}, also=((wire_name(LONG), {}),))])
    response, seen = _run(_ask(_link(transport), [_user("build it")], _parameters("search", BUILD, LONG), stream=stream))
    offered, _ = _sent_names(_body(transport))
    assert offered == ["search", "brain_build_agent", wire_name(LONG)]
    assert all(ACCEPTED.fullmatch(name) for name in offered)
    assert [(call.tool_name, call.args_as_dict()) for call in response.tool_calls] == [(BUILD, {"spec": "s1"}), (LONG, {})]
    if stream:
        started = [event.part.tool_name for event in seen if isinstance(event, PartStartEvent)
                   and isinstance(event.part, ToolCallPart)]
        assert started == [BUILD, LONG], "a live viewer sees the real names too"


def _chunks(*deltas: dict[str, Any]) -> bytes:
    """A Chat Completions stream body of these deltas, a `tool_calls` finish and a usage chunk."""
    def event(choices: list[Any], **extra: Any) -> str:
        body = {"id": "chatcmpl-split", "object": "chat.completion.chunk", "created": 1, "model": "census-model",
                "choices": choices, **extra}
        return f"data: {json.dumps(body)}\n\n"
    lines = [event([{"index": 0, "delta": delta, "finish_reason": None}]) for delta in deltas]
    lines.append(event([{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]))
    lines.append(event([], usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}))
    return "".join(lines).encode() + b"data: [DONE]\n\n"


def test_a_name_the_provider_streams_in_pieces_still_comes_back_under_the_real_name() -> None:
    """Review M1: a provider may send a call's name over two chunks (`brain_bu`, then `ild_agent`). The stream's start
    event carries the first piece; the response the gateway and dispatch read carries the real name."""
    split = _chunks(
        {"tool_calls": [{"index": 0, "id": "call_s1", "type": "function", "function": {"name": "brain_bu", "arguments": ""}}]},
        {"tool_calls": [{"index": 0, "function": {"name": "ild_agent", "arguments": '{"spec": "s1"}'}}]},
    )
    transport = CensusTransport("openai", [Recorded(split)])
    response, _seen = _run(_ask(_link(transport), [_user("build it")], _parameters("search", BUILD), stream=True))
    assert [(call.tool_name, call.args_as_dict()) for call in response.tool_calls] == [(BUILD, {"spec": "s1"})]


@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
def test_a_replayed_history_is_sent_with_the_same_wire_names(stream: bool) -> None:
    """The second request of a conversation replays the first call: its name on the wire is the name the tools list
    offered, and the tools list is the same bytes as before (the prompt cache's prefix)."""
    transport = CensusTransport("openai", [ToolCall("brain_build_agent", {"spec": "s1"}), Text("built")])
    link = _link(transport)
    parameters = _parameters("search", BUILD)
    first, _ = _run(_ask(link, [_user("build it")], parameters, stream=stream))
    [call] = first.tool_calls
    returned = ModelRequest(parts=[ToolReturnPart(tool_name=BUILD, content="ok", tool_call_id=call.tool_call_id)])
    _run(_ask(link, [_user("build it"), first, returned], parameters, stream=stream))
    offered, replayed = _sent_names(_body(transport, 1))
    assert replayed == ["brain_build_agent"] and "brain_build_agent" in offered
    assert _body(transport, 0)["tools"] == _body(transport, 1)["tools"]
    assert first.tool_calls[0].tool_name == BUILD, "the history the caller keeps holds the real name"


def test_a_name_no_longer_offered_is_replayed_in_an_accepted_form() -> None:
    """A stored call of a tool this request does not offer (another mode's, or a name a model made up, such as
    `multi_tool_use.parallel`) would 400 every later request on a strict wire: it goes in an accepted form too."""
    transport = CensusTransport("openai", [Text("ok")])
    earlier = ModelResponse(parts=[ToolCallPart("multi_tool_use.parallel", "{}", tool_call_id="call_1")])
    returned = ModelRequest(parts=[ToolReturnPart(tool_name="multi_tool_use.parallel", content="?", tool_call_id="call_1")])
    _run(_ask(_link(transport), [_user("hi"), earlier, returned], _parameters("search")))
    assert _sent_names(_body(transport)) == (["search"], ["multi_tool_use_parallel"])


def test_two_offered_names_that_would_share_a_wire_name_are_refused_before_anything_is_sent() -> None:
    transport = CensusTransport("openai", [Text("never sent")])
    with pytest.raises(ToolNameCollision) as refused:
        _run(_ask(_link(transport), [_user("hi")], _parameters("brain.build_agent", "brain_build_agent")))
    assert "brain.build_agent" in str(refused.value) and "brain_build_agent" in str(refused.value)
    assert transport.requests == []


@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
@pytest.mark.parametrize("answered", ["brain__build_agent", "brain_build_agent"])
def test_a_wire_name_never_reaches_a_tool_that_was_not_offered(stream: bool, answered: str) -> None:
    """The attack: only `search` is offered, and the history holds an earlier `brain.build_agent` call. The model answers
    with a name that maps onto that tool (the stack shim's `__` form, and the gateway's own wire form). Neither becomes
    `brain.build_agent`: only the names this request offered are mapped back, so the SDK sees a tool it does not know."""
    transport = CensusTransport("openai", [ToolCall(answered, {"spec": "s1"})])
    earlier = ModelResponse(parts=[ToolCallPart(BUILD, "{}", tool_call_id="call_1")])
    returned = ModelRequest(parts=[ToolReturnPart(tool_name=BUILD, content="ok", tool_call_id="call_1")])
    response, seen = _run(_ask(_link(transport), [_user("hi"), earlier, returned], _parameters("search"), stream=stream))
    assert [call.tool_name for call in response.tool_calls] == [answered]
    assert all(event.part.tool_name != BUILD for event in seen if isinstance(event, PartStartEvent))


@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
def test_the_anthropic_wire_carries_only_accepted_names_too(stream: bool) -> None:
    """(live run 2026-11-26: HTTP 400 "Invalid tool use format." for every designer request that offered
    `brain.build_agent`, once the model gateway routed it to a backend that keeps Anthropic's own rule for a tool name,
    `^[a-zA-Z0-9_-]{1,64}$`): the Anthropic link maps names as the OpenAI link does. The dotted name goes out in its accepted
    form, in the tool list and in the replayed history, and the call comes back under the real name."""
    transport = CensusTransport("anthropic", [ToolCall("brain_build_agent", {"spec": "s1"})])
    link = _link(transport, "anthropic")
    chain = [link]
    while isinstance(chain[-1], WrapperModel):
        chain.append(chain[-1].wrapped)
    assert any(isinstance(model, ToolNames) for model in chain)
    earlier = ModelResponse(parts=[ToolCallPart(BUILD, "{}", tool_call_id="toolu_1")])
    returned = ModelRequest(parts=[ToolReturnPart(tool_name=BUILD, content="ok", tool_call_id="toolu_1")])
    response, seen = _run(_ask(link, [_user("build it"), earlier, returned, _user("again")], _parameters("search", BUILD), stream=stream))
    body = _body(transport)
    assert [tool["name"] for tool in body["tools"]] == ["search", "brain_build_agent"]
    replayed = [block["name"] for message in body["messages"] if isinstance(message["content"], list)
                for block in message["content"] if block.get("type") == "tool_use"]
    assert replayed == ["brain_build_agent"]
    assert all(ACCEPTED.fullmatch(name) for name in [*replayed, *(tool["name"] for tool in body["tools"])])
    assert [call.tool_name for call in response.tool_calls] == [BUILD]
    assert all(event.part.tool_name == BUILD for event in seen if isinstance(event, PartStartEvent) and isinstance(event.part, ToolCallPart))


def test_an_anthropic_request_whose_names_are_all_accepted_is_sent_byte_for_byte_as_before() -> None:
    """The mapping changes nothing it does not have to on this wire either: accepted names go out as they are."""
    transport = CensusTransport("anthropic", [ToolCall("search", {"q": "x"})])
    response, _ = _run(_ask(_link(transport, "anthropic"), [_user("find it")], _parameters("search", "ws_write")))
    assert [tool["name"] for tool in _body(transport)["tools"]] == ["search", "ws_write"]
    assert [call.tool_name for call in response.tool_calls] == ["search"]


def test_an_openai_request_whose_names_are_all_accepted_is_sent_byte_for_byte_as_without_the_mapping() -> None:
    """The mapping changes nothing it does not have to: a request with accepted names only, through the link, is the same
    bytes as through the SDK model under it."""
    history = [_user("hi"), ModelResponse(parts=[ToolCallPart("search", '{"q":"fox"}', tool_call_id="call_1")]),
               ModelRequest(parts=[ToolReturnPart(tool_name="search", content="a fox", tool_call_id="call_1")])]
    bodies = []
    for unwrap in (False, True):
        transport = CensusTransport("openai", [Text("ok")])
        link = _link(transport)
        if unwrap:
            while isinstance(link, WrapperModel):
                link = link.wrapped
        _run(_ask(link, list(history), _parameters("search", "propose_agent_ops")))
        bodies.append(transport.requests[0].body)
    assert bodies[0] == bodies[1]


# --------------------------------------------------------------------------------------------
# Through dispatch
# --------------------------------------------------------------------------------------------


class _Build(BaseModel):
    spec: str


BUILD_SPEC = ToolSpec(name=BUILD, version="1", input_model=_Build, effect=EffectClass.READ, scopes=[],
                      approval=ApprovalNever())


def _engine(gw: Any) -> tuple[Agent[RunDeps, Any], ToolCensus, list[str]]:
    """The engine compose builds on the gateway's model, with one native tool named as the brain's is, whose body records
    the arguments it ran with."""
    census, registry, ran = ToolCensus(), ToolRegistry(), []
    kernel = KernelToolCapability(registry, observer=census)

    @tool(BUILD_SPEC)
    async def build_agent(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
        """Builds the agent."""
        ran.append(action.prepared.args["spec"])
        census.ran(BUILD)
        return ToolOutcome.success(model_result="built", receipt=None)

    made = sdk_tool(build_agent)
    registry.register(BUILD_SPEC, made.function)
    agent = build_engine(name="wire-names", model=gw.model, kernel=kernel, instructions="Build when asked.",
                         toolsets=[FunctionToolset([made])])
    return agent, census, ran


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
def test_a_call_of_the_wire_name_runs_the_real_tool_once_through_dispatch(gateway_db: BudgetDb, stream: bool) -> None:
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("openai", [ToolCall("brain_build_agent", {"spec": "s1"}), Text("built")], SqlUnitOfWorkFactory(engine))
        agent, census, ran = _engine(gw)
        deps = run_deps(run)
        deps = deps.model_copy(update={"scope": deps.scope.model_copy(update={"allowed_tools": frozenset({BUILD})})})

        async def drain(ctx: RunContext[RunDeps], events: Any) -> None:
            async for _event in events:
                pass

        result = await agent.run("build it", deps=deps, event_stream_handler=drain if stream else None)
        return gw, census, ran, result

    gw, census, ran, result = gateway_db.run(go)
    assert ran == ["s1"]
    assert len(census.of(Minted)) == len(census.of(Ran)) == 1
    stored = [call.tool_name for message in result.all_messages() if isinstance(message, ModelResponse)
              for call in message.tool_calls]
    assert stored == [BUILD]
    first, second = (json.loads(request.body) for request in gw.transport.requests)
    for body in (first, second):  # the engine's own output tool (`final_result`, accepted) goes out as it is
        assert _sent_names(body)[0] == ["brain_build_agent", "final_result"]
    assert _sent_names(second)[1] == ["brain_build_agent"]
