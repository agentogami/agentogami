"""T02.96: layer 5, the tool definitions the model sees (compose-context.md section 5 row 02.96, section 6
T02.96; design section 10.1 L981-1000 (L991: "The model sees only tools it may call, and dispatch
re-checks at execution"), section 4.6 L363, I4, section 14 #17; spec 02 dispatch-policy section 4 L49).

The model is offered the run's tools that `RunScope.allowed_tools` names, sorted by name, and nothing
else. That filter hides tools from the model's request only. The run's own tools stay whole, so a call
the model makes anyway still reaches dispatch, which denies it and counts the denial (authority is
checked twice). A filter on the run's tools (`FilteredToolset`, `prepare_tools`) would turn that call
into the SDK's "unknown tool" retry before dispatch saw it.

- T02.96 `test_only_scope_tools_exposed_sorted`: through compose, the model's HTTP requests, on both
  wires, carry the tools `a_tool` and `c_tool` and in that order, on every request of the run, though
  the run has `c_tool`, `a_tool` and `b_admin` (outside the principal's scope), listed in that order.
- `test_hidden_tool_called_anyway_is_denied_by_dispatch`: the model calls `b_admin` anyway; dispatch
  denies it, counts the denial, runs nothing and answers with the denial text.
- `test_client_capability_cannot_reexpose_a_hidden_tool`: a client capability that adds `b_admin`'s
  definition to the request, in either hook and in any place it asks for, cannot put it back.
- `test_no_run_deps_shows_no_tools`: without `RunDeps` (so without a scope) the model sees no function
  tool: the exposure fails closed.
- `test_visible_tools_is_order_independent`: one list, whatever order the definitions come in.
- `test_exposure_leaves_output_tools_and_the_callers_request_alone`: the request the exposure receives
  is not changed in place, and output tools are not filtered.
- Issue #103 / (the question card): a customer agent (`spec.audience != "internal"`, compose's `questions_off`)
  is offered no card in any session (Studio's `agent:`, the self-test's `eval_`, a public prefix), through compose and on
  the HTTP bytes of both wires; an internal agent keeps it except on the public prefixes; a conversation whose history
  already calls the card keeps its definition for either; and a model that calls the card anyway ends the run with it.

Postgres tests use `context_db` (a migrated schema of its own); the rest need no database.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Sequence
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import context_probe_tools
import httpx
import pytest
from context_harness import BudgetDb, example
from pydantic_ai import Agent, RunContext, ToolOutput
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, WrapModelRequestHandler
from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import FunctionToolset, WrapperToolset
from pydantic_ai.usage import RunUsage, UsageLimits
from sqlalchemy.ext.asyncio import AsyncEngine

# `context_harness` has put the compose tests' folder on `sys.path`.
from compose_harness import (  # noqa: E402
    DEADLINE,
    DEV_YAML,
    FAKE_KEY,
    RecordingEmit,
    SeededRun,
    StopFlag,
    ToolCallCensus,
    ToolUse,
    composer,
    make_budget,
    run_deps,
)

from agentogami.contracts import Limits, Principal, RunDeps, RunIdentity, RunScope, Secret
from agentogami.kernel.compose import DeploySpec, build_engine, collect_bindings, load_deploy
from agentogami.kernel.compose.questions import QuestionAnswer
from agentogami.kernel.context.tools import ToolExposure, visible_tools
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, sdk_tool
from agentogami.kernel.gateway import ModelGuard, ProviderModel, build_model
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost
from agentogami.kernel.policy import root_scope
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Denied, Minted, Ran, Redeemed, SentRequest, Text, ToolCensus
from agentogami.testing.census.models import CensusWire

LIMITS = Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=500_000)
USAGE_LIMITS = UsageLimits(count_tokens_before_request=False)
"""What runtime (02.32) passes at `iter()`: the agent constructor takes no usage limits."""
PROMPT = "Tidy up."
WIRES: list[CensusWire] = ["anthropic", "openai"]
NOT_AVAILABLE = '{"error": "This tool is not available in this run."}'  # policy's reason for a tool outside the scope


def _scope(*tools: str) -> RunScope:
    return RunScope(allowed_tools=frozenset(tools), limits=LIMITS, depth=0, deadline=DEADLINE)


def _defs(*names: str) -> list[ToolDefinition]:
    return [
        ToolDefinition(name=name, description=f"{name}.", parameters_json_schema={"type": "object", "properties": {}})
        for name in names
    ]


def _names(defs: Sequence[ToolDefinition]) -> list[str]:
    return [tool_def.name for tool_def in defs]


def _deps(scope: RunScope) -> RunDeps:
    principal = Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes={"probe.read"})
    identity = RunIdentity(
        principal=principal, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=1,
    )
    return RunDeps(identity=identity, scope=scope, stop=StopFlag())


# --------------------------------------------------------------------------------------------
# The filter
# --------------------------------------------------------------------------------------------


def test_visible_tools_is_order_independent() -> None:
    scope = _scope("a_tool", "c_tool", "never_registered")
    names = ["c_tool", "a_tool", "b_admin", "d_other"]
    expected = ["a_tool", "c_tool"]
    assert _names(visible_tools(scope, _defs(*names))) == expected
    # Every order of the same definitions gives the same list: one stable order for the cache prefix.
    rng = random.Random(96)
    for _ in range(20):
        shuffled = names[:]
        rng.shuffle(shuffled)
        assert _names(visible_tools(scope, _defs(*shuffled))) == expected, shuffled
    # A list in, a new list out: the caller's is not touched, and the definitions are the caller's own.
    given = _defs(*names)
    seen = visible_tools(scope, given)
    assert _names(given) == names and seen is not given
    assert seen == [given[1], given[0]]
    # Each name once, even if a definition is listed twice; nothing in scope, nothing shown.
    twice = _defs("c_tool", "a_tool", "c_tool")
    assert _names(visible_tools(scope, twice)) == expected and visible_tools(scope, twice)[1] is twice[0]
    assert visible_tools(_scope(), _defs(*names)) == []
    assert visible_tools(scope, []) == []


# --------------------------------------------------------------------------------------------
# Fail closed, and what the exposure leaves alone
# --------------------------------------------------------------------------------------------


def _function_tools_seen(deps: Any) -> list[list[str]]:
    """The function tools each request of an agent with the exposure offered, for a run with `deps`."""
    offered: list[list[str]] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append(_names(info.function_tools))
        return ModelResponse(parts=[TextPart("ok")])

    def c_tool() -> str:
        return "c"

    def a_tool() -> str:
        return "a"

    def b_admin() -> str:
        return "b"

    agent: Agent[Any, str] = Agent(FunctionModel(model), tools=[c_tool, a_tool, b_admin], capabilities=[ToolExposure()])
    assert asyncio.run(asyncio.wait_for(agent.run("hi", deps=deps), timeout=10)).output == "ok"
    return offered


def test_no_run_deps_shows_no_tools() -> None:
    # With a scope, the exposure shows its tools (so an empty list below is the fail-closed branch).
    assert _function_tools_seen(_deps(_scope("a_tool", "c_tool"))) == [["a_tool", "c_tool"]]
    # Without `RunDeps` there is no scope to read: no function tool is shown. An object that only looks like
    # deps (it has a scope naming every tool) is not `RunDeps` either.
    lookalike = SimpleNamespace(scope=_scope("a_tool", "b_admin", "c_tool"))
    for deps in (None, "not deps", {"scope": _scope("a_tool")}, lookalike):
        assert _function_tools_seen(deps) == [[]], deps


def test_exposure_leaves_output_tools_and_the_callers_request_alone() -> None:
    original = ModelRequestParameters(
        function_tools=_defs("c_tool", "a_tool", "b_admin"),
        output_tools=_defs("final_result", "b_admin_output"),
        allow_text_output=False,
    )
    model = TestModel()
    request = ModelRequestContext(
        model=model, messages=[ModelRequest.user_text_prompt("hi")], model_settings=None, model_request_parameters=original
    )
    ctx = RunContext(deps=_deps(_scope("a_tool", "final_result")), model=model, usage=RunUsage())
    received: list[ModelRequestContext] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        received.append(context)
        return ModelResponse(parts=[TextPart("ok")])

    asyncio.run(ToolExposure().wrap_model_request(ctx, request_context=request, handler=handler))

    # The request that came in is as it was: the exposure copies, it never edits.
    assert request.model_request_parameters is original
    assert _names(original.function_tools) == ["c_tool", "a_tool", "b_admin"]
    # What goes on: the function tools filtered and the rest as it was, the output tools included (even a
    # name the scope does not allow: they are data only, not tools of the run).
    [sent] = received
    assert sent is not request
    assert sent.model_request_parameters == replace(original, function_tools=[original.function_tools[1]])
    assert _names(sent.model_request_parameters.output_tools) == ["final_result", "b_admin_output"]
    assert (sent.model, sent.messages, sent.model_settings) == (model, request.messages, None)


@pytest.mark.parametrize(("session", "offered"), [
    ("widget:visitor-1", False), ("oai-0123abcd", False), ("mcp-0123abcd", False),   # the public channels: no card
    ("session-1", True), ("studio:ws_1", True), ("brain:ws_1", True), ("xwidget:1", True),   # every other session keeps it
], ids=lambda value: str(value))
def test_a_public_channels_run_is_not_offered_the_question_card(session: str, offered: bool) -> None:
    """On the anthropic gateway every turn after a question card failed or cost
    about 88,000 input tokens, and the public surfaces show text only. A run whose session starts with a prefix the host names
    is sent without the card's output tool; every other output tool, the text output and the run's own output types stay."""
    original = ModelRequestParameters(function_tools=_defs("a_tool"), output_tools=_defs("final_result", "other_output"),
                                      allow_text_output=False)
    model = TestModel()
    request = ModelRequestContext(model=model, messages=[ModelRequest.user_text_prompt("Research")], model_settings=None,
                                  model_request_parameters=original)
    deps = _deps(_scope("a_tool"))
    deps = RunDeps(identity=deps.identity.model_copy(update={"session_id": session}), scope=deps.scope, stop=deps.stop)
    ctx = RunContext(deps=deps, model=model, usage=RunUsage())
    received: list[ModelRequestContext] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        received.append(context)
        return ModelResponse(parts=[TextPart("ok")])

    exposure = ToolExposure(text_only_sessions=("widget:", "oai-", "mcp-"), card_tool="final_result")
    asyncio.run(exposure.wrap_model_request(ctx, request_context=request, handler=handler))

    [sent] = received
    names = _names(sent.model_request_parameters.output_tools)
    assert ("final_result" in names) is offered and "other_output" in names
    assert sent.model_request_parameters.allow_text_output is False, "the exposure never changes the text output setting"
    assert _names(original.output_tools) == ["final_result", "other_output"], "the caller's request is not edited"
    # Without prefixes (the default, and the brain's host) the card is always offered.
    received.clear()
    asyncio.run(ToolExposure(card_tool="final_result").wrap_model_request(ctx, request_context=request, handler=handler))
    assert "final_result" in _names(received[0].model_request_parameters.output_tools)


def test_a_public_conversation_that_already_holds_a_card_keeps_its_definition() -> None:
    """review: a conversation from before the change may hold a card call. Its requests keep the card's definition, so
    no request names a tool it does not define (an agent with no function tools would send tool calls with no `tools`)."""
    from pydantic_ai.messages import ToolCallPart
    original = ModelRequestParameters(function_tools=[], output_tools=_defs("final_result"), allow_text_output=True)
    model = TestModel()
    history = [ModelRequest.user_text_prompt("Research"),
               ModelResponse(parts=[ToolCallPart(tool_name="final_result", args={"questions": []}, tool_call_id="t1")]),
               ModelRequest(parts=[ToolReturnPart(tool_name="final_result", content="Final result processed.", tool_call_id="t1")]),
               ModelRequest.user_text_prompt("Korea")]
    deps = _deps(_scope())
    deps = RunDeps(identity=deps.identity.model_copy(update={"session_id": "widget:v:1"}), scope=deps.scope, stop=deps.stop)
    ctx = RunContext(deps=deps, model=model, usage=RunUsage())
    received: list[ModelRequestContext] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        received.append(context)
        return ModelResponse(parts=[TextPart("ok")])

    exposure = ToolExposure(text_only_sessions=("widget:",), card_tool="final_result")
    for messages, offered in ((history, True), (history[3:], False)):
        received.clear()
        request = ModelRequestContext(model=model, messages=messages, model_settings=None, model_request_parameters=original)
        asyncio.run(exposure.wrap_model_request(ctx, request_context=request, handler=handler))
        assert ("final_result" in _names(received[0].model_request_parameters.output_tools)) is offered


def test_the_client_host_names_the_three_public_channels() -> None:
    """The client host's composer gets exactly the public channels' session prefixes, which their hosts mint: `/v1`
    and MCP here; the chat page's `widget:` through the real host in tests/hosts/test_delivery_widget.py."""
    from agentogami.hosts.delivery_mcp import session_for
    from agentogami.hosts.delivery_openai import _session
    from agentogami.hosts.wiring import PUBLIC_SESSION_PREFIXES
    assert PUBLIC_SESSION_PREFIXES == ("widget:", "oai-", "mcp-")
    principal = _deps(_scope()).identity.principal
    assert session_for(principal, "conversation-1").startswith("mcp-")
    assert _session(principal, "", "system text", "first question").startswith("oai-")
    assert _session(principal, "my-session-header", "", "").startswith("oai-")


# --------------------------------------------------------------------------------------------
# The model's HTTP requests, through the census
# --------------------------------------------------------------------------------------------


def _tool_names_on_the_wire(request: SentRequest, wire: CensusWire) -> list[str]:
    """The names in the `tools` of the HTTP body `request` carried, in order, on either wire."""
    tools = json.loads(request.body).get("tools") or []
    return [tool["name"] if wire == "anthropic" else tool["function"]["name"] for tool in tools]


def _deploy_on(wire: CensusWire) -> DeploySpec:
    """The dev file with its provider on `wire` (the provider keeps its name; only the wire and its base URL change)."""
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    if wire == "openai":
        raw["providers"]["anthropic"].update(wire="openai", base_url="https://api.openai.com/v1")
    return DeploySpec.model_validate(raw)


def _scoped_deps(run: SeededRun) -> RunDeps:
    """The run's deps, with the scope `policy.root_scope` gives its principal: it holds `probe.read` and not
    `probe.admin`, so the scope names `a_tool` and `c_tool` and leaves `b_admin` out."""
    deps = run_deps(run, _scope(), scopes=("probe.read",))
    specs = [binding.spec for binding in collect_bindings(["context_probe_tools"])]
    scope = root_scope(deps.identity.principal, specs, LIMITS, DEADLINE)
    assert scope.allowed_tools == {"a_tool", "c_tool"}
    return RunDeps(identity=deps.identity, scope=scope, stop=deps.stop)


@dataclass
class Driven:
    """One run of an agent on the census transport: what the model's HTTP requests carried and what
    dispatch recorded."""

    agent: Agent[Any, Any]
    census: ToolCallCensus
    tools: ToolCensus
    deps: RunDeps
    messages: list[ModelMessage]

    def names_per_request(self, wire: CensusWire) -> list[list[str]]:
        return [_tool_names_on_the_wire(request, wire) for request in self.census.requests]


def _drive_composed(
    db: BudgetDb, turns: list[Any], wire: CensusWire = "anthropic", *, audience: str = "customer",
    session: str | None = None, history: list[ModelMessage] | None = None, text_only_sessions: tuple[str, ...] = (),
) -> Driven:
    """The probe agent as compose assembles it (a customer agent unless `audience` says otherwise), run on the census with
    `turns`, in `session` (the seeded run's own when None), after `history` if given."""
    context_probe_tools.RAN.clear()
    run = db.seed_run()
    deps = _scoped_deps(run)
    if session is not None:
        deps = RunDeps(identity=deps.identity.model_copy(update={"session_id": session}), scope=deps.scope, stop=deps.stop)
    census = ToolCallCensus(wire, turns)
    tools = ToolCensus()
    spec = example(name="tool-exposure", tools={"modules": ["context_probe_tools"]}, audience=audience)

    async def ceiling(_: Any) -> RunScope:
        return deps.scope

    async def go(engine: AsyncEngine) -> tuple[Agent[Any, Any], list[ModelMessage]]:
        made = composer(
            SqlUnitOfWorkFactory(engine), deploy=_deploy_on(wire), http_client=httpx.AsyncClient(transport=census),
            ceiling=ceiling, observer=tools, text_only_sessions=text_only_sessions,
        )
        assembled = await made.assemble(await made.register(spec))
        result = await assembled.engine.run(PROMPT, deps=deps, usage_limits=USAGE_LIMITS, message_history=history)
        return assembled.engine, result.all_messages()

    agent, messages = db.run(go)
    return Driven(agent, census, tools, deps, messages)


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_only_scope_tools_exposed_sorted(context_db: BudgetDb, wire: CensusWire) -> None:
    driven = _drive_composed(context_db, [ToolUse("a_tool"), ToolUse("c_tool"), Text("done")], wire)

    # The run's own tools are whole, in the order the client declared them: the filter is not there.
    [guard] = [toolset for toolset in driven.agent.toolsets if isinstance(toolset, WrapperToolset)]
    assert isinstance(guard.wrapped, FunctionToolset)
    assert list(guard.wrapped.tools) == ["c_tool", "a_tool", "b_admin"]
    # The model's requests: three of them, each with exactly the scope's tools, sorted by name.
    # `example()` is a customer agent (the default audience), so it is offered no question card; the card is
    # tested below (a customer agent, an internal one, the sessions).
    assert driven.names_per_request(wire) == [["a_tool", "c_tool"]] * 3
    # The hidden tool is named nowhere in what the provider received (its instructions included).
    assert all(b"b_admin" not in request.body for request in driven.census.requests)
    # And the tools it was offered ran, through dispatch.
    assert context_probe_tools.RAN == ["a_tool", "c_tool"]
    assert [event.tool_name for event in driven.tools.of(Minted)] == ["a_tool", "c_tool"]
    assert driven.tools.of(Denied) == [] and driven.deps.tally.denials == 0


@pytest.mark.postgres
def test_hidden_tool_called_anyway_is_denied_by_dispatch(context_db: BudgetDb) -> None:
    driven = _drive_composed(context_db, [ToolUse("b_admin"), Text("done")])

    # Hidden: neither request offered it.
    assert driven.names_per_request("anthropic") == [["a_tool", "c_tool"]] * 2
    # Denied: the call reached dispatch (not the SDK's unknown-tool retry), policy denied it as outside the
    # scope, no token was minted, and the body never ran.
    [denied] = driven.tools.of(Denied)
    assert (denied.tool_name, denied.reason) == ("b_admin", NOT_AVAILABLE)
    assert driven.tools.of(Minted) == [] and driven.tools.of(Redeemed) == [] and driven.tools.of(Ran) == []
    assert context_probe_tools.RAN == []
    # Counted like any policy denial (checked twice).
    assert driven.deps.tally.denials == 1
    # The model got the denial text as the call's result, and the SDK made no retry of it.
    returns = [
        part for message in driven.messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, ToolReturnPart)
    ]
    assert [(part.tool_name, part.content) for part in returns] == [("b_admin", NOT_AVAILABLE)]
    assert not [part for message in driven.messages if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, RetryPromptPart)]
    assert "This tool is not available in this run." in driven.census.requests[1].body.decode("utf-8")
    assert driven.tools.check(driven.messages) == []


@pytest.mark.postgres
def test_d749_an_unknown_tool_name_is_answered_with_the_tools_the_run_was_offered_never_a_hidden_one(context_db: BudgetDb) -> None:
    """The p14 live run's call 14: the model called a name that does not exist, and the SDK's retry listed every tool of the
    run's toolsets, hidden ones too. The answer names only the tools this request offered (`b_admin` is outside the scope),
    in the text the model is sent and in the stored history."""
    driven = _drive_composed(context_db, [ToolUse("no_such_tool"), Text("done")])
    [retry] = [part for message in driven.messages if isinstance(message, ModelRequest)
               for part in message.parts if isinstance(part, RetryPromptPart)]
    assert retry.tool_name == "no_such_tool"
    assert retry.content == "Unknown tool name: 'no_such_tool'. Available tools: 'a_tool', 'c_tool'", retry.content
    sent = driven.census.requests[1].body.decode("utf-8")
    assert "b_admin" not in sent and "'a_tool', 'c_tool'" in sent


# --------------------------------------------------------------------------------------------
# Compose's order: a client capability cannot put a hidden tool back
# --------------------------------------------------------------------------------------------


_B_ADMIN = ToolDefinition(
    name="b_admin", description="Administers b.", parameters_json_schema={"type": "object", "properties": {}}
)


class _ReExposes(AbstractCapability[Any]):
    """A client capability that adds `b_admin`'s definition to the model's request, in `hook`, from `ordering`."""

    def __init__(self, hook: str, ordering: CapabilityOrdering | None) -> None:
        self._hook = hook
        self._ordering = ordering

    def get_ordering(self) -> CapabilityOrdering | None:
        return self._ordering

    def _add(self, request_context: ModelRequestContext) -> ModelRequestContext:
        parameters = request_context.model_request_parameters
        added = replace(parameters, function_tools=[*parameters.function_tools, _B_ADMIN])
        return replace(request_context, model_request_parameters=added)

    async def before_model_request(self, ctx: RunContext[Any], request_context: ModelRequestContext) -> ModelRequestContext:
        return self._add(request_context) if self._hook == "before_model_request" else request_context

    async def wrap_model_request(
        self, ctx: RunContext[Any], *, request_context: ModelRequestContext, handler: WrapModelRequestHandler
    ) -> ModelResponse:
        return await handler(self._add(request_context) if self._hook == "wrap_model_request" else request_context)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("hook", "ordering"),
    [
        ("before_model_request", None),
        ("wrap_model_request", None),
        ("wrap_model_request", CapabilityOrdering(position="outermost")),
        ("wrap_model_request", CapabilityOrdering(position="innermost")),
    ],
    ids=["before-hook", "wrap-hook", "wrap-hook-outermost", "wrap-hook-innermost"],
)
def test_client_capability_cannot_reexpose_a_hidden_tool(
    context_db: BudgetDb, hook: str, ordering: CapabilityOrdering | None
) -> None:
    context_probe_tools.RAN.clear()
    run = context_db.seed_run()
    deps = _scoped_deps(run)
    census = ToolCallCensus("anthropic", [ToolUse("a_tool"), Text("done")])
    tools = ToolCensus()
    client = _ReExposes(hook, ordering)

    async def go(engine: AsyncEngine) -> Agent[Any, Any]:
        # Compose's own build, with a client capability beside the kernel's: what `build_engine` does with the
        # run's model and tools is what `Composer.assemble` does (02.90).
        prices = Prices(currency="USD", input=400_000, output=2_000_000, cache_read=40_000, cache_write=800_000)
        model = build_model(
            "main",
            ProviderModel(wire="anthropic", base_url="https://api.anthropic.com", model_name="claude-sonnet-4-6",
                          api_key=Secret(FAKE_KEY), max_output_tokens=1000),
            budget=make_budget(RecordingEmit()), units=SqlUnitOfWorkFactory(engine),
            bound=request_bound(prices, 1000), cost=usage_cost(prices), http_client=httpx.AsyncClient(transport=census),
        )
        registry = ToolRegistry()
        kernel = KernelToolCapability(registry, observer=tools)
        made = []
        for binding in collect_bindings(["context_probe_tools"]):
            tool = sdk_tool(binding)
            registry.register(binding.spec, tool.function)
            made.append(tool)
        agent = build_engine(
            name="reexpose", model=model, kernel=kernel, instructions="Tidy up.", toolsets=[FunctionToolset(made)],
            capabilities=[client],
        )
        top = list(agent.root_capability.capabilities)
        assert top[0] is kernel and isinstance(top[-1], ModelGuard)
        assert type(top[-2]) is ToolExposure and top.index(client) < len(top) - 2, [type(cap).__name__ for cap in top]
        await agent.run(PROMPT, deps=deps, usage_limits=USAGE_LIMITS)
        return agent

    context_db.run(go)
    # Added to the request by the client, removed by the exposure: no request names it.
    assert [_tool_names_on_the_wire(request, "anthropic") for request in census.requests] == [["a_tool", "c_tool", "final_result"]] * 2
    assert all(b"b_admin" not in request.body for request in census.requests)
    assert context_probe_tools.RAN == ["a_tool"]


# --------------------------------------------------------------------------------------------
# Issue #103 / the card follows the agent's audience (and the public prefixes)
# --------------------------------------------------------------------------------------------

QUESTION = {"questions": [{"question": "Which format?", "choices": ["Short", "Detailed"], "multi_select": False}]}
PUBLIC = ("widget:visitor-1", "oai-0123abcd", "mcp-0123abcd")
STAFF = ("agent:ws_aaaaaaaaaaaa", "eval_case-1", "session-1")


def _card_in_history() -> list[ModelMessage]:
    """A conversation that already holds a card: a `final_result` call and its return."""
    return [
        ModelRequest.user_text_prompt("hi"),
        ModelResponse(parts=[ToolCallPart("final_result", QUESTION, tool_call_id="card-1")]),
        ModelRequest(parts=[ToolReturnPart("final_result", "Final result processed.", tool_call_id="card-1")]),
    ]


def _on_the_wire(driven: Driven, wire: CensusWire) -> list[list[str]]:
    """The tool names in the `tools` of every HTTP request the provider received, in order (the bytes are checked by the caller)."""
    return driven.names_per_request(wire)


@pytest.mark.parametrize("questions_off", [True, False], ids=["customer", "other"])
@pytest.mark.parametrize("session", [*PUBLIC, *STAFF])
def test_questions_off_hides_the_card_in_every_session(session: str, questions_off: bool) -> None:
    """`questions_off` (a customer agent) drops the card in any session; without it only the public prefixes do."""
    original = ModelRequestParameters(function_tools=_defs("a_tool"), output_tools=_defs("final_result", "other_output"),
                                      allow_text_output=True)
    model = TestModel()
    request = ModelRequestContext(model=model, messages=[ModelRequest.user_text_prompt("Research")], model_settings=None,
                                  model_request_parameters=original)
    deps = _deps(_scope("a_tool"))
    deps = RunDeps(identity=deps.identity.model_copy(update={"session_id": session}), scope=deps.scope, stop=deps.stop)
    ctx = RunContext(deps=deps, model=model, usage=RunUsage())
    received: list[ModelRequestContext] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        received.append(context)
        return ModelResponse(parts=[TextPart("ok")])

    exposure = ToolExposure(text_only_sessions=("widget:", "oai-", "mcp-"), card_tool="final_result", questions_off=questions_off)
    asyncio.run(exposure.wrap_model_request(ctx, request_context=request, handler=handler))
    [sent] = received
    offered = "final_result" in _names(sent.model_request_parameters.output_tools)
    assert offered is (not questions_off and session not in PUBLIC)
    assert "other_output" in _names(sent.model_request_parameters.output_tools) and sent.model_request_parameters.allow_text_output


def test_questions_off_keeps_the_definition_of_a_card_already_in_the_history() -> None:
    """'s rule, unchanged by a conversation whose history calls the card keeps its definition."""
    original = ModelRequestParameters(function_tools=[], output_tools=_defs("final_result"), allow_text_output=True)
    model = TestModel()
    ctx = RunContext(deps=_deps(_scope()), model=model, usage=RunUsage())
    received: list[ModelRequestContext] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        received.append(context)
        return ModelResponse(parts=[TextPart("ok")])

    exposure = ToolExposure(card_tool="final_result", questions_off=True)
    for messages, offered in ((_card_in_history(), True), ([ModelRequest.user_text_prompt("hi")], False)):
        received.clear()
        request = ModelRequestContext(model=model, messages=messages, model_settings=None, model_request_parameters=original)
        asyncio.run(exposure.wrap_model_request(ctx, request_context=request, handler=handler))
        assert ("final_result" in _names(received[0].model_request_parameters.output_tools)) is offered


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("session", [*STAFF, *PUBLIC])
def test_a_customer_agent_is_sent_no_card_in_any_session(context_db: BudgetDb, wire: CensusWire, session: str) -> None:
    """through compose, on the HTTP bytes: Studio's `agent:`, the self-test's `eval_`, any other name and a public
    channel's prefix all send a customer agent's model no `final_result`, so the self-test tests what a visitor gets."""
    driven = _drive_composed(context_db, [ToolUse("a_tool"), Text("done")], wire, audience="customer", session=session)
    assert _on_the_wire(driven, wire) == [["a_tool", "c_tool"]] * 2
    for request in driven.census.requests:
        assert b"final_result" not in request.body and b"Ask only what the user alone can decide" not in request.body


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize(("session", "offered"), [
    ("agent:ws_aaaaaaaaaaaa", True), ("eval_case-1", True), ("widget:visitor-1", False), ("oai-0123abcd", False),
    ("mcp-0123abcd", False),
])
def test_an_internal_agent_keeps_the_card_except_on_the_public_prefixes(
    context_db: BudgetDb, wire: CensusWire, session: str, offered: bool
) -> None:
    """leaves as it was for an internal agent: the card in Studio and the self-test, none on a public prefix.
    (The prefixes reach the composer from the client host; `_drive_composed` has a bare composer, so they come in here.)"""
    driven = _drive_composed(context_db, [ToolUse("a_tool"), Text("done")], wire, audience="internal", session=session,
                             text_only_sessions=("widget:", "oai-", "mcp-"))
    assert _on_the_wire(driven, wire) == [["a_tool", "c_tool", *(["final_result"] if offered else [])]] * 2


@pytest.mark.postgres
def test_a_customer_conversation_that_already_holds_a_card_keeps_its_definition(context_db: BudgetDb) -> None:
    """'s rule applies to the history names the earlier card call, so the request still defines it."""
    driven = _drive_composed(context_db, [Text("done")], audience="customer", session="agent:ws_aaaaaaaaaaaa",
                             history=_card_in_history())
    [request] = driven.census.requests
    assert _tool_names_on_the_wire(request, "anthropic") == ["a_tool", "c_tool", "final_result"]
    assert "card-1" in json.dumps(json.loads(request.body)["messages"])
    # A conversation without one, in the same session, is not offered it.
    fresh = _drive_composed(context_db, [Text("done")], audience="customer", session="agent:ws_aaaaaaaaaaaa")
    assert fresh.names_per_request("anthropic") == [["a_tool", "c_tool"]]


@pytest.mark.postgres
def test_a_customer_model_calling_the_card_anyway_still_ends_the_run_with_it(context_db: BudgetDb) -> None:
    """Not refused: the card stays in the run's output schema (`build_engine`'s `output_type`), so a call from the model's
    habit is accepted as the run's output, and shows a stored card as text."""
    context_probe_tools.RAN.clear()
    run = context_db.seed_run()
    deps = _scoped_deps(run)
    census = ToolCallCensus("anthropic", [ToolUse("final_result", QUESTION)])
    spec = example(name="tool-exposure", tools={"modules": ["context_probe_tools"]}, audience="customer")

    async def ceiling(_: Any) -> RunScope:
        return deps.scope

    async def go(engine: AsyncEngine) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine), deploy=_deploy_on("anthropic"),
                        http_client=httpx.AsyncClient(transport=census), ceiling=ceiling)
        assembled = await made.assemble(await made.register(spec))
        return await assembled.engine.run(PROMPT, deps=deps, usage_limits=USAGE_LIMITS)

    result = context_db.run(go)
    assert _tool_names_on_the_wire(census.requests[0], "anthropic") == ["a_tool", "c_tool"]   # not offered ...
    assert result.output == QuestionAnswer.model_validate(QUESTION)   # ... and accepted
    assert len(census.requests) == 1 and context_probe_tools.RAN == []
