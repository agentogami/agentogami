"""Dispatch's tool registry (work item 02.70; spec 02 dispatch-policy §4, `ToolRegistry`; design §5
L387–401: every tool from any source has a `ToolSpec`, else it is denied).

Adapted from hermes-agent@0a374d167 tools/registry.py:ToolRegistry (L427; `register` L666,
`get_entry` L499):
- registration takes a `ToolSpec` and the tool's function, and checks both when it is made, not at
  call time (as `register` checks the schema, L678–685);
- a duplicate name raises, as agentogami's `tools.py:ToolRegistry.register` does today. Hermes logs and
  keeps the first entry when another toolset would shadow it (L722–730) and lets the same toolset
  register again (an MCP refresh): here there is no toolset, and a silent overwrite is a bug;
- `resolve(name)` is `get_entry` without scopes: the exact name, or None, which dispatch denies
  (`dispatch`, L897–899). No case-fold repair as the legacy `get` makes: a near miss is unknown.
Left out: toolsets, aliases, plugin overrides, scopes, the generation counter and the lock (one
event loop owns the registry).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai.tools import Tool

from agentogami.contracts import ToolSpec


@dataclass(frozen=True)
class _Entry:
    spec: ToolSpec
    fn: Callable[..., Any]
    sequential: bool = False
    history_ack: bool = False


class ToolRegistry:
    """The tools dispatch knows: a `ToolSpec` and the tool's function, by name."""

    def __init__(self) -> None:
        self._tools: dict[str, _Entry] = {}

    def register(self, spec: ToolSpec, fn: Callable[..., Any]) -> None:
        """Registers `fn` under `spec.name`. Raises `TypeError` for anything but a `ToolSpec` and a
        callable, and `ValueError` for a name already registered."""
        if not isinstance(spec, ToolSpec):
            raise TypeError(f"a tool is registered with a ToolSpec, not {type(spec).__name__}")
        if not callable(fn):
            raise TypeError(f"tool {spec.name!r}: its function must be callable, not {type(fn).__name__}")
        if spec.name in self._tools:
            raise ValueError(f"duplicate tool name: {spec.name!r}")
        # Adapter intent is captured once, before SDK preparation/hooks. Neither
        # mutable ToolDefinition metadata nor later function attributes own it.
        sequential, history_ack = getattr(fn, "_agentogami_history_authority", (False, False))
        self._tools[spec.name] = _Entry(spec, fn, sequential is True, history_ack is True and sequential is True)

    def _register_sdk(self, spec: ToolSpec, tool: Tool[Any]) -> None:
        """Freeze original SDK scheduling alongside the adapter's producer intent."""
        self.register(spec, tool.function)
        entry = self._tools[spec.name]
        self._tools[spec.name] = replace(entry, sequential=self._original_order(tool))

    @staticmethod
    def _original_order(tool: Tool[Any]) -> bool:
        """Original SDK scheduling plus the adapter intent captured by register."""
        return tool.sequential is True or getattr(tool.function, "_agentogami_history_authority", (False, False))[0] is True

    def _requires_order(self, name: str) -> bool:
        entry = self._tools.get(name)
        return entry is not None and entry.sequential

    def _ordered_function_matches(self, name: str, fn: Callable[..., Any]) -> bool:
        entry = self._tools.get(name)
        return entry is not None and entry.fn is fn

    def _acknowledges_history(self, name: str) -> bool:
        entry = self._tools.get(name)
        return entry is not None and entry.history_ack

    def resolve(self, name: str) -> ToolSpec | None:
        """The tool's `ToolSpec`, or None when no tool has that exact name."""
        entry = self._tools.get(name)
        return entry.spec if entry is not None else None

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """The complete declared surface, in stable order (compose's host authority map, 04.03)."""
        return tuple(self._tools[name].spec for name in sorted(self._tools))
