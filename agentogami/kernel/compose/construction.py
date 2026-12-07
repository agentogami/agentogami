"""Construction conformance in production (work item 02.93; compose-context.md section 5 row 02.93; design section
4.1 L225, L238-239, section 4.6 L363-367, I1 L522, A3 L1366; spec 01 App. A.2 G1-G15).

- `check_composition(agent, kernel, model_guard)`: every route around the kernel capability in an agent, in
  words; `[]` is an agent runtime may run. `compose.engine.check_engine` runs it, so `build_engine` refuses a
  composition at assemble (`SpecRejected`: a spec refused at build) and `Composer.check` refuses the same one at
  run start (`GovernanceBypass`: a request that skips the governed path; G12).
- `capability_refusals(capabilities)`, `toolset_refusals(toolsets)`: the same rules on what a caller hands
  `build_engine`, before it builds (a function of the run context is refused there, as the SDK would wrap it).
- `composition_report(agent, kernel, *, client=None)`: the `CompositionReport` record of an agent, the kernel
  capability first as `agentogami.kernel` (A3).

The rules are T01.17's (`agentogami/testing/seams/construction.py:check_composition`), in the same words, behind
an area prefix (`capabilities:`, `toolsets:`, `output:`, `model:`, `agent:`), on public APIs. Where the seams
read a private SDK name, production relies on what compose guarantees, line by line:

- `Agent._instrument_default` (`Agent.instrument_all`'s class default, `agent/__init__.py:239, 927`): compose
  sets `agent.instrument = False`, and an agent's own setting wins over the default (`:2531`). So the rule is
  `agent.instrument is False`; `None` is refused, as the default could then turn instrumentation on (G2).
- `Hooks._registry` (`capabilities/hooks.py:744, 802-841`): every `Hooks` capability is refused, registered or
  not, since a function registered after this check would run unchecked (G13). Compose never builds one.
- `pydantic_ai.toolsets._dynamic.DynamicToolset`: a toolset node of any class that implements `for_run` or
  `for_run_step` beyond the SDK's own wrapper and combined toolsets (which hand back the same children,
  `toolsets/wrapper.py:31-41`, `toolsets/combined.py:44-51`) is refused as dynamic; the SDK's dynamic toolset
  is one (`toolsets/_dynamic.py:61, 76`). Compose builds every toolset itself, as a `FunctionToolset`.
- `InstrumentedModel` and `WrapperModel` (`pydantic_ai.models.instrumented`, `.wrapper`): only the gateway
  imports a model submodule (`tests/kernel/gateway/test_gateway_choke_point.py`, 02.50). The agent's model must
  be the model guard's, and compose hands the guard the `GovernedModel` gateway built (`check_engine` holds it
  by identity): a model compose did not build is refused (G1), an instrumented one with it.

One private name stays: the drain exemption matches the SDK's auto-injected
`pydantic_ai.capabilities._pending_messages.PendingMessageDrainCapability` by its module and qualified name
(exactly, not along the MRO), whose `after_node_run` acts on `End` only (`capabilities/_pending_messages.py:
108-160`). The SDK exports no public name for it; a rename fails closed (its node hook is then refused).

What `agent.iter()` adds for each run, and where it is checked:

- the middle capabilities after the SDK's `for_run` (`agent/__init__.py:1386`): at assemble and at run start.
  No capability node may implement `for_run` (by class or on the instance; the kernel's parts too), so
  `CombinedCapability.for_run` and `WrapperCapability.for_run` hand back the same tree (`capabilities/
  combined.py:77-81`, `wrapper.py:96-100`): the run's capabilities are the ones checked here. Runtime also
  checks the run's first and last capability by identity once `iter` resolved them (02.32).
- a capability holding `Hooks`: at assemble and at run start, anywhere in the tree (above).
- the toolsets `for_run` adds (`agent/__init__.py:1461`): at assemble and at run start, no toolset node
  implements `for_run` or `for_run_step` (above). With the run's capability the agent's own, its capability
  toolsets are the ones built with the agent (`:1404-1418`), which `agent.toolsets` lists (`:2668-2705`), and
  each must be in the kernel's guard (G15).
- G15: at assemble and at run start, every toolset in `agent.toolsets` is the kernel's own dispatch guard
  (`kernel.guard`, its ledger, not the run-level one) outermost, or the SDK's own function toolset left empty;
  the run-level guard is the kernel capability's `get_wrapper_toolset` at `_get_toolset` (`:2635`). An MCP
  `process_tool_call`, which changes the call inside both guards, is refused.
- G5: at assemble and at run start. `output_type` is a read-only property (`:995`); a run's `output_type=` is
  the scan's (G6, `compose/scan.py`), as are a run's `model=`, `toolsets=`, `capabilities=`, `spec=` and
  `instructions=`, which no check of the built agent can see.
- G7: at assemble and at run start, so a `set_mcp_sampling_model()` after assembly is refused at run start; a
  `sampling_handler` goes to the FastMCP client with no public getter (`mcp.py:2277-2285`) and cannot be
  checked: compose builds every MCP toolset itself (spec 04), and the scan flags `set_mcp_sampling_model` and
  `run_mcp_servers`.
- The `Instrumentation` capability the SDK prepends at run start (`:1318-1330, 1376-1383`): at both, through
  `agent.instrument is False` and the governed model. The `DeferredCapabilityLoader` (`:1389-1395`) comes only
  with a deferred capability, refused (G8).
- Accepted by spec 01 App. A.2, not checked: `SkipToolExecution` (G9) and `RunContext.enqueue` (G14).

Pattern from deepagents@4394bcd libs/deepagents/deepagents/graph.py:_REQUIRED_MIDDLEWARE (L242-257) and
libs/deepagents/deepagents/_excluded_middleware.py:_validate_excluded_middleware_config (L23-66: the required
scaffolding cannot be removed, and a composition without it raises instead of running degraded), adapted: the
kernel capability is required and stays first, by identity.
"""

from __future__ import annotations

import inspect
import types
import typing
from collections.abc import Iterator, Sequence
from typing import Any

from pydantic import Field

from pydantic_ai import Agent
from pydantic_ai.capabilities import (
    AbstractCapability,
    CombinedCapability,
    DynamicCapability,
    Hooks,
    Instrumentation,
    ToolSearch,
    WrapperCapability,
)
from pydantic_ai.mcp import MCPServer, MCPToolset
from pydantic_ai.output import NativeOutput, PromptedOutput, TextOutput, ToolOutput
from pydantic_ai.toolsets import (
    AbstractToolset,
    ApprovalRequiredToolset,
    CombinedToolset,
    DeferredLoadingToolset,
    ExternalToolset,
    FunctionToolset,
    WrapperToolset,
)

from agentogami.kernel.compose.scan import ClientCheck
from agentogami.kernel.compose.validation import _ReportRecord
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability
from agentogami.kernel.gateway import ModelGuard

__all__ = ["CompositionReport", "capability_refusals", "check_composition", "composition_report", "toolset_refusals"]

KERNEL = "agentogami.kernel"
"""The kernel capability's name in a composition report."""


# capability may implement, and why.
_NODE = "only the kernel capability may replace a node or its result (G13)"
_RUN = "only the kernel capability may end a run with a result of its own"
_ERROR = "only the kernel capability may answer for a failed tool call or model request (G10)"
_PER_RUN = "for_run"
_KERNEL_ONLY: dict[str, str] = {
    "after_node_run": _NODE,
    "before_node_run": _NODE,
    _PER_RUN: "it can become another capability for each run, after this check",
    "get_wrapper_toolset": "only the kernel capability may wrap tool execution (G15)",
    "handle_deferred_tool_calls": "only the kernel capability may answer or deny a deferred call (G3)",
    "on_model_request_error": _ERROR,
    "on_node_run_error": _NODE,
    "on_run_error": _RUN,
    "on_tool_execute_error": _ERROR,
    "wrap_node_run": _NODE,
    "wrap_run": _RUN,
}
_DYNAMIC_INPUT = "a dynamic {kind} (a function of the run context) is refused"
_DRAIN = ("pydantic_ai.capabilities._pending_messages", "PendingMessageDrainCapability")  # the one private name


class CompositionReport(_ReportRecord):
    """What an assembled agent runs with (A3): `capabilities` in the SDK's run order, the kernel capability
    as `agentogami.kernel` and every other by its class's dotted path; `toolsets`, each as its wrappers around
    the toolset and its tools (the SDK's own empty function toolset left out); `model`, the governed model's
    name; and `client`, the client scan of the folder the report was asked for (`scan_client`), if any."""

    capabilities: tuple[str, ...]
    toolsets: tuple[str, ...]
    model: str
    client: ClientCheck | None = None
    skill_pins: tuple[dict[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)


def check_composition(agent: Agent[Any, Any], kernel: KernelToolCapability, model_guard: ModelGuard) -> list[str]:
    """Every route around `kernel` in `agent`, in words (see the module docstring); `[]` is an agent runtime
    may run. `model_guard` is the kernel's innermost capability, holding the governed model."""
    
    problems = _order(agent, kernel, model_guard)
    problems += _agent(agent, model_guard)
    for cap in _capabilities(agent.root_capability):
        problems += _capability(cap, kernel_parts=(kernel, model_guard))
    for toolset in agent.toolsets:
        if not _guarded(toolset, kernel):
            problems.append(f"toolsets: {type(toolset).__name__} is not inside the kernel's own dispatch guard, outermost (G15)")
        for node in _toolsets(toolset):
            problems += _toolset(node)
    problems += [f"output: {problem}" for problem in _output(agent.output_type)]
    return problems


def capability_refusals(capabilities: Sequence[object]) -> list[str]:
    """What `check_composition` refuses in the capabilities a caller hands `build_engine`, before it builds,
    every refusal at once; and a function of the run context, which the SDK would make a dynamic capability."""
    problems = []
    for cap in capabilities:
        if not isinstance(cap, AbstractCapability):
            problems.append("capabilities: " + _DYNAMIC_INPUT.format(kind="capability"))
            continue
        for node in _capabilities(cap):
            problems += _capability(node, kernel_parts=())
    return problems


def toolset_refusals(toolsets: Sequence[object]) -> list[str]:
    """As `capability_refusals`, for the toolsets a caller hands `build_engine`."""
    problems = []
    for toolset in toolsets:
        if not isinstance(toolset, AbstractToolset):
            problems.append("toolsets: " + _DYNAMIC_INPUT.format(kind="toolset"))
            continue
        for node in _toolsets(toolset):
            problems += _toolset(node)
    return problems


def composition_report(
    agent: Agent[Any, Any], kernel: KernelToolCapability, *, client: ClientCheck | None = None,
    skill_pins: tuple[dict[str, str], ...] = (),
) -> CompositionReport:
    """The `CompositionReport` of `agent`, whose kernel capability is `kernel` (by identity)."""
    model = agent.model
    return CompositionReport(
        capabilities=tuple(KERNEL if cap is kernel else _path(cap) for cap in agent.root_capability.capabilities),
        toolsets=tuple(_label(toolset) for toolset in agent.toolsets if not _empty(toolset)),
        model=model if isinstance(model, str) else getattr(model, "model_name", repr(model)),
        client=client,
        skill_pins=skill_pins,
    )


# --------------------------------------------------------------------------------------------
# The rules
# --------------------------------------------------------------------------------------------


def _order(agent: Agent[Any, Any], kernel: KernelToolCapability, model_guard: ModelGuard) -> list[str]:
    
    top = list(agent.root_capability.capabilities)
    place = next((i for i, cap in enumerate(top) if cap is kernel), None)
    if place is None:
        problems = ["capabilities: the kernel capability is not a top-level capability: it is wrapped, nested or missing (G12)"]
    else:
        problems = [f"capabilities: {type(cap).__name__} sits outside the kernel capability (I1)" for cap in top[:place]]
    if not top or top[-1] is not model_guard:
        problems.append("capabilities: the model guard is not the innermost capability (G1, G12)")
    return problems


def _agent(agent: Agent[Any, Any], model_guard: ModelGuard) -> list[str]:
    """The agent's own settings: instrumentation off (G2), the model guard's model (G1), `end_strategy`."""
    problems = []
    if agent.instrument is None:
        problems.append("agent: agent.instrument is None, so Agent.instrument_all can turn instrumentation on (G2)")
    elif agent.instrument is not False:
        problems.append("agent: instrumentation is on: agent.instrument (G2)")
    if agent.model is not model_guard.model:
        problems.append("model: the agent's model is not the model guard's (G1)")
    if agent.end_strategy != "early":
        problems.append(
            f"agent: end_strategy is {agent.end_strategy!r}: only 'early' answers every call beside a final output"
        )
    return problems


def _capabilities(cap: AbstractCapability[Any]) -> Iterator[AbstractCapability[Any]]:
    
    # wrappers included; a plain `CombinedCapability` is only a container, a subclass is checked too.
    if isinstance(cap, CombinedCapability):
        if type(cap) is not CombinedCapability:
            yield cap
        for child in cap.capabilities:
            yield from _capabilities(child)
        return
    yield cap
    if isinstance(cap, WrapperCapability):
        yield from _capabilities(cap.wrapped)


def _capability(cap: AbstractCapability[Any], *, kernel_parts: Sequence[AbstractCapability[Any]]) -> list[str]:
    
    # refused (no registry read), a dynamic capability is named as one, and `for_run` is refused on the kernel's
    # own parts too, by class or on the instance (the 02.90 review: a `for_run` can return anything).
    name = type(cap).__name__
    if isinstance(cap, Hooks):
        return [f"capabilities: {name} is a Hooks capability: a function registered on it after this check runs unchecked (G13)"]
    problems = []
    if isinstance(cap, DynamicCapability):
        problems.append(f"capabilities: {name} is a dynamic capability: another one each run, out of this check's sight")
    if isinstance(cap, Instrumentation):
        problems.append("capabilities: instrumentation is on: an Instrumentation capability (G2)")
    if cap.defer_loading is True:
        problems.append(f"capabilities: {name} has defer_loading=True: a loader and ToolSearch would serve it (G8)")
    if _own(cap, "get_native_tools") and (native := cap.get_native_tools()) and not _inert_tool_search(cap, native):
        tools = ", ".join(type(tool).__name__ for tool in native)
        problems.append(f"capabilities: {name} registers provider-run tools: {tools} (G8)")
    kernel_part = any(cap is part for part in kernel_parts)
    drain = (type(cap).__module__, type(cap).__qualname__) == _DRAIN
    for hook, why in _KERNEL_ONLY.items():
        if (kernel_part and hook != _PER_RUN) or (drain and hook == "after_node_run"):
            continue
        # SDK ToolSearch is injected automatically; its built-in wrapper is inert
        # when deferred tools are refused. Subclasses/instance overrides are clients.
        if hook == "get_wrapper_toolset" and type(cap) is ToolSearch and hook not in getattr(cap, "__dict__", {}):
            continue
        if _own(cap, hook):
            problems.append(f"capabilities: {name} implements {hook}: {why}")
    return problems


def _own(cap: AbstractCapability[Any], method: str) -> bool:
    """Whether `cap` implements `method` itself, beyond its SDK base's delegation: by its class, or on the
    instance."""
    
    base: type[AbstractCapability[Any]] = AbstractCapability
    if isinstance(cap, WrapperCapability):
        base = WrapperCapability
    elif isinstance(cap, CombinedCapability):
        base = CombinedCapability
    return method in getattr(cap, "__dict__", {}) or getattr(type(cap), method) is not getattr(base, method)


def _inert_tool_search(cap: AbstractCapability[Any], native: Sequence[Any]) -> bool:
    """The auto-injected `ToolSearch` registers an optional native tool, dropped when no tool is deferred
    (`models/__init__.py:436-457`), and nothing may be (G8)."""
    return type(cap) is ToolSearch and all(getattr(tool, "optional", False) is True for tool in native)


def _guarded(toolset: AbstractToolset[Any], kernel: KernelToolCapability) -> bool:
    """G15: the kernel's own per-toolset guard outermost (its ledger, not the run-level guard), or the SDK's own
    function toolset (`Agent(tools=...)`, `@agent.tool`), which compose leaves empty."""
    if isinstance(toolset, GuardToolset):
        return toolset.ledger is kernel.ledger and not toolset.run_level
    return _empty(toolset)


def _empty(toolset: AbstractToolset[Any]) -> bool:
    return isinstance(toolset, FunctionToolset) and not toolset.tools


def _toolsets(toolset: AbstractToolset[Any]) -> Iterator[AbstractToolset[Any]]:
    
    yield toolset
    if isinstance(toolset, WrapperToolset):
        yield from _toolsets(toolset.wrapped)
    elif isinstance(toolset, CombinedToolset):
        for child in toolset.toolsets:
            yield from _toolsets(child)


def _toolset(toolset: AbstractToolset[Any]) -> list[str]:
    
    # one that implements `for_run` or `for_run_step` (no private class name).
    name = type(toolset).__name__
    problems = []
    if _per_run(toolset):
        problems.append(f"{name} builds its tools for each run, so this check cannot see them (a dynamic toolset)")
    if isinstance(toolset, ApprovalRequiredToolset):
        problems.append(f"{name} asks for the SDK's approval, not the kernel's (G4)")
    if isinstance(toolset, DeferredLoadingToolset):
        problems.append(f"{name} hides its tools for ToolSearch (G8)")
    if isinstance(toolset, ExternalToolset):
        problems.append(
            f"{name} defers its calls before the kernel's hook, and the caller's results reach the model (G4)"
        )
    if isinstance(toolset, FunctionToolset):
        for tool_name, tool in toolset.tools.items():
            if tool.requires_approval:
                problems.append(
                    f"tool {tool_name} has requires_approval=True: the SDK defers it before the kernel's hook (G4)"
                )
            if tool.defer_loading:
                problems.append(f"tool {tool_name} has defer_loading=True: ToolSearch would serve it (G8)")
    if isinstance(toolset, MCPToolset) and toolset.tool_error_behavior != "error":
        problems.append(
            f"{name} turns a tool's error into a model retry: tool_error_behavior={toolset.tool_error_behavior!r} (G7)"
        )
    if isinstance(toolset, MCPServer):
        problems.append(
            f"{name} turns every tool error into a model retry: the deprecated MCPServer has no 'error' mode (G7)"
        )
    if isinstance(toolset, (MCPToolset, MCPServer)) and toolset.include_instructions:
        problems.append(
            f"{name} puts the server's instructions in the system prompt, with no hook: include_instructions=True (G7)"
        )
    if isinstance(toolset, (MCPToolset, MCPServer)) and toolset.process_tool_call is not None:
        problems.append(
            f"{name} has a process_tool_call, which runs inside the kernel's hook and guards: it can change the call"
            " unseen (G15)"
        )
    if getattr(toolset, "allow_sampling", False) is True:
        problems.append(f"{name} lets the MCP server sample a model: allow_sampling=True (G7)")
    if getattr(toolset, "sampling_model", None) is not None:
        problems.append(f"{name} lets the MCP server sample a model: sampling_model is set (G7)")
    return [f"toolsets: {problem}" for problem in problems]


def _per_run(toolset: AbstractToolset[Any]) -> bool:
    """Whether `toolset` implements `for_run` or `for_run_step` itself, by its class or on the instance, beyond
    the SDK's wrapper and combined toolsets, which hand back the same children."""
    base: type[AbstractToolset[Any]] = AbstractToolset
    if isinstance(toolset, WrapperToolset):
        base = WrapperToolset
    elif isinstance(toolset, CombinedToolset):
        base = CombinedToolset
    own = getattr(toolset, "__dict__", {})
    return any(
        method in own or getattr(type(toolset), method) is not getattr(base, method)
        for method in ("for_run", "for_run_step")
    )


def _output(spec: Any) -> list[str]:
    """Output functions and `TextOutput` in an output spec, read as `_output.py:1559-1586` does (G5)."""
    
    if isinstance(spec, Sequence) and not isinstance(spec, str):
        return [problem for item in spec for problem in _output(item)]
    if args := _union_args(spec):
        return [problem for item in args for problem in _output(item)]
    if isinstance(spec, ToolOutput):
        return _output(spec.output)
    if isinstance(spec, (NativeOutput, PromptedOutput)):
        return _output(spec.outputs)
    if isinstance(spec, TextOutput):
        function = getattr(spec.output_function, "__qualname__", repr(spec.output_function))
        return [f"TextOutput runs {function} on the model's text, with no tool hook (G5)"]
    if inspect.isfunction(spec) or inspect.ismethod(spec):
        return [f"output function {spec.__qualname__} runs with no tool hook (G5)"]
    return []


def _union_args(spec: Any) -> tuple[Any, ...]:
    origin = typing.get_origin(spec)
    if origin is typing.Union or origin is types.UnionType:
        return typing.get_args(spec)
    return ()


# --------------------------------------------------------------------------------------------
# The report's labels
# --------------------------------------------------------------------------------------------


def _path(obj: object) -> str:
    return f"{type(obj).__module__}.{type(obj).__qualname__}"


def _label(toolset: AbstractToolset[Any]) -> str:
    """`GuardToolset(FunctionToolset[a, b])`: a toolset's wrappers around it, and a function toolset's tools."""
    name = type(toolset).__name__
    if isinstance(toolset, WrapperToolset):
        return f"{name}({_label(toolset.wrapped)})"
    if isinstance(toolset, CombinedToolset):
        return f"{name}({', '.join(_label(child) for child in toolset.toolsets)})"
    if isinstance(toolset, FunctionToolset):
        return f"{name}[{', '.join(sorted(toolset.tools))}]"
    return name
