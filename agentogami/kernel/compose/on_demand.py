"""Tools on demand. A pinned skill may hold some of the agent's tools back (`tools:` in its
front matter, `capabilities/skills/loader.py:tool_gates`); such a tool is offered only once the conversation opened that skill,
from the step after the `invoke_skill` result.

The hold is on the request alone. `ToolExposure` (`kernel/context/tools.py`) leaves a closed tool's definition out of
each request; the run's toolsets stay whole, as that module's docstring requires of every filter, so a call the model makes
anyway still reaches dispatch, which refuses it in words that name the skill to open, counts the denial (`tool.denied`) and
runs nothing (`dispatch/capability.py`). 's first form wrapped every toolset in a per-step `FilteredToolset`: a call to a
held tool was then the SDK's unknown-name retry, which no dispatch record counts, and the wrapper hid the function toolsets from
the harnesses that observe tool bodies. Both read `HeldTools`, built once per composition from the gates.

The opened set is read from the run's messages (`RunContext.messages`: the stored conversation, never the compacted wire copy,
so an opened skill stays open after a compaction, in every later turn and after a resume of the same conversation). A run that
is offered no `invoke_skill` (the brain's Home) holds nothing back: it could never open the family; nor does a delegated child
run, whose work its parent chose (the brain's research child calls the research reads first). PydanticAI's
`defer_loading` stays forbidden (G8). The list changes at most once per skill per conversation (one prompt-cache rewrite each).

Pattern from Claude Code's deferred tools found through ToolSearch and hermes-agent@0a374d16
agent/prompt_builder.py:_render_skills_index (an index line always, the body on demand); the mechanism is ours.
"""
from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart

_LOAD = "invoke_skill"


def _name(call: ToolCallPart) -> object:
    try:
        return call.args_as_dict().get("name")
    except (ValueError, TypeError, AttributeError):
        return None


def opened_skills(messages: Sequence[Any]) -> frozenset[str]:
    """The skills an `invoke_skill` call opened in `messages`: a call with its result, where the result is the skill's text (a
    call the run skipped, `{"error": ...}`, or one with no result yet opens nothing)."""
    calls: dict[str, ToolCallPart] = {}
    opened: set[str] = set()
    for message in messages:
        for part in getattr(message, "parts", ()):
            if isinstance(part, ToolCallPart) and part.tool_name == _LOAD and isinstance(message, ModelResponse):
                calls[part.tool_call_id] = part
            elif (isinstance(part, ToolReturnPart) and part.tool_name == _LOAD and part.tool_call_id in calls
                  and isinstance(part.content, str) and not _is_error(part.content)):
                name = _name(calls[part.tool_call_id])
                if isinstance(name, str):
                    opened.add(name)
    return frozenset(opened)


def _is_error(content: str) -> bool:
    if not content.startswith("{"):
        return False
    try:
        return "error" in json.loads(content)
    except (ValueError, TypeError):
        return False


def offered(gates: Mapping[str, frozenset[str]], opened: frozenset[str], tool: str) -> bool:
    """Whether `tool` is offered: it is held back by no skill, or by one of the `opened` skills."""
    owners = gates.get(tool)
    return owners is None or bool(owners & opened)


class HeldTools:
    """The tools the agent's skills hold back (`gates`: each tool and the skills whose opening offers it), read per step."""

    def __init__(self, gates: Mapping[str, frozenset[str]]) -> None:
        self.gates = dict(gates)
        self._seen: list[Any] = [None, -1, frozenset()]   # the last history read and its opened set: one scan per step

    def _opened(self, messages: Sequence[Any]) -> frozenset[str]:
        if self._seen[0] is not messages or self._seen[1] != len(messages):
            self._seen[:] = [messages, len(messages), opened_skills(messages)]
        return self._seen[2]

    def closed(self, messages: Sequence[Any], allowed: Collection[str], *, child: bool = False) -> frozenset[str]:
        """The held tools not yet offered in the step `messages` lead to; none when the run may not call `invoke_skill`, and none
        in a delegated `child` run, whose work its parent chose and which has no conversation of its own to open a family in."""
        if not self.gates or child or _LOAD not in allowed:
            return frozenset()
        opened = self._opened(messages)
        return frozenset(tool for tool in self.gates if not offered(self.gates, opened, tool))

    def refusal(self, tool: str, messages: Sequence[Any], allowed: Collection[str], *, child: bool = False) -> str | None:
        """Dispatch's answer to a call of a tool not yet offered, naming the skills that open it; None for an offered tool."""
        if tool not in self.closed(messages, allowed, child=child):
            return None
        skills = " or ".join(f'"{name}"' for name in sorted(self.gates[tool]))
        return (f"{tool} is not offered yet: its tool family opens with a skill. Call invoke_skill with the name {skills} first; "
                f"{tool} is offered from your next step, for the rest of the conversation.")
