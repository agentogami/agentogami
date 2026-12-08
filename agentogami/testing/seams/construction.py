"""Construction and ordering: the composition check and the bypass scan (work item 01.17; spec 01
§5 row 01.17, §6 row 6, App. A.1–A.2; design §3.3, §4.1 rules 9–10, §6 I1, §7.2–7.4).

Compose is the only builder of kernel agents, and puts the kernel capability outermost (I1;
spec 02 items 02.90 and 02.93 port both helpers below). Until it exists, the seam tests use them:

- `check_composition(agent, kernel, model_guard=...)` reads an assembled `Agent` and lists, in
  words, every route around the kernel capability that the SDK leaves open at construction. An
  empty list is a composition compose may hand to runtime; any line refuses it.
- `scan_file` and `scan_tree`: an AST scan of the package for the SDK's other construction paths
  (G6), for a run that is given a model, tools, capabilities, a spec, an output type or instructions
  of its own (`run*`, `iter` and the `to_*` entry points, G5/G6), and for direct MCP tool calls. It
  covers `agentogami/` only, never `agentogami/testing/` or `tests/`.

What `check_composition` refuses (pydantic-ai 1.107.1; App. A.2):
- the kernel capability not first among the root's capabilities, by identity (G12; I1), so a
  `WrapperCapability` around it, which drops its ordering (`capabilities/wrapper.py:67–76`), or an
  auto-injected `ToolSearch` or `PendingMessageDrainCapability` placed outside it
  (`agent/__init__.py:443, 2924–2940`), is named; the model guard not last (G1);
- instrumentation (G2): `agent.instrument`, or `Agent.instrument_all` for an agent that sets
  none (`agent/__init__.py:925–936, 2529–2534`), an `InstrumentedModel` (`:1320–1324`) or an
  `Instrumentation` capability. With the kernel's `wraps=(AbstractCapability,)` the prepended
  capability lands inside the kernel (`:1381–1383`), so the check reads the settings rather than
  the order;
- a capability other than the kernel's (by identity: another instance of its type is not exempt),
  wrapped or not, a `CombinedCapability` subclass included, that implements, by class override or
  `Hooks` registration (`capabilities/hooks.py:802–841`):
  - a node hook (G13; `capabilities/abstract.py:467–537`), except the SDK's own auto-injected
    `PendingMessageDrainCapability.after_node_run`, which acts on `End` only
    (`capabilities/_pending_messages.py:108–160`);
  - `handle_deferred_tool_calls` (G3): an inline answer or denial reaches the history with no
    hook (`_agent_graph.py:1786–1846, 2003–2008`), and the kernel's pending approval would then
    list a call the history has answered, so its resume fails (`:397–405, 1683–1694`); an inline
    approval runs through the hook (T01.15) and is refused anyway, the smallest uniform rule;
  - `on_tool_execute_error` or `on_model_request_error` (G10): error hooks run innermost first and
    the first answer wins (`capabilities/combined.py:386–399, 517–536`), so an inner one answers
    for a failed call or request before the kernel does, for example by turning a tool's error
    into a retry (seam 5);
  - `wrap_run` or `on_run_error`: either can end the run with a result of its own
    (`capabilities/abstract.py:422–455`; `agent/__init__.py:1586–1690`). The kernel's `after_run`
    fails a run that recovers from a guard's refusal (G10), but not a `wrap_run` that never calls
    its handler, nor one that recovers from another error, and only the gateway retries or falls
    back (design §7.2 step 6);
  - `for_run`: a capability function or a `DynamicCapability` becomes another capability for each
    run, after this check (`capabilities/_dynamic.py:53–60`; `agent/__init__.py:1386`);
- a `requires_approval=True` tool or an `ApprovalRequiredToolset` (G4: the SDK's approval, not the
  kernel's; `tools.py:649`; `_agent_graph.py:1747–1786`; `toolsets/approval_required.py:16–32`);
- an `ExternalToolset`: its calls are deferred before the kernel's hook as G4's, and on resume the
  caller's result goes to the model as the tool's (`toolsets/external.py:16–47`;
  `_agent_graph.py:1683–1686, 1749–1776, 1786–1789`). The design defers `waiting_input` (§1 row
  13 and refinement (d)); the spec that designs it can admit the toolset;
- `defer_loading` on a tool, a `DeferredLoadingToolset` or a capability, and provider-run tools,
  except the auto-injected `ToolSearch`'s optional one, which is dropped when nothing is deferred
  (G8; §10.3; `capabilities/_tool_search.py:162–255`; `models/__init__.py:436–457`;
  `capabilities/abstract.py:185`);
- what an MCP toolset lets the server do outside the kernel (T01.16 owns the MCP seam):
  - sample a model (G7): `allow_sampling=True` or a `sampling_model` (`mcp.py:812, 831–832,
    2306`). A `sampling_handler` goes to the FastMCP client with no public getter
    (`mcp.py:2277–2285`), so the check cannot see it: spec 02's compose builds the `MCPToolset`
    itself;
  - turn a tool's error into a model retry (G7): `tool_error_behavior` other than `'error'`
    (`mcp.py:2038, 2137, 2299, 2513–2516`), or the deprecated `MCPServer`, which always does
    (`mcp.py:1063, 1071`);
  - put its instructions in the system prompt with no hook: `include_instructions=True`
    (`mcp.py:2424–2432` and `927`, through `toolsets/wrapper.py:50–58` to `_agent_graph.py:467`);
  - change the call after both guards checked it: a `process_tool_call`, which gets the call's
    tool, arguments and the server's `direct_call_tool` inside `call_tool` (`mcp.py:1098–1099,
    2542–2545`; as G15's redirect);
- a `DynamicToolset`, whose tools are built for each run, out of this check's sight;
- an output function or `TextOutput` (G5): only data types and `DeferredToolRequests`
  (`_output.py:366, 867, 1559–1586`);
- an `end_strategy` other than `'early'`: under `'early'` no tool runs beside a final output and
  every other call gets the SDK's "Tool not executed" answer (`_agent_graph.py:1666–1673,
  1749–1760`); under `'graceful'` or `'exhaustive'` a call the kernel defers beside a final output
  is dropped with no answer and no `DeferredToolRequests` (`:1786`).

The check reads what composition fixed. What changes later (a `Hooks` registration, a tool added
to a toolset, a `prepare_tools` hook that changes a tool's kind, `RunContext.enqueue`, G14) is
for runtime's run-start assertion and the census.

The scan's pattern is hermes-agent@0a374d167 scripts/check_config_yaml_writers.py (`_func_name`,
`scan_file`: parse each file, flag a call by its name and receiver, report `path:line: why`;
`main`: walk the trees) and tests/test_managed_runtime_resolution.py:_ResolutionSiteVisitor
(`visit_ImportFrom`: follow the names a module imports under an alias), adapted: no suppress
comment, and a file that does not parse fails closed instead of passing.
"""

from __future__ import annotations

import ast
import inspect
import types
import typing
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.capabilities import (
    AbstractCapability,
    CombinedCapability,
    Hooks,
    Instrumentation,
    ToolSearch,
    WrapperCapability,
)
from pydantic_ai.mcp import MCPServer, MCPToolset
from pydantic_ai.models import Model
from pydantic_ai.models.instrumented import InstrumentedModel
from pydantic_ai.models.wrapper import WrapperModel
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

# The hooks only the kernel capability may implement, and why.
_NODE = "only the kernel capability may replace a node or its result (G13)"
_RUN = "only the kernel capability may end a run with a result of its own"
_ERROR = "only the kernel capability may answer for a failed tool call or model request (G10)"
_KERNEL_ONLY: dict[str, str] = {
    "after_node_run": _NODE,
    "before_node_run": _NODE,
    "for_run": "it can become another capability for each run, after this check",
    "handle_deferred_tool_calls": "only the kernel capability may answer or deny a deferred call (G3)",
    "on_model_request_error": _ERROR,
    "on_node_run_error": _NODE,
    "on_run_error": _RUN,
    "on_tool_execute_error": _ERROR,
    "wrap_node_run": _NODE,
    "wrap_run": _RUN,
}
_UNREAD = object()


def check_composition(
    agent: Agent[Any, Any],
    kernel: AbstractCapability[Any],
    *,
    model_guard: AbstractCapability[Any] | None = None,
) -> list[str]:
    """Every route around `kernel` in the assembled `agent`, in words; `[]` is a composition compose
    may hand to runtime. `model_guard`, the kernel's innermost capability, when it has one."""
    problems = _order(agent, kernel, model_guard)
    problems += _instrumentation(agent)
    for cap in _capabilities(agent.root_capability):
        problems += _capability(cap, kernel_parts=(kernel, model_guard))
    for toolset in agent.toolsets:
        for node in _toolsets(toolset):
            problems += _toolset(node)
    problems += _output(agent.output_type)
    if agent.end_strategy != "early":
        problems.append(
            f"end_strategy is {agent.end_strategy!r}: only 'early' answers every call beside a final output"
        )
    return problems


def _order(
    agent: Agent[Any, Any], kernel: AbstractCapability[Any], model_guard: AbstractCapability[Any] | None
) -> list[str]:
    top = list(agent.root_capability.capabilities)
    place = next((i for i, cap in enumerate(top) if cap is kernel), None)
    if place is None:
        problems = ["the kernel capability is not a top-level capability: it is wrapped, nested or missing (G12)"]
    else:
        problems = [f"{type(cap).__name__} sits outside the kernel capability (I1)" for cap in top[:place]]
    if model_guard is not None and (not top or top[-1] is not model_guard):
        problems.append("the model guard is not the innermost capability (G1, G12)")
    return problems


def _instrumentation(agent: Agent[Any, Any]) -> list[str]:
    problems = []
    if agent.instrument:
        problems.append("instrumentation is on: agent.instrument (G2)")
    elif agent.instrument is None:
        # The agent's own setting wins; with none, `Agent.instrument_all()`'s class default applies
        # (`agent/__init__.py:239, 925–927, 2531`). A read of a private name: a rename fails closed.
        default = getattr(type(agent), "_instrument_default", _UNREAD)
        if default is _UNREAD:
            problems.append(
                "the default for every agent's instrumentation cannot be read, so Agent.instrument_all cannot be"
                " checked (G2)"
            )
        elif default:
            problems.append("instrumentation is on for every agent: Agent.instrument_all (G2)")
    model: object = agent.model
    while isinstance(model, Model):
        if isinstance(model, InstrumentedModel):
            problems.append("the model is an InstrumentedModel (G2)")
            break
        model = model.wrapped if isinstance(model, WrapperModel) else None
    return problems


def _capabilities(cap: AbstractCapability[Any]) -> Iterator[AbstractCapability[Any]]:
    """Every capability in the tree, wrappers included. A plain `CombinedCapability` is only a
    container; a subclass is checked too, as one the SDK did not splice into its parent (inside a
    wrapper: `capabilities/combined.py:55–61`) runs its own hooks."""
    if isinstance(cap, CombinedCapability):
        if type(cap) is not CombinedCapability:
            yield cap
        for child in cap.capabilities:
            yield from _capabilities(child)
        return
    yield cap
    if isinstance(cap, WrapperCapability):
        yield from _capabilities(cap.wrapped)


def _capability(cap: AbstractCapability[Any], *, kernel_parts: Sequence[AbstractCapability[Any] | None]) -> list[str]:
    name = type(cap).__name__
    problems = []
    if isinstance(cap, Instrumentation):
        problems.append("instrumentation is on: an Instrumentation capability (G2)")
    if cap.defer_loading is True:
        problems.append(f"{name} has defer_loading=True: a loader and ToolSearch would serve it (G8)")
    if _own(cap, "get_native_tools") and (native := cap.get_native_tools()) and not _inert_tool_search(cap, native):
        tools = ", ".join(type(tool).__name__ for tool in native)
        problems.append(f"{name} registers provider-run tools: {tools} (G8)")
    if any(cap is part for part in kernel_parts):
        return problems
    if isinstance(cap, Hooks):
        registry = getattr(cap, "_registry", None)  # `capabilities/hooks.py:744, 802–841`; a read
        if not isinstance(registry, dict):
            return [*problems, f"{name}: its registry cannot be read, so its hooks cannot be checked"]
        registered = {key for key, entries in registry.items() if entries}
    else:
        registered = set()
    drain = _is_sdk_type(cap, "capabilities._pending_messages", "PendingMessageDrainCapability")
    for hook, why in _KERNEL_ONLY.items():
        if hook == "after_node_run" and drain:
            continue
        if _own(cap, hook):
            problems.append(f"{name} implements {hook}: {why}")
        elif hook in registered:
            problems.append(f"{name} registers {hook}: {why}")
    return problems


def _own(cap: AbstractCapability[Any], method: str) -> bool:
    """Whether `cap`'s class implements `method` itself, beyond its SDK base's delegation."""
    base: type[AbstractCapability[Any]] = AbstractCapability
    if isinstance(cap, Hooks):
        base = Hooks
    elif isinstance(cap, WrapperCapability):
        base = WrapperCapability
    elif isinstance(cap, CombinedCapability):
        base = CombinedCapability
    return getattr(type(cap), method) is not getattr(base, method)


def _inert_tool_search(cap: AbstractCapability[Any], native: Sequence[Any]) -> bool:
    """The auto-injected `ToolSearch` registers an optional native tool, dropped when no tool is
    deferred (`models/__init__.py:436–457`), and nothing may be (G8)."""
    return type(cap) is ToolSearch and all(getattr(tool, "optional", False) is True for tool in native)


def _is_sdk_type(obj: object, module: str, name: str) -> bool:
    """Exactly the SDK's class `pydantic_ai.<module>.<name>` (its module is private: no import)."""
    return type(obj).__module__ == f"pydantic_ai.{module}" and type(obj).__qualname__ == name


def _toolsets(toolset: AbstractToolset[Any]) -> Iterator[AbstractToolset[Any]]:
    """Every toolset in the tree, wrappers included (`apply` visits only the leaves)."""
    yield toolset
    if isinstance(toolset, WrapperToolset):
        yield from _toolsets(toolset.wrapped)
    elif isinstance(toolset, CombinedToolset):
        for child in toolset.toolsets:
            yield from _toolsets(child)


def _toolset(toolset: AbstractToolset[Any]) -> list[str]:
    name = type(toolset).__name__
    problems = []
    if isinstance(toolset, ApprovalRequiredToolset):
        problems.append(f"{name} asks for the SDK's approval, not the kernel's (G4)")
    if isinstance(toolset, DeferredLoadingToolset):
        problems.append(f"{name} hides its tools for ToolSearch (G8)")
    if isinstance(toolset, ExternalToolset):
        problems.append(
            f"{name} defers its calls before the kernel's hook, and the caller's results reach the model (G4)"
        )
    if _is_sdk_type(toolset, "toolsets._dynamic", "DynamicToolset"):
        problems.append(f"{name} builds its tools for each run, so this check cannot see them")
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
    return problems


def _output(spec: Any) -> list[str]:
    """Output functions and `TextOutput` in an output spec, read as `_output.py:1559–1586` does."""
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
# The bypass scan (G6).
# --------------------------------------------------------------------------------------------

# Construction outside compose: `Agent.from_spec`, `Agent.from_file` (`agent/__init__.py:576, 780`),
# on `Agent` or `AgentSpec`, or a name imported from pydantic_ai under an alias.
_SPEC_LOADERS = frozenset({"from_spec", "from_file"})
_AGENT_NAMES = frozenset({"Agent", "AgentSpec"})
# Changes to a built agent: `override` (`:1780`), `set_mcp_sampling_model` (`:2753`, G7) and
# `instrument_all` (`:925`, G2); and `direct_call_tool`, which calls the MCP server's tool with no
# `RunContext`, hook or guard (`mcp.py:1028`, the deprecated `MCPServer`; `mcp.py:2481–2530`).
_REPLACES = "replaces what compose built"
_MUTATORS = {
    "direct_call_tool": "calls an MCP tool with no hook or guard",
    "instrument_all": _REPLACES,
    "override": _REPLACES,
    "set_mcp_sampling_model": _REPLACES,
}
# Run entry points (`agent/abstract.py:255, 452, 606, 917, 1082`; `agent/__init__.py:1054`) and the
# arguments that replace what compose built (`iter`'s signature; `builtin_tools` is the deprecated
# native-tools argument, G8; `output_type` reopens G5). `**` could carry any of them.
#
# The `to_*` methods (M-5) build a server or a chat loop that runs the agent, and take the run's
# arguments in their own call, so the same arguments are flagged:
# - `to_ag_ui` (`agent/abstract.py:1668`) takes `output_type`, `model` and `toolsets`
#   (`:1672, 1676, 1682`), which `AGUIApp` hands to every request's run
#   (`ui/ag_ui/app.py:163–178`): an output function there has no dispatch hook (G5);
# - `to_web` (`agent/__init__.py:2771`) takes `models` and `instructions` (`:2774, 2777`), which
#   `create_web_app` hands to every chat request's run as `model=` and `instructions=`
#   (`ui/_web/api.py:171–179`), and `builtin_tools` through `**_deprecated_kwargs` (`:2779`);
# - `to_a2a` (`agent/abstract.py:1790`, deprecated), `to_cli` (`:1851`) and `to_cli_sync` (`:1894`)
#   take only run inputs and server settings (`_a2a.py:155` and `_cli/__init__.py:396, 402` run the
#   agent with `message_history`, `deps`, `model_settings` and `usage_limits` only), so no argument
#   of theirs replaces anything today; they are listed so that a `**` splat is flagged, and so is
#   any replacing argument a later SDK adds.
# `models` and `instructions` join the arguments: `instructions=` also reaches `iter` and `run*`
# (`agent/abstract.py:311, 1384`) and adds to the system prompt what no spec holds. There is no
# other `to_*` method on `Agent` or `AbstractAgent` (`tests/seams/test_seam_6_construction.py`
# reads the SDK for them).
_RUN_METHODS = frozenset({
    "iter", "run", "run_sync", "run_stream", "run_stream_sync", "run_stream_events",
    "to_ag_ui", "to_a2a", "to_web", "to_cli", "to_cli_sync",
})
_RUN_ARGUMENTS = frozenset({
    "model", "models", "toolsets", "capabilities", "spec", "output_type", "builtin_tools", "instructions",
})


def _func_name(node: ast.AST) -> str | None:
    # Ported from hermes-agent@0a374d167 scripts/check_config_yaml_writers.py:_func_name
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def scan_file(path: Path, root: Path) -> list[str]:
    """`path:line: why` for each construction path in one file, relative to `root`."""
    # Adapted from hermes-agent@0a374d167 scripts/check_config_yaml_writers.py:scan_file
    src = path.read_text(encoding="utf-8-sig")
    rel = path.relative_to(root).as_posix()
    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError as error:
        return [f"{rel}:{error.lineno or 0}: cannot be parsed, so the scan cannot clear it"]
    agent_names = set(_AGENT_NAMES)
    for node in ast.walk(tree):
        # As hermes-agent@0a374d167 tests/test_managed_runtime_resolution.py:
        # _ResolutionSiteVisitor.visit_ImportFrom follows `from shutil import which as w`.
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "pydantic_ai":
            agent_names.update(alias.asname or alias.name for alias in node.names if alias.name in _AGENT_NAMES)
    problems: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        name = node.func.attr
        why = None
        if name in _SPEC_LOADERS and (receiver := _func_name(node.func.value)) in agent_names:
            why = f"{receiver}.{name}() builds an agent outside compose (G6)"
        elif name in _MUTATORS:
            why = f".{name}() {_MUTATORS[name]} (G6)"
        elif name in _RUN_METHODS:
            passed = [kw.arg or "**" for kw in node.keywords if kw.arg is None or kw.arg in _RUN_ARGUMENTS]
            if passed:
                why = f".{name}() passes {', '.join(passed)}: the run replaces what compose built (G6)"
        if why:
            problems.append((node.lineno, f"{rel}:{node.lineno}: {why}"))
    return [line for _, line in sorted(problems)]


def scan_tree(package: Path, *, exclude: Sequence[str] = ("testing",)) -> list[str]:
    """The scan over a package directory, without its `exclude` subpackages; paths are relative to
    the package's parent (`agentogami/...`)."""
    files = sorted(
        path
        for path in package.rglob("*.py")
        if path.relative_to(package).parts[0] not in exclude and "__pycache__" not in path.parts
    )
    return [problem for path in files for problem in scan_file(path, package.parent)]
