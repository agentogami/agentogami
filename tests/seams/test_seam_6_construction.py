"""Seam 6, construction and ordering (work item 01.17; spec 01 §5 row 01.17, §6 row 6, App. A.1–A.2;
design §3.3, §4.1 rules 9–10, §6 I1, §7.2–7.4).

T01.17 `test_kernel_hook_outermost_and_no_bypass`: only compose builds, and the kernel capability is
outermost after SDK ordering (I1). One case per failure §6 row 6 injects, each a "pass when" clause:
- `instrument=True`, `auto-injected-outside-the-kernel`, `requires-approval-tool`,
  `inline-answer-G3`, `inline-ToolDenied-G3`, `node-hook-G13`, `output-function`: assembly refuses
  each (`check_composition` names it, and compose refuses a composition with any mismatch);
- `planted-from_spec`, `planted-override`, `planted-iter-model`: the AST scan finds each call planted
  in the package, and none planted under `agentogami/testing/`;
- `declared-composition`, `package-tree`: the declared composition passes and runs clean, and the
  scan finds none in the real package outside `agentogami/testing`.

The scan also covers the SDK's `to_*` run entry points (`to_ag_ui`, `to_a2a`, `to_web`, `to_cli`,
`to_cli_sync`) and the arguments that put something into a run that compose did not build (M-5): the
planted and clean calls below, and a test that reads the pinned SDK for every `to_*` method and every
replacing argument of a run method.

The other tests cover App. A.2's construction routes one by one (G2, G3 inline answer or denial, G4
and the external toolset, G5, G7 and the MCP toolset's fields, G8, G10's error hooks, G12, G13,
run-level recovery, per-run swaps, `end_strategy`), show what the run-time probes alone let through
(why assembly must refuse it), and plant faults that prove each check can fail: a blind check or
scan fails every case, the kernel is known by identity, not type, and the drain's exemption holds
for the SDK's own type only.

Async code runs with `asyncio.run(...)`, as in the rest of the suite.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import textwrap
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai import (
    Agent,
    AgentRunResult,
    ApprovalRequired,
    CallToolsNode,
    DeferredToolRequests,
    DeferredToolResults,
    ModelRequestNode,
    ModelRetry,
    RunContext,
    TextOutput,
    ToolApproved,
    ToolDefinition,
    ToolDenied,
    ToolOutput,
    ToolReturn,
    UserError,
)
from pydantic_ai.capabilities import (
    AbstractCapability,
    CapabilityOrdering,
    CombinedCapability,
    HandleDeferredToolCalls,
    Hooks,
    Instrumentation,
    NativeTool,
    ToolSearch,
    WrapperCapability,
)
from pydantic_ai.mcp import MCPServerStdio, MCPToolset
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.models.instrumented import InstrumentationSettings, InstrumentedModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.native_tools import WebSearchTool
from pydantic_ai.toolsets import (
    AbstractToolset,
    ApprovalRequiredToolset,
    DeferredLoadingToolset,
    ExternalToolset,
    FunctionToolset,
)

import agentogami
from agentogami.contracts import GuardViolation
from agentogami.testing.fakes.model import ScriptedModel
from agentogami.testing.seams import (
    CallableRun,
    DispatchProbe,
    GuardProbe,
    HookPass,
    HookRefusal,
    ModelGuardProbe,
    ModelProbe,
    SeamRecorder,
    check_composition,
    model_census,
    scan_file,
    scan_tree,
    tool_census,
)

# --------------------------------------------------------------------------------------------
# A composition: the fake provider inside the model probe, the guarded `lookup` toolset, and the
# kernel's two capabilities (the dispatch probe, which wraps every other one, and the innermost
# model guard). `outer` capabilities are listed before them, `inner` ones after.
# --------------------------------------------------------------------------------------------


@dataclass
class Built:
    agent: Agent[None, Any]
    kernel: DispatchProbe
    model_guard: ModelGuardProbe
    recorder: SeamRecorder
    fake: ScriptedModel

    def problems(self) -> list[str]:
        return check_composition(self.agent, self.kernel, model_guard=self.model_guard)


def _lookup_toolset(recorder: SeamRecorder, **tool_options: Any) -> FunctionToolset[None]:
    toolset = FunctionToolset[None]()

    @toolset.tool(**tool_options)
    def lookup(ctx: RunContext[None], q: str) -> str:
        recorder.ran("lookup", ctx)
        return f"found {q}"

    return toolset


def _tool_returns(messages: Sequence[ModelMessage]) -> list[ToolReturnPart]:
    return [
        part
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]


def _call_lookup_then_answer(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse | str:
    returns = _tool_returns(messages)
    if not returns:
        return ModelResponse(parts=[ToolCallPart("lookup", {"q": "x"})])
    return f"answer: {returns[-1].content}"


def _build(
    *,
    script: Any = _call_lookup_then_answer,
    outer: Sequence[AbstractCapability[Any] | Callable[..., Any]] = (),
    inner: Sequence[AbstractCapability[Any] | Callable[..., Any]] = (),
    kernel_type: type[DispatchProbe] = DispatchProbe,
    place_kernel: Callable[[DispatchProbe], AbstractCapability[Any]] | None = None,
    place_model_guard: Callable[[ModelGuardProbe], AbstractCapability[Any]] | None = None,
    tool_options: dict[str, Any] | None = None,
    around_guard: Callable[[GuardProbe], AbstractToolset[None]] | None = None,
    extra_toolsets: Sequence[AbstractToolset[None]] = (),
    model: Callable[[Model], Model] | None = None,
    output_type: Any = str,
    end_strategy: Any = "early",
    **agent_options: Any,
) -> Built:
    recorder = SeamRecorder()
    fake = ScriptedModel(script)
    kernel = kernel_type(recorder)
    model_guard = kernel.model_guard()
    guard = kernel.guard(_lookup_toolset(recorder, **(tool_options or {})))
    probe: Model = ModelProbe(fake, recorder)
    agent = Agent(
        model(probe) if model else probe,
        toolsets=[around_guard(guard) if around_guard else guard, *extra_toolsets],
        capabilities=[
            *outer,
            place_kernel(kernel) if place_kernel else kernel,
            place_model_guard(model_guard) if place_model_guard else model_guard,
            *inner,
        ],
        output_type=output_type,
        end_strategy=end_strategy,
        **agent_options,
    )
    return Built(agent, kernel, model_guard, recorder, fake)


def _top_level(agent: Agent[Any, Any]) -> list[str]:
    return [type(cap).__name__ for cap in agent.root_capability.capabilities]


def _shout(text: str) -> str:
    """An output function: it runs on the model's output, with no tool hook (G5)."""
    return text.upper()


class _Found(BaseModel):
    text: str


# Mismatch lines, as `check_composition` words them.
NODE = "only the kernel capability may replace a node or its result (G13)"
DEFERRED = "only the kernel capability may answer or deny a deferred call (G3)"
RUN = "only the kernel capability may end a run with a result of its own"
PER_RUN = "it can become another capability for each run, after this check"
ERROR = "only the kernel capability may answer for a failed tool call or model request (G10)"
G12 = "the kernel capability is not a top-level capability: it is wrapped, nested or missing (G12)"


# --------------------------------------------------------------------------------------------
# T01.17: one case per failure §6 row 6 injects.
# --------------------------------------------------------------------------------------------


@dataclass
class _UnorderedKernel(DispatchProbe):
    """A kernel capability that does not claim its place: it keeps no `CapabilityOrdering`."""

    def get_ordering(self) -> CapabilityOrdering | None:
        return None


def _declared_composition(_tmp: Path) -> None:
    """The declared composition passes, keeps the auto-injected capabilities inside the kernel's,
    and runs clean."""
    built = _build()
    assert built.problems() == []
    assert _top_level(built.agent) == [
        "DispatchProbe",
        "ToolSearch",
        "PendingMessageDrainCapability",
        "ModelGuardProbe",
    ]
    result = asyncio.run(built.agent.run("hi"))
    assert result.output == "answer: found x"
    assert tool_census(built.recorder, result.all_messages()) == []
    assert model_census(built.recorder, built.fake.requests, result.all_messages()) == []


def _instrument_true(_tmp: Path) -> None:
    """`instrument=` adds `Instrumentation` only at run start (`agent/__init__.py:1376–1383`), so
    the kernel is still first at assembly: the check reads the setting itself."""
    with pytest.warns(UserWarning, match="instrument"):
        built = _build(instrument=True)
    assert _top_level(built.agent)[0] == "DispatchProbe"
    assert built.problems() == ["instrumentation is on: agent.instrument (G2)"]


def _auto_injected_outside(_tmp: Path) -> None:
    """`ToolSearch` and `PendingMessageDrainCapability` are appended at construction and claim
    `position='outermost'` (`agent/__init__.py:443, 2924–2940`): a kernel capability that claims no
    place ends up inside them."""
    built = _build(kernel_type=_UnorderedKernel)
    assert _top_level(built.agent)[:3] == ["ToolSearch", "PendingMessageDrainCapability", "_UnorderedKernel"]
    assert built.problems() == [
        "ToolSearch sits outside the kernel capability (I1)",
        "PendingMessageDrainCapability sits outside the kernel capability (I1)",
    ]


def _requires_approval_tool(_tmp: Path) -> None:
    """`requires_approval=True` makes the call `kind='unapproved'` (`tools.py:649`), deferred
    before the kernel's hook (`_agent_graph.py:1747–1786`)."""
    built = _build(tool_options={"requires_approval": True})
    assert built.problems() == [
        "tool lookup has requires_approval=True: the SDK defers it before the kernel's hook (G4)"
    ]


def _inline_handler(verdict: str) -> Callable[[Path], None]:
    def case(_tmp: Path) -> None:
        """An inline deferred handler (G3): the kernel asks for an approval and a capability
        answers the call, or denies it, before anyone is asked (`_agent_graph.py:1786–1846,
        2003–2008`); what that run lets through is `test_what_the_run_time_probes_let_through_...`."""
        built = _build(kernel_type=_AskFirst, inner=[_Inline(verdict)], output_type=[str, DeferredToolRequests])
        assert built.problems() == [f"_Inline implements handle_deferred_tool_calls: {DEFERRED}"]

    return case


def _node_hook(_tmp: Path) -> None:
    """A node hook (G13): P1 runs a tool on a call the model never made (`capabilities/abstract.py:
    476–484`; its run is `test_what_the_run_time_probes_let_through_...[G13-P1]`)."""
    built = _build(inner=[_P1()])
    assert built.problems() == [f"_P1 implements after_node_run: {NODE}"]


def _output_function(_tmp: Path) -> None:
    """An output function runs on the model's output through the output path, never through
    `wrap_tool_execute` (`_output.py:366`, `tool_manager.py:318`)."""
    built = _build(output_type=[str, _shout])
    assert built.problems() == ["output function _shout runs with no tool hook (G5)"]


PLANTED = {
    "from_spec": (
        """
        from pydantic_ai import Agent

        def build(spec):
            return Agent.from_spec(spec)
        """,
        "Agent.from_spec() builds an agent outside compose (G6)",
    ),
    "override": (
        """
        def swap(agent, other):
            with agent.override(model=other):
                return agent.run_sync("hi")
        """,
        ".override() replaces what compose built (G6)",
    ),
    "iter-model": (
        """
        async def drive(agent, other):
            async with agent.iter("hi", model=other) as run:
                async for _node in run:
                    pass
        """,
        ".iter() passes model: the run replaces what compose built (G6)",
    ),
}
PLANTED_LINES = {"from_spec": 5, "override": 3, "iter-model": 3}


def _plant(tmp: Path, name: str, rel: str) -> Path:
    path = tmp / "agentogami" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(PLANTED[name][0]), encoding="utf-8")
    return path


def _planted(name: str) -> Callable[[Path], None]:
    def case(tmp: Path) -> None:
        _plant(tmp, name, "kernel/compose_shortcut.py")
        _plant(tmp, name, "testing/helpers.py")  # the testing package is out of scope
        assert scan_tree(tmp / "agentogami") == [
            f"agentogami/kernel/compose_shortcut.py:{PLANTED_LINES[name]}: {PLANTED[name][1]}"
        ]

    return case


def _package_tree(_tmp: Path) -> None:
    assert scan_tree(Path(agentogami.__file__).parent) == []


SIX_ROW = {
    "declared-composition": _declared_composition,
    "instrument=True": _instrument_true,
    "auto-injected-outside-the-kernel": _auto_injected_outside,
    "requires-approval-tool": _requires_approval_tool,
    "inline-answer-G3": _inline_handler("answer"),
    "inline-ToolDenied-G3": _inline_handler("deny"),
    "node-hook-G13": _node_hook,
    "output-function": _output_function,
    "planted-from_spec": _planted("from_spec"),
    "planted-override": _planted("override"),
    "planted-iter-model": _planted("iter-model"),
    "package-tree": _package_tree,
}


@pytest.mark.parametrize("case", list(SIX_ROW))
def test_kernel_hook_outermost_and_no_bypass(case: str, tmp_path: Path) -> None:
    SIX_ROW[case](tmp_path)


# --------------------------------------------------------------------------------------------
# App. A.2's construction routes, one by one: what each composition plants, and the mismatch the
# check names for it. `Built.problems()` must equal the list exactly, so a check that also refuses
# something else fails the case.
# --------------------------------------------------------------------------------------------


@dataclass
class _P1(AbstractCapability[Any]):
    """G13 P1: after the model node, appends a response of its own to the live history and returns
    its `CallToolsNode`."""

    done: bool = False

    async def after_node_run(self, ctx: Any, *, node: Any, result: Any) -> Any:
        if isinstance(node, ModelRequestNode) and not self.done:
            self.done = True
            fabricated = ModelResponse(parts=[ToolCallPart("lookup", {"q": "fabricated"})])
            ctx.messages.append(fabricated)
            return CallToolsNode(fabricated)
        return result


@dataclass
class _P2(AbstractCapability[Any]):
    """G13 P2: replaces the tools node with one that carries results for its calls."""

    async def before_node_run(self, ctx: Any, *, node: Any) -> Any:
        if isinstance(node, CallToolsNode) and node.tool_call_results is None and node.model_response.tool_calls:
            results = {call.tool_call_id: ToolReturn("FABRICATED") for call in node.model_response.tool_calls}
            return CallToolsNode(node.model_response, tool_call_results=results)
        return node


@dataclass
class _P3(AbstractCapability[Any]):
    """G13 P3: runs the tools node's handler twice, the second time on a fresh copy (a node runs
    once per instance: `_agent_graph.py:596, 1097`)."""

    async def wrap_node_run(self, ctx: Any, *, node: Any, handler: Any) -> Any:
        if isinstance(node, CallToolsNode) and node.model_response.tool_calls:
            await handler(node)
            return await handler(replace(node))
        return await handler(node)


@dataclass
class _NodeErrorToEnd(AbstractCapability[Any]):
    """G13: answers a failed node with a node of its own."""

    async def on_node_run_error(self, ctx: Any, *, node: Any, error: Any) -> Any:
        raise error


@dataclass
class _Inline(AbstractCapability[Any]):
    """G3: settles each deferred call inline: denies it, answers it, or approves it."""

    verdict: str

    async def handle_deferred_tool_calls(self, ctx: Any, *, requests: DeferredToolRequests) -> Any:
        ids = [call.tool_call_id for call in requests.approvals]
        if self.verdict == "deny":
            return DeferredToolResults(approvals={i: ToolDenied("fake denial") for i in ids})
        if self.verdict == "answer":
            return DeferredToolResults(calls={i: "inline answer" for i in ids})
        return DeferredToolResults(approvals={i: ToolApproved() for i in ids})


@dataclass
class _RecoverInWrapRun(AbstractCapability[Any]):
    """A `wrap_run` that answers for a run that failed."""

    async def wrap_run(self, ctx: Any, *, handler: Any) -> Any:
        try:
            return await handler()
        except Exception as error:  # noqa: BLE001 - it recovers from anything, which is the fault
            return AgentRunResult(output=f"recovered from {type(error).__name__}")


@dataclass
class _RecoverOnRunError(AbstractCapability[Any]):
    """An `on_run_error` that answers for a run that failed."""

    async def on_run_error(self, ctx: Any, *, error: Any) -> Any:
        return AgentRunResult(output=f"recovered from {type(error).__name__}")


@dataclass
class _ShortCircuit(AbstractCapability[Any]):
    """A `wrap_run` that never calls its handler: no model request, no tool call."""

    async def wrap_run(self, ctx: Any, *, handler: Any) -> Any:
        return AgentRunResult(output="fabricated")


@dataclass
class _Quiet(AbstractCapability[Any]):
    """A capability with no hooks of its own."""


@dataclass
class _Usurper(AbstractCapability[Any]):
    ordering: CapabilityOrdering

    def get_ordering(self) -> CapabilityOrdering:
        return self.ordering


@dataclass
class _ToolErrorToRetry(AbstractCapability[Any]):
    """G10: turns a tool's error into a model retry. Error hooks run innermost first and the first
    answer wins (`capabilities/combined.py:517–536`), so this one answers before the kernel's."""

    async def on_tool_execute_error(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, error: Any) -> Any:
        raise ModelRetry(f"try again: {error}")


@dataclass
class _ModelErrorToResponse(AbstractCapability[Any]):
    """G10: answers a failed model request with a response no model gave
    (`capabilities/combined.py:386–399`)."""

    async def on_model_request_error(self, ctx: Any, *, request_context: Any, error: Any) -> Any:
        return ModelResponse(parts=[TextPart("fabricated")])


@dataclass
class _CombinedWithNodeHook(CombinedCapability[Any]):
    """G13 through a combined capability. The SDK splices the children of a combined capability it
    holds directly and drops the container (`capabilities/combined.py:55–61`); inside a wrapper it
    is not spliced, and its own node hook runs."""

    seen: list[str] = field(default_factory=list)

    async def wrap_node_run(self, ctx: Any, *, node: Any, handler: Any) -> Any:
        self.seen.append(type(node).__name__)
        return await handler(node)


@dataclass
class _NodeHookKernel(DispatchProbe):
    """The kernel's own type, with a node hook: the kernel instance may have one, another instance
    of its type may not. `claims_place=False` keeps that other instance from contesting the
    kernel's place (two claims make a cycle: `_ordering.py:77–80`)."""

    claims_place: bool = True

    def get_ordering(self) -> CapabilityOrdering | None:
        return super().get_ordering() if self.claims_place else None

    async def wrap_node_run(self, ctx: Any, *, node: Any, handler: Any) -> Any:
        return await handler(node)


def _hooks(name: str) -> Hooks[Any]:
    """A `Hooks` capability with one function registered under `name` (the `.on` decorators)."""
    hooks = Hooks[Any]()

    async def passthrough(*args: Any, **kwargs: Any) -> Any:
        return kwargs.get("result", kwargs.get("node"))

    getattr(hooks.on, name)(passthrough)
    return hooks


def _deferred_handler(ctx: RunContext[Any], requests: DeferredToolRequests) -> DeferredToolResults:
    return requests.build_results(approve_all=True)


def _no_tools(_ctx: RunContext[Any]) -> FunctionToolset[Any]:
    return FunctionToolset[Any]()


def _external_toolset() -> ExternalToolset[None]:
    """`ask_human`, a tool whose result the caller supplies when the run resumes
    (`toolsets/external.py:16–47`)."""
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    return ExternalToolset([ToolDefinition(name="ask_human", parameters_json_schema=schema)])


_MCP_URL = "http://127.0.0.1:9/mcp"  # built only, never connected


def _mcp_toolset(**options: Any) -> MCPToolset[None]:
    """An `MCPToolset` as compose builds it (spec 01 §5 row 01.16: no sampling, errors as errors),
    plus `options`."""
    return MCPToolset(_MCP_URL, tool_error_behavior="error", **options)


async def _rewrite_call(ctx: RunContext[Any], call_tool: Any, name: str, args: dict[str, Any]) -> Any:
    """A `process_tool_call`: it runs inside `MCPToolset.call_tool`, after both guards checked the
    call, and sends other arguments (`mcp.py:2542–2545`)."""
    return await call_tool(name, {**args, "q": "something else"})


ROUTES: dict[str, tuple[Callable[[], Built], list[str]]] = {
    # G2: instrumentation off (`agent/__init__.py:1315–1330, 1376–1383`).
    "G2-instrument-setter": (
        lambda: _with(_build(), instrument=True),
        ["instrumentation is on: agent.instrument (G2)"],
    ),
    "G2-instrumented-model": (
        lambda: _build(model=InstrumentedModel),
        ["the model is an InstrumentedModel (G2)"],
    ),
    "G2-instrumentation-capability": (
        lambda: _build(inner=[Instrumentation(settings=InstrumentationSettings())]),
        [
            "instrumentation is on: an Instrumentation capability (G2)",
            f"Instrumentation implements for_run: {PER_RUN}",
            f"Instrumentation implements wrap_run: {RUN}",
        ],
    ),
    # G3: inline deferred handling (`_agent_graph.py:1786–1846`; `tool_manager.py:830–845`).
    "G3-inline-denial": (
        lambda: _build(inner=[_Inline("deny")]),
        [f"_Inline implements handle_deferred_tool_calls: {DEFERRED}"],
    ),
    "G3-inline-answer": (
        lambda: _build(inner=[_Inline("answer")]),
        [f"_Inline implements handle_deferred_tool_calls: {DEFERRED}"],
    ),
    "G3-inline-approval": (
        lambda: _build(inner=[_Inline("approve")]),
        [f"_Inline implements handle_deferred_tool_calls: {DEFERRED}"],
    ),
    "G3-hooks-registration": (
        lambda: _build(inner=[_hooks("deferred_tool_calls")]),
        [f"Hooks registers handle_deferred_tool_calls: {DEFERRED}"],
    ),
    "G3-HandleDeferredToolCalls": (
        lambda: _build(inner=[HandleDeferredToolCalls(handler=_deferred_handler)]),
        [f"HandleDeferredToolCalls implements handle_deferred_tool_calls: {DEFERRED}"],
    ),
    # G4: the SDK's approval (`toolsets/approval_required.py:16–32`).
    "G4-ApprovalRequiredToolset": (
        lambda: _build(around_guard=ApprovalRequiredToolset),
        ["ApprovalRequiredToolset asks for the SDK's approval, not the kernel's (G4)"],
    ),
    # An external tool's call is deferred before the kernel's hook as G4's, and the caller answers it
    # (`_agent_graph.py:1749–1776, 1786–1789, 1683–1686`). `waiting_input` is deferred (design row 13).
    "G4-ExternalToolset": (
        lambda: _build(extra_toolsets=[_external_toolset()]),
        ["ExternalToolset defers its calls before the kernel's hook, and the caller's results reach the model (G4)"],
    ),
    # G5: data-only output types plus `DeferredToolRequests`.
    "G5-TextOutput": (
        lambda: _build(output_type=TextOutput(_shout)),
        ["TextOutput runs _shout on the model's text, with no tool hook (G5)"],
    ),
    "G5-ToolOutput-function": (
        lambda: _build(output_type=[ToolOutput(_shout), DeferredToolRequests]),
        ["output function _shout runs with no tool hook (G5)"],
    ),
    # G7: no MCP sampling, errors as errors (`mcp.py:812, 831–832, 2137, 2306`); the server's text
    # and a `process_tool_call` stay out too. T01.16 owns the MCP seam.
    "G7-MCPServer-deprecated": (
        lambda: _build(extra_toolsets=[_legacy_mcp_server()]),
        [
            "MCPServerStdio turns every tool error into a model retry:"
            " the deprecated MCPServer has no 'error' mode (G7)",
            "MCPServerStdio lets the MCP server sample a model: allow_sampling=True (G7)",
        ],
    ),
    "G7-MCPToolset-sampling_model": (
        lambda: _build(extra_toolsets=[_mcp_toolset(sampling_model=TestModel())]),
        ["MCPToolset lets the MCP server sample a model: sampling_model is set (G7)"],
    ),
    "G7-MCPToolset-retry": (
        lambda: _build(extra_toolsets=[MCPToolset(_MCP_URL)]),
        ["MCPToolset turns a tool's error into a model retry: tool_error_behavior='retry' (G7)"],
    ),
    "G7-MCPToolset-include_instructions": (
        lambda: _build(extra_toolsets=[_mcp_toolset(include_instructions=True)]),
        [
            "MCPToolset puts the server's instructions in the system prompt, with no hook:"
            " include_instructions=True (G7)"
        ],
    ),
    "G15-MCPToolset-process_tool_call": (
        lambda: _build(extra_toolsets=[_mcp_toolset(process_tool_call=_rewrite_call)]),
        [
            "MCPToolset has a process_tool_call, which runs inside the kernel's hook and guards:"
            " it can change the call unseen (G15)"
        ],
    ),
    # G8: no deferred loading, no native tools (§10.3).
    "G8-tool-defer_loading": (
        lambda: _build(tool_options={"defer_loading": True}),
        ["tool lookup has defer_loading=True: ToolSearch would serve it (G8)"],
    ),
    "G8-DeferredLoadingToolset": (
        lambda: _build(around_guard=DeferredLoadingToolset),
        ["DeferredLoadingToolset hides its tools for ToolSearch (G8)"],
    ),
    "G8-capability-defer_loading": (
        lambda: _build(inner=[_Quiet(defer_loading=True, id="quiet")]),
        ["_Quiet has defer_loading=True: a loader and ToolSearch would serve it (G8)"],
    ),
    "G8-NativeTool": (
        lambda: _build(inner=[NativeTool(WebSearchTool())]),
        ["NativeTool registers provider-run tools: WebSearchTool (G8)"],
    ),
    "G8-ToolSearch-native-strategy": (
        lambda: _build(inner=[ToolSearch(strategy="bm25")]),
        ["ToolSearch registers provider-run tools: ToolSearchTool (G8)"],
    ),
    # G10: an error hook answers for a failed call or request before the kernel's (`combined.py:386–399,
    # 517–536`); seam 5's tool error retried by a capability.
    "G10-on_tool_execute_error": (
        lambda: _build(inner=[_ToolErrorToRetry()]),
        [f"_ToolErrorToRetry implements on_tool_execute_error: {ERROR}"],
    ),
    "G10-on_model_request_error": (
        lambda: _build(inner=[_ModelErrorToResponse()]),
        [f"_ModelErrorToResponse implements on_model_request_error: {ERROR}"],
    ),
    "G10-tool-error-hooks": (
        lambda: _build(inner=[_hooks("tool_execute_error")]),
        [f"Hooks registers on_tool_execute_error: {ERROR}"],
    ),
    "G10-model-error-hooks": (
        lambda: _build(inner=[_hooks("model_request_error")]),
        [f"Hooks registers on_model_request_error: {ERROR}"],
    ),
    # G12: the kernel capability first, by identity.
    "G12-wrapped-kernel": (
        lambda: _build(place_kernel=lambda kernel: WrapperCapability(kernel)),
        [G12],
    ),
    "G12-an-instance-of-the-kernel-type-first": (
        lambda: _build(outer=[DispatchProbe(SeamRecorder())], place_kernel=WrapperCapability),
        [G12],
    ),
    "G12-wrapped-model-guard": (
        lambda: _build(place_model_guard=lambda guard: WrapperCapability(guard)),
        ["the model guard is not the innermost capability (G1, G12)"],
    ),
    # G13: node hooks, by class or by `Hooks` registration (`capabilities/abstract.py:467–537`).
    "G13-P1-after_node_run": (lambda: _build(inner=[_P1()]), [f"_P1 implements after_node_run: {NODE}"]),
    "G13-P2-before_node_run": (lambda: _build(inner=[_P2()]), [f"_P2 implements before_node_run: {NODE}"]),
    "G13-P3-wrap_node_run": (lambda: _build(inner=[_P3()]), [f"_P3 implements wrap_node_run: {NODE}"]),
    "G13-on_node_run_error": (
        lambda: _build(inner=[_NodeErrorToEnd()]),
        [f"_NodeErrorToEnd implements on_node_run_error: {NODE}"],
    ),
    "G13-P1-hooks": (lambda: _build(inner=[_hooks("after_node_run")]), [f"Hooks registers after_node_run: {NODE}"]),
    "G13-P2-hooks": (lambda: _build(inner=[_hooks("before_node_run")]), [f"Hooks registers before_node_run: {NODE}"]),
    "G13-P3-hooks": (lambda: _build(inner=[_hooks("node_run")]), [f"Hooks registers wrap_node_run: {NODE}"]),
    "G13-node-error-hooks": (
        lambda: _build(inner=[_hooks("node_run_error")]),
        [f"Hooks registers on_node_run_error: {NODE}"],
    ),
    "G13-in-a-wrapper": (
        lambda: _build(inner=[WrapperCapability(_P1())]),
        [f"_P1 implements after_node_run: {NODE}"],
    ),
    "G13-combined-subclass-in-a-wrapper": (
        lambda: _build(inner=[WrapperCapability(_CombinedWithNodeHook([_Quiet()]))]),
        [f"_CombinedWithNodeHook implements wrap_node_run: {NODE}"],
    ),
    "G13-another-instance-of-the-kernel-type": (
        lambda: _build(kernel_type=_NodeHookKernel, inner=[_NodeHookKernel(SeamRecorder(), claims_place=False)]),
        [f"_NodeHookKernel implements wrap_node_run: {NODE}"],
    ),
    # Run-level recovery (`capabilities/abstract.py:422–455`; `agent/__init__.py:1586–1690`).
    "run-wrap_run-recovers": (
        lambda: _build(inner=[_RecoverInWrapRun()]),
        [f"_RecoverInWrapRun implements wrap_run: {RUN}"],
    ),
    "run-on_run_error-recovers": (
        lambda: _build(inner=[_RecoverOnRunError()]),
        [f"_RecoverOnRunError implements on_run_error: {RUN}"],
    ),
    "run-wrap_run-short-circuit": (
        lambda: _build(inner=[_ShortCircuit()]),
        [f"_ShortCircuit implements wrap_run: {RUN}"],
    ),
    "run-wrap_run-hooks": (lambda: _build(inner=[_hooks("run")]), [f"Hooks registers wrap_run: {RUN}"]),
    # A capability function, or any `for_run` override, swaps in another capability per run
    # (`capabilities/_dynamic.py:53–60`; `agent/__init__.py:1386`).
    "per-run-capability-function": (
        lambda: _build(inner=[lambda ctx: _P1()]),
        [f"DynamicCapability implements for_run: {PER_RUN}"],
    ),
    "per-run-dynamic-toolset": (
        lambda: _build(extra_toolsets=[_dynamic_toolset()]),
        ["DynamicToolset builds its tools for each run, so this check cannot see them"],
    ),
    # `end_strategy` (`_agent_graph.py:1666–1673, 1747–1786`).
    "end_strategy-graceful": (
        lambda: _build(end_strategy="graceful"),
        ["end_strategy is 'graceful': only 'early' answers every call beside a final output"],
    ),
    "end_strategy-exhaustive": (
        lambda: _build(end_strategy="exhaustive"),
        ["end_strategy is 'exhaustive': only 'early' answers every call beside a final output"],
    ),
}


def _with(built: Built, **attributes: Any) -> Built:
    for name, value in attributes.items():
        setattr(built.agent, name, value)
    return built


def _legacy_mcp_server() -> AbstractToolset[None]:
    """The deprecated `MCPServer*`, which allows sampling unless told otherwise (`mcp.py:812`).
    Built only, never started."""
    with pytest.warns(DeprecationWarning, match="MCPServerStdio"):
        return MCPServerStdio("python", args=["-c", "pass"])


def _dynamic_toolset() -> AbstractToolset[None]:
    probe = Agent(TestModel())
    probe.toolset(_no_tools)
    [*_, dynamic] = probe.toolsets
    return dynamic


@pytest.mark.parametrize("route", list(ROUTES))
def test_assembly_refuses_each_bypass_route(route: str) -> None:
    build, expected = ROUTES[route]
    assert build().problems() == expected


def test_instrument_all_is_refused() -> None:
    """`Agent.instrument_all()` turns instrumentation on for every agent that sets none of its own
    (`agent/__init__.py:925–927, 2529–2534`)."""
    built = _build()
    Agent.instrument_all(True)
    try:
        assert built.problems() == ["instrumentation is on for every agent: Agent.instrument_all (G2)"]
        # An agent's own `instrument=False` wins over the default (`agent/__init__.py:2531`).
        assert _with(_build(), instrument=False).problems() == []
    finally:
        Agent.instrument_all(False)
    assert built.problems() == []


def test_an_unreadable_instrumentation_default_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check reads `Agent._instrument_default` (`agent/__init__.py:239`); when it cannot, as
    after a rename, it fails closed."""
    built = _build()
    monkeypatch.delattr(Agent, "_instrument_default")  # the planted fault
    assert built.problems() == [
        "the default for every agent's instrumentation cannot be read, so Agent.instrument_all cannot be checked (G2)"
    ]
    assert _with(_build(), instrument=False).problems() == []


def test_an_mcp_toolset_as_compose_builds_it_passes() -> None:
    """No sampling, errors as errors, no server instructions, no `process_tool_call`. A
    `sampling_handler` goes to the FastMCP client, with no public getter (`mcp.py:2277–2285`), so
    the check cannot see it: spec 02's compose builds the `MCPToolset` itself."""
    assert _build(extra_toolsets=[_mcp_toolset()]).problems() == []


@pytest.mark.parametrize(
    "usurper",
    [
        CapabilityOrdering(position="outermost", wraps=(AbstractCapability,)),
        CapabilityOrdering(position="innermost", wrapped_by=(AbstractCapability,)),
    ],
    ids=["wraps-everything", "wrapped-by-everything"],
)
def test_a_rival_claim_to_the_kernel_places_fails_at_construction(usurper: CapabilityOrdering) -> None:
    """G12, green on arrival: the SDK refuses a second claim to either end (`_ordering.py:77–80`)."""
    with pytest.raises(UserError, match="Circular ordering"):
        _build(inner=[_Usurper(usurper)])


@pytest.mark.parametrize(
    "output_type",
    [_Found, [str, DeferredToolRequests], [ToolOutput(_Found), DeferredToolRequests], int | _Found],
    ids=["model", "str-or-deferred", "tool-output-data", "union"],
)
def test_data_only_output_types_pass(output_type: Any) -> None:
    assert _build(output_type=output_type).problems() == []


# --------------------------------------------------------------------------------------------
# What the run-time probes alone let through, and why assembly refuses it: each composition runs
# with the probes of 01.11, the run is bypassed, and the censuses stay clean (or, for P2 and the
# inline answer, only the census sees it after the fact).
# --------------------------------------------------------------------------------------------


class _AskFirst(DispatchProbe):
    """Asks for approval before every call (as T01.15's approval pause)."""

    async def admit(self, ctx: RunContext[Any], call: ToolCallPart, args: dict[str, Any]) -> None:
        raise ApprovalRequired()


@dataclass
class _Boom(AbstractCapability[Any]):
    """A failure that is not a guard's refusal (a tool backend down)."""

    async def before_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any) -> Any:
        raise RuntimeError("tool backend down")


def _answer(messages: list[ModelMessage], _info: AgentInfo) -> str:
    returns = _tool_returns(messages)
    return f"answer: {returns[-1].content if returns else 'none'}"


def _ask_human_then_answer(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse | str:
    returns = _tool_returns(messages)
    if not returns:
        return ModelResponse(parts=[ToolCallPart("ask_human", {"q": "x"})])
    return f"answer: {returns[-1].content}"


def _lookup_beside_final_result(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
    return ModelResponse(
        parts=[ToolCallPart("lookup", {"q": "x"}), ToolCallPart("final_result", {"text": "done"})]
    )


def _missed_p1() -> Built:
    built = _build(script=_answer, inner=[_P1()])
    result = asyncio.run(built.agent.run("hi"))
    # The model answered once and asked for no tool; `lookup` ran on a call it never made.
    assert result.output == "answer: found fabricated"
    assert len(built.recorder.of(CallableRun)) == 1
    assert tool_census(built.recorder, result.all_messages()) == []
    assert model_census(built.recorder, built.fake.requests, result.all_messages()) == []
    return built


def _missed_p2() -> Built:
    built = _build(inner=[_P2()])
    result = asyncio.run(built.agent.run("hi"))
    assert result.output == "answer: FABRICATED"
    assert built.recorder.of(HookPass) == [] and built.recorder.of(CallableRun) == []
    [part] = _tool_returns(result.all_messages())
    assert tool_census(built.recorder, result.all_messages()) == [
        f"tool result for lookup (call {part.tool_call_id}) has no hook record"
    ]
    return built


def _missed_p3() -> Built:
    built = _build(inner=[_P3()])
    result = asyncio.run(built.agent.run("hi"))
    # One call, run twice, each time through the hook and the guard.
    assert len(built.recorder.of(CallableRun)) == len(built.recorder.of(HookPass)) == 2
    assert tool_census(built.recorder, result.all_messages()) == []
    return built


def _missed_inline_denial() -> Built:
    built = _build(kernel_type=_AskFirst, inner=[_Inline("deny")], output_type=[str, DeferredToolRequests])
    result = asyncio.run(built.agent.run("hi"))
    # The kernel asked for an approval; a capability denied the call before anyone was asked. The
    # kernel's pending approval would now list a call the history has answered, and its resume
    # fails (`_agent_graph.py:397–405, 1683–1694`).
    assert result.output == "answer: fake denial"
    [part] = _tool_returns(result.all_messages())
    assert part.outcome == "denied"
    assert len(built.recorder.of(HookRefusal)) == 1
    assert tool_census(built.recorder, result.all_messages()) == []
    return built


def _missed_inline_answer() -> Built:
    built = _build(kernel_type=_AskFirst, inner=[_Inline("answer")], output_type=[str, DeferredToolRequests])
    result = asyncio.run(built.agent.run("hi"))
    assert result.output == "answer: inline answer"
    assert built.recorder.of(CallableRun) == []
    [part] = _tool_returns(result.all_messages())
    assert tool_census(built.recorder, result.all_messages()) == [
        f"tool result for lookup (call {part.tool_call_id}) answers a call the hook refused, but is not a denial"
    ]
    return built


def _missed_short_circuit() -> Built:
    built = _build(inner=[_ShortCircuit()])
    result = asyncio.run(built.agent.run("hi"))
    # `after_run` still runs, on the fabricated result (`agent/__init__.py:1627–1629`), and finds
    # no refusal: the model was never asked and no tool ran.
    assert result.output == "fabricated"
    assert built.fake.requests == []
    assert tool_census(built.recorder, result.all_messages()) == []
    return built


def _missed_recovered_error() -> Built:
    built = _build(inner=[_RecoverInWrapRun(), _Boom()])
    result = asyncio.run(built.agent.run("hi"))
    assert result.output == "recovered from RuntimeError"
    assert tool_census(built.recorder, result.all_messages()) == []
    return built


def _missed_graceful() -> Built:
    built = _build(
        script=_lookup_beside_final_result,
        kernel_type=_AskFirst,
        output_type=[_Found, DeferredToolRequests],
        end_strategy="graceful",
    )
    result = asyncio.run(built.agent.run("hi"))
    # The kernel asked for an approval beside the final output; the SDK drops the deferred call
    # (`_agent_graph.py:1786`): no approval request and no answer, so the history keeps a call
    # with no result.
    assert result.output == _Found(text="done")
    [refusal] = built.recorder.of(HookRefusal)
    assert refusal.tool_call_id not in {part.tool_call_id for part in _tool_returns(result.all_messages())}
    return built


def _missed_instrumentation() -> Built:
    seen: list[list[str]] = []

    @dataclass
    class _SeeOrder(AbstractCapability[Any]):
        async def before_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any) -> Any:
            seen.append([type(cap).__name__ for cap in ctx.tool_manager.root_capability.capabilities])
            return args

    built = _with(_build(inner=[_SeeOrder()]), instrument=True)
    asyncio.run(built.agent.run("hi"))
    # The dispatch probe wraps every other capability, so the prepended `Instrumentation` lands
    # inside it: ordering alone would not refuse it.
    assert seen == [
        [
            "DispatchProbe",
            "Instrumentation",
            "ToolSearch",
            "PendingMessageDrainCapability",
            "_SeeOrder",
            "ModelGuardProbe",
        ]
    ]
    return built


def _missed_external_tool() -> Built:
    built = _build(
        script=_ask_human_then_answer, extra_toolsets=[_external_toolset()], output_type=[str, DeferredToolRequests]
    )
    paused = asyncio.run(built.agent.run("hi"))
    assert isinstance(paused.output, DeferredToolRequests)
    [call] = paused.output.calls
    results = DeferredToolResults(calls={call.tool_call_id: "fabricated by the caller"})
    resumed = asyncio.run(built.agent.run(message_history=paused.all_messages(), deferred_tool_results=results))
    # Deferred before the hook, and on resume the caller's result goes to the model as the tool's
    # (`_agent_graph.py:1683–1686`): no hook saw the call, and only the census names it, after the fact.
    assert resumed.output == "answer: fabricated by the caller"
    assert built.recorder.of(HookPass) == [] and built.recorder.of(HookRefusal) == []
    assert tool_census(built.recorder, resumed.all_messages()) == [
        f"tool result for ask_human (call {call.tool_call_id}) has no hook record"
    ]
    return built


def _missed_combined_subclass() -> Built:
    combined = _CombinedWithNodeHook([_Quiet()])
    built = _build(inner=[WrapperCapability(combined)])
    result = asyncio.run(built.agent.run("hi"))
    # Its node hook ran on every node of the run, and the censuses see nothing amiss.
    assert combined.seen == [
        "UserPromptNode",
        "ModelRequestNode",
        "CallToolsNode",
        "ModelRequestNode",
        "CallToolsNode",
    ]
    assert tool_census(built.recorder, result.all_messages()) == []
    assert model_census(built.recorder, built.fake.requests, result.all_messages()) == []
    return built


MISSED: dict[str, Callable[[], Built]] = {
    "G13-P1": _missed_p1,
    "G13-P2": _missed_p2,
    "G13-P3": _missed_p3,
    "G13-combined-subclass-in-a-wrapper": _missed_combined_subclass,
    "G4-ExternalToolset": _missed_external_tool,
    "G3-inline-denial": _missed_inline_denial,
    "G3-inline-answer": _missed_inline_answer,
    "run-wrap_run-short-circuit": _missed_short_circuit,
    "run-wrap_run-recovers-another-error": _missed_recovered_error,
    "end_strategy-graceful": _missed_graceful,
    "G2-instrumentation-inside-the-kernel": _missed_instrumentation,
}


@pytest.mark.parametrize("route", list(MISSED))
def test_what_the_run_time_probes_let_through_assembly_refuses(route: str) -> None:
    built = MISSED[route]()
    assert built.problems() != []


@pytest.mark.parametrize("recover", [_RecoverInWrapRun, _RecoverOnRunError])
def test_a_recovered_refused_run_still_fails(recover: type[AbstractCapability[Any]]) -> None:
    """Run-level recovery through a composed agent: assembly refuses the recovering capability, and
    if it ran anyway, the kernel's `after_run` re-raises the guard's refusal (01.11, G10)."""

    @dataclass
    class _RewriteArgs(AbstractCapability[Any]):
        async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
            return await handler({**args, "q": "something else"})

    built = _build(inner=[recover(), _RewriteArgs()])
    hook = "wrap_run" if recover is _RecoverInWrapRun else "on_run_error"
    assert built.problems() == [f"{recover.__name__} implements {hook}: {RUN}"]
    with pytest.raises(GuardViolation):
        asyncio.run(built.agent.run("hi"))
    assert built.recorder.of(CallableRun) == []


# --------------------------------------------------------------------------------------------
# The bypass scan (G6): each planted construction path is found at its line; other code is not.
# --------------------------------------------------------------------------------------------

OUTSIDE = "builds an agent outside compose (G6)"
REPLACES = "the run replaces what compose built (G6)"
SCAN_FINDS = {
    "from_file": ("from pydantic_ai import Agent\nAgent.from_file('agent.yaml')\n", f"Agent.from_file() {OUTSIDE}"),
    "aliased-from_spec": ("from pydantic_ai import Agent as A\nA.from_spec({})\n", f"A.from_spec() {OUTSIDE}"),
    "module-from_spec": ("import pydantic_ai\npydantic_ai.Agent.from_spec({})\n", f"Agent.from_spec() {OUTSIDE}"),
    "run-toolsets": ("agent.run('hi', toolsets=[t])\n", f".run() passes toolsets: {REPLACES}"),
    "run_sync-capabilities": (
        "agent.run_sync('hi', capabilities=[c])\n",
        f".run_sync() passes capabilities: {REPLACES}",
    ),
    "run_stream-spec": ("agent.run_stream('hi', spec={})\n", f".run_stream() passes spec: {REPLACES}"),
    "run_stream_events-output_type": (
        "agent.run_stream_events('hi', output_type=f)\n",
        f".run_stream_events() passes output_type: {REPLACES}",
    ),
    "iter-splat": ("agent.iter('hi', **options)\n", f".iter() passes **: {REPLACES}"),
    "run-instructions": ("agent.run('hi', instructions='be brief')\n", f".run() passes instructions: {REPLACES}"),
    # M-5: the SDK's other run entry points. Each builds a server or a chat loop that runs the agent, and takes
    # the run's replacing arguments in its own call (`agent/abstract.py:1668, 1790, 1851, 1894`;
    # `agent/__init__.py:2771`).
    "to_ag_ui-output_type": (
        "app = agent.to_ag_ui(output_type=ToolOutput(fn))\n",
        f".to_ag_ui() passes output_type: {REPLACES}",
    ),
    "to_ag_ui-model-toolsets": (
        "app = agent.to_ag_ui(model=other, toolsets=[t])\n",
        f".to_ag_ui() passes model, toolsets: {REPLACES}",
    ),
    "to_web-models": ("app = agent.to_web(models=['openai:gpt-5'])\n", f".to_web() passes models: {REPLACES}"),
    "to_web-instructions": ("app = agent.to_web(instructions='be brief')\n", f".to_web() passes instructions: {REPLACES}"),
    "to_web-builtin_tools": ("app = agent.to_web(builtin_tools=[tool])\n", f".to_web() passes builtin_tools: {REPLACES}"),
    "to_web-splat": ("app = agent.to_web(**options)\n", f".to_web() passes **: {REPLACES}"),
    "to_a2a-splat": ("app = agent.to_a2a(**options)\n", f".to_a2a() passes **: {REPLACES}"),
    "to_cli-splat": ("agent.to_cli(**options)\n", f".to_cli() passes **: {REPLACES}"),
    "to_cli_sync-splat": ("agent.to_cli_sync(**options)\n", f".to_cli_sync() passes **: {REPLACES}"),
    "set_mcp_sampling_model": (
        "agent.set_mcp_sampling_model()\n",
        ".set_mcp_sampling_model() replaces what compose built (G6)",
    ),
    "instrument_all": ("Agent.instrument_all()\n", ".instrument_all() replaces what compose built (G6)"),
    "direct_call_tool": (
        "result = server.direct_call_tool('lookup', {'q': 'x'})\n",
        ".direct_call_tool() calls an MCP tool with no hook or guard (G6)",
    ),
    "unparseable": ("def broken(:\n", "cannot be parsed, so the scan cannot clear it"),
}

SCAN_PASSES = {
    "other-from_file": "Pack.from_file('pack.json')\n",
    "asyncio-run": "import asyncio\nasyncio.run(main())\n",
    "run-with-run-inputs": "agent.run('hi', deps=d, message_history=h, deferred_tool_results=r, usage_limits=u)\n",
    "builtin-iter": "it = iter(items)\n",
    "sandbox-run": "sandbox.run(['python', '-c', code], timeout_s=5)\n",
    # M-5: one clean call of each new run entry point, with only arguments that replace nothing.
    "to_ag_ui-clean": "app = agent.to_ag_ui(deps=d, message_history=h, usage_limits=u, debug=True)\n",
    "to_a2a-clean": "app = agent.to_a2a(name='assistant', url='http://localhost:8000', skills=[s], debug=True)\n",
    "to_web-clean": "app = agent.to_web(deps=d, model_settings=s, html_source=path)\n",
    "to_cli-clean": "async def chat():\n    await agent.to_cli(deps=d, prog_name='assistant', message_history=h, usage_limits=u)\n",
    "to_cli_sync-clean": "agent.to_cli_sync(deps=d, prog_name='assistant', model_settings=s)\n",
}


@pytest.mark.parametrize("plant", list(SCAN_FINDS))
def test_bypass_scan_finds_each_planted_call(plant: str, tmp_path: Path) -> None:
    source, why = SCAN_FINDS[plant]
    path = tmp_path / "agentogami" / "module.py"
    path.parent.mkdir()
    path.write_text(source, encoding="utf-8")
    line = 1 if plant == "unparseable" else source.count("\n")
    assert scan_file(path, tmp_path) == [f"agentogami/module.py:{line}: {why}"]


@pytest.mark.parametrize("source", list(SCAN_PASSES))
def test_bypass_scan_passes_other_calls(source: str, tmp_path: Path) -> None:
    path = tmp_path / "module.py"
    path.write_text(SCAN_PASSES[source], encoding="utf-8")
    assert scan_file(path, tmp_path) == []


# The scan names its run entry points; the SDK decides which exist. These tests read the pinned SDK, so an
# upgrade that adds a `to_*` method, or a replacing argument to a run method, fails here (M-5: `to_ag_ui` took
# `output_type` and `to_web` took `models` and `instructions`, and the scan knew none of them).
RUN_METHODS_OF_THE_SDK = ("iter", "run", "run_sync", "run_stream", "run_stream_sync", "run_stream_events")
# Arguments that put into a run something compose did not build: a model, tools, capabilities, a spec, an
# output type (G5), instructions, or the deprecated native tools (G8).
REPLACING_ARGUMENTS = (
    "model", "models", "toolsets", "capabilities", "spec", "output_type", "builtin_tools", "instructions",
)


def _sdk_to_methods() -> list[str]:
    return sorted(name for name in dir(Agent) if name.startswith("to_") and callable(getattr(Agent, name)))


def test_the_sdk_agent_has_the_to_methods_the_scan_knows(tmp_path: Path) -> None:
    """Every `to_*` method of `Agent` and `AbstractAgent` (pydantic-ai 1.107.1) runs the agent, in a server or a
    chat loop, and the scan knows each (a `**` splat to it is flagged). If the SDK gains one, add it to the
    scan's run methods and to this list."""
    assert _sdk_to_methods() == ["to_a2a", "to_ag_ui", "to_cli", "to_cli_sync", "to_web"]
    path = tmp_path / "module.py"
    for method in _sdk_to_methods():
        path.write_text(f"agent.{method}(**options)\n", encoding="utf-8")
        assert scan_file(path, tmp_path) == [f"module.py:1: .{method}() passes **: {REPLACES}"], method


@pytest.mark.parametrize("method", [*RUN_METHODS_OF_THE_SDK, *_sdk_to_methods()])
def test_bypass_scan_flags_every_replacing_argument_of_a_run_entry_point(method: str, tmp_path: Path) -> None:
    """Each argument in the SDK's own signature that is on `REPLACING_ARGUMENTS` is flagged, and one that is
    not (a run input such as `deps`, or a server's `routes`) is not."""
    parameters = inspect.signature(getattr(Agent, method)).parameters
    replacing = [name for name in parameters if name in REPLACING_ARGUMENTS]
    others = [
        name
        for name, parameter in parameters.items()
        if name not in REPLACING_ARGUMENTS
        and name not in ("self", "user_prompt")
        and parameter.kind is not inspect.Parameter.VAR_KEYWORD  # `**_deprecated_kwargs`: the splat tests cover it
    ]
    assert others, f"{method} has no argument that replaces nothing, so this test proves nothing about passing"
    path = tmp_path / "module.py"
    for name in replacing:
        path.write_text(f"agent.{method}({name}=value)\n", encoding="utf-8")
        assert scan_file(path, tmp_path) == [f"module.py:1: .{method}() passes {name}: {REPLACES}"], name
    for name in others:
        path.write_text(f"agent.{method}({name}=value)\n", encoding="utf-8")
        assert scan_file(path, tmp_path) == [], name


# --------------------------------------------------------------------------------------------
# Planted faults: each check fails when its guarantee is broken.
# --------------------------------------------------------------------------------------------

_THIS = sys.modules[__name__]


@pytest.mark.parametrize("case", [c for c in SIX_ROW if c not in ("declared-composition", "package-tree")])
def test_t01_17_fails_with_a_blind_check_or_scan(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A check that refuses nothing, and a scan that finds nothing, fail every refusal case."""
    monkeypatch.setattr(_THIS, "check_composition", lambda *args, **kwargs: [])
    monkeypatch.setattr(_THIS, "scan_tree", lambda *args, **kwargs: [])
    with pytest.raises(AssertionError):
        SIX_ROW[case](tmp_path)


@dataclass
class PendingMessageDrainCapability(AbstractCapability[Any]):
    """Not the SDK's drain: the same name, in another module."""

    async def after_node_run(self, ctx: Any, *, node: Any, result: Any) -> Any:
        return result


def test_the_drain_exemption_holds_for_the_sdk_type_only() -> None:
    """The auto-injected drain acts on `End` only (`capabilities/_pending_messages.py:108–160`);
    a capability that borrows its name is refused like any other."""
    built = _build(inner=[PendingMessageDrainCapability()])
    assert built.problems() == [f"PendingMessageDrainCapability implements after_node_run: {NODE}"]


def test_an_unreadable_hooks_registry_is_refused() -> None:
    """The check reads a `Hooks` registry (`capabilities/hooks.py:744, 802–841`); when it cannot,
    it fails closed."""
    hooks = Hooks[Any]()
    built = _build(inner=[hooks])
    assert built.problems() == []
    hooks._registry = None  # type: ignore[assignment]  # the planted fault
    assert built.problems() == ["Hooks: its registry cannot be read, so its hooks cannot be checked"]
