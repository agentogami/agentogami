"""(owner, approved 2026-11-29): `update_checklist`, the designer's optional checklist, which the client sees live in the conversation.

"Give the brain an optional checklist tool, like Claude Code's to-do list. The brain decides when to use it (never for simple asks), and
Studio shows it live in the agent's conversation. No required steps, no new rules." Offered in p13 and p14 (and p13l's core); no prompt
sentence names it: its description is the only text, and nothing refuses, gates or orders anything by it.

The list's whole state is the call: each call carries the full list and replaces the one shown before. The kernel stores the call in the
conversation's history at the frontier, before the tool runs, so the saved design transcript (`hosts/workspace_transcripts.py`) shows the
latest list while the call runs and after a reload, with no table, file or writer of its own (design section 8.1). It is the designer's
working note, never machine truth (AGENTS.md invariant 2): a READ that writes nothing, so no item can set a gate or stand as evidence that
anything was built, tested, approved or put live; Studio labels it as the designer's plan.
"""
from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool

__all__ = ["DESCRIPTION", "MAX_ITEMS", "MAX_TEXT", "NEVER", "UpdateChecklistArgs", "shown_items", "shown_text", "update_checklist"]

# OBSERVED: hermes-agent@0a374d167 tools/todo_tool.py:13-14 (MAX_TODO_ITEMS, MAX_TODO_CONTENT_CHARS), the bounds the tasks capability's
# todo list already uses (agentogami/capabilities/tasks/todo_state.py). Bounds, not targets: a list longer or a line longer is refused.
MAX_ITEMS = 256
MAX_TEXT = 4000

DESCRIPTION = (
    "An optional checklist the client sees live in the conversation while you work through a long job (reading many files, writing "
    "a tool, trying the agent); a simple ask needs none. Each call sends the whole list and replaces the one shown: mark items "
    "pending, in_progress or done as the work moves. It is your plan, not a record: it marks nothing as built, tested or approved.")


class ChecklistItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT)] = Field(
        description="One step, in the language you speak with the client.")
    status: Literal["pending", "in_progress", "done"]


class UpdateChecklistArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    items: list[ChecklistItem] = Field(max_length=MAX_ITEMS, description="The whole list, in order; [] clears it.")


def shown_text(items: list[dict]) -> str:
    """The tool's answer for `items`: what the model reads, and what the transcript compares a stored answer with."""
    if not items:
        return "Checklist cleared."
    done = sum(1 for item in items if item["status"] == "done")
    return f"Checklist shown to the client: {done} of {len(items)} done."


def shown_items(args: object, output: str | None) -> list[dict] | None:
    """The list a stored call shows: its validated items, or None. `output` is the call's stored answer, None while it runs; an answer
    that is not this tool's own text for these items (a refusal, a guard's note) shows nothing."""
    try:
        value = json.loads(args) if isinstance(args, str) else args
        items = [item.model_dump() for item in UpdateChecklistArgs.model_validate(value).items]
    except (ValueError, TypeError, ValidationError):
        return None
    return items if output is None or output == shown_text(items) else None


# Ported from codex@a956835 codex-rs/core/src/tools/handlers/plan.rs:PlanHandler::handle_call (Apache-2.0), with changes: the plan is
# the call's own arguments, parsed and answered with a short fixed text, and nothing else is kept; Codex sends the arguments to its
# client as a PlanUpdate event, here the stored call is what the transcript reads back (no event, no store).
@tool(ToolSpec(name="update_checklist", version="1", input_model=UpdateChecklistArgs, scopes=("tools.read",),
    effect=EffectClass.READ, approval=NEVER))
async def update_checklist(action, ctx):
    items = UpdateChecklistArgs.model_validate(action.prepared.model_dump(mode="json")["args"]).model_dump()["items"]
    return ToolOutcome.success(model_result=shown_text(items))


update_checklist.fn.__doc__ = DESCRIPTION
