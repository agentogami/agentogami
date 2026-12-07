"""The client's tools: each `tools.modules` entry imported, and its tools collected
(design section 12.2 L1182-1183; dispatch-policy.md sections 4 and 8; work items 02.90, 02.02 part a).

A module is named by its import path, as an installed client package provides it (design L1155,
L1183). Its tools are the module's own attributes in definition order: each is the `ToolBinding` that
`@tool(ToolSpec(...))` made. (The legacy `@tool`, `ToolRegistry` and `BaseTool` forms, and 02.72's adapter that made
them `ToolSpec`s, were deleted in 05.74: a module that declares only those declares no tool.)

A tool a module imported from another listed module is the same tool, taken once. Refused with `SpecRejected`: a module
that does not import (its error is named by type only, as its text may quote the client's settings), a module with no
tool, two tools of one name, naming both modules, and a tool named as one of the kernel's own (`dispatch.spill.RESERVED_TOOL_NAMES`:
`read_artifact`, which compose adds itself to a composition that can spill, 04.37).

`gather_bindings` is the same walk without the raise: the tools of the modules that import, and one
problem per module or tool that does not. Compose's `validate` (02.91) reads it, so a module that fails to
import does not hide the rule refusals of the tools of the others.

`collect_volatile` (02.02 part b) walks the same modules for the client's volatile state: the one function a
module marked `@volatile` (`context/volatile.py`), which compose hands to the request tail (layer 7). A function a
module imported from another listed module is the same one, taken once. Refused with `SpecRejected`: a module that
does not import, two functions, and one beside the composer's own `volatile` (one of them would silently win).
`gather_volatile` is its walk without the raise, as `gather_bindings` is to `collect_bindings`: the function and the
problems (an import that fails, two functions). `validate` reads it too, so the spec's refusals show in `agentogami
check`; the last, a function beside the composer's own, is about how the composer was built, so only
`collect_volatile` (at `register` and `assemble`) judges it.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterable

from agentogami.contracts import SpecRejected, ToolBinding
from agentogami.kernel.context.volatile import VolatileBinding, VolatileState
from agentogami.kernel.dispatch.spill import RESERVED_TOOL_NAMES

__all__ = ["Binding", "collect_bindings", "collect_volatile", "gather_bindings", "gather_volatile"]


Binding = ToolBinding
"""A tool of the client's modules: the `ToolBinding` a native `@tool(ToolSpec(...))` made. It has its `spec`."""


def collect_bindings(modules: Iterable[str], *, _client_root=None) -> list[Binding]:
    """The tools of `modules`, in their order (see the module docstring)."""
    bindings, problems = gather_bindings(modules, _client_root=_client_root)
    if problems:
        raise SpecRejected({"refusals": [f"tools.modules: {problem}" for problem in problems]})
    return bindings


def _module_values(name, client_root):
    if name.startswith('agentogami_kept_'):
        from agentogami.kernel.compose.kept_queries import _read_query
        return {'query': _read_query(client_root, name)}
    if name.startswith('agentogami_conn_'):
        # W7a: a connector recipe's generated module, read inertly like a kept query (never imported)
        from agentogami.kernel.compose.kept_queries import _read_connector
        return {tool.spec.name: tool for tool in _read_connector(client_root, name)}
    if name.startswith('agentogami_mcp_'):
        # item C: an MCP server a client connected: data only, no tool (its tools are the spec's `mcp` allowlist)
        from agentogami.kernel.compose.kept_queries import _read_client_mcp
        _read_client_mcp(client_root, name)
        return {}
    if name.startswith('agentogami_tool_'):
        # W7b: a custom tool the engine tested, read inertly like a connector (never imported); the host runs its code
        from agentogami.kernel.compose.kept_queries import _read_custom_tool
        return {tool.spec.name: tool for tool in _read_custom_tool(client_root, name)}
    return vars(importlib.import_module(name))


def gather_bindings(modules: Iterable[str], *, _client_root=None) -> tuple[list[Binding], list[str]]:
    """The tools of the `modules` that import, in their order, and one problem per module or tool that is
    refused (see the module docstring). A problem names the module and the error's type, never its text."""
    # Pattern from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.register (L666; its checks
    # L678-685): a tool is refused when it is gathered, naming it, not when the model first calls it; and
    # L700-730: a tool that would shadow one of another toolset is rejected, the first kept. Ours refuses the
    # spec, naming both modules. tools/registry.py:discover_builtin_tools (L96-141) imports each tool module and
    # logs a failure with its text; ours refuses it, by the error's type only.
    bindings: list[Binding] = []
    owners: dict[str, str] = {}
    problems: list[str] = []
    for name in modules:
        try:
            values = _module_values(name, _client_root)
        except Exception as error:  # an import runs the client's code: any error is a refusal
            problems.append(f"{name} does not import ({type(error).__name__})")
            continue
        found: list[Binding] = [value for value in values.values() if isinstance(value, ToolBinding)]
        declares = bool(found)
        if not declares and not name.startswith('agentogami_mcp_'):
            problems.append(f"{name} declares no @tool(ToolSpec) tool")
        for binding in found:
            if any(binding is taken for taken in bindings):
                continue
            # Pattern from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.register (L666: a plugin's tool that
            # would shadow a built-in one is rejected, L700-704), with changes: the kernel's own tools are the
            # built-ins (`spill.RESERVED_TOOL_NAMES`, `read_artifact`, 04.37), and the refusal is compose's.
            if binding.spec.name in RESERVED_TOOL_NAMES:
                problems.append(f"{name} declares {binding.spec.name}, a name the kernel reserves for its own tool")
                continue
            owner = owners.get(binding.spec.name)
            if owner is not None:
                problems.append(f"{name} declares {binding.spec.name}, which {owner} declares too")
                continue
            owners[binding.spec.name] = name
            bindings.append(binding)
    return bindings, problems


def gather_volatile(modules: Iterable[str], *, _client_root=None) -> tuple[VolatileState | None, list[str]]:
    """The one `@volatile` function of the `modules`, or None, and one problem per module that does not import and
    one when two functions are marked (see the module docstring). Like `gather_bindings`, it does not raise: Compose's
    `validate` (02.91) reads it, so `agentogami check` tells what `register` refuses. With two functions it gives none."""
    # Pattern from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.register (L666): a second tool that would
    # shadow one of another toolset is rejected, while the same toolset registering it again is allowed (L708-728).
    # Changes: refused with `SpecRejected` when compose gathers it, where Hermes logs and keeps the first.
    found: list[tuple[str, VolatileBinding]] = []
    problems: list[str] = []
    for name in modules:
        try:
            values = _module_values(name, _client_root)
        except Exception as error:  # an import runs the client's code: any error is a refusal
            problems.append(f"{name} does not import ({type(error).__name__})")
            continue
        for value in values.values():
            if isinstance(value, VolatileBinding) and not any(value is taken for _, taken in found):
                found.append((name, value))
    if len(found) > 1:
        named = [f"{owner}.{_name_of(marked.fn)}" for owner, marked in found]
        problems.append(f"{' and '.join(named)} are @volatile functions: a composition takes one @volatile function")
        return None, problems
    return (found[0][1].fn if found else None), problems


def collect_volatile(modules: Iterable[str], *, given: VolatileState | None = None,
                     _client_root=None) -> VolatileState | None:
    """The client's volatile state: the one `@volatile` function of `modules`, else `given` (the composer's own
    `volatile`), else None (see the module docstring). A refusal names each function by its module and name.
    `gather_volatile`'s problems are the spec's. A function beside `given` is about how the composer was built, not
    about the spec, so `validate` never sees it: `register` and `assemble` refuse it here."""
    function, problems = gather_volatile(modules, _client_root=_client_root)
    if function is not None and given is not None:
        problems.append(
            f"{getattr(function, '__module__', '?')}.{_name_of(function)} is a @volatile function, and the composer "
            "was given its own volatile state: a composition takes one"
        )
    if problems:
        raise SpecRejected({"refusals": [f"tools.modules: {problem}" for problem in problems]})
    return given if function is None else function


def _name_of(function: VolatileState) -> str:
    return getattr(function, "__name__", type(function).__name__)
