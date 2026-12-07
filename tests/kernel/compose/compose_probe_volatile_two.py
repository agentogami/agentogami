"""A second client module with a volatile function of its own (02.02 part b): listed beside
`compose_probe_volatile`, the composition has two, which compose refuses. Compose imports it by its import path."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool, volatile


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.layer7_two", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def layer7_two_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads nothing."""
    return ToolOutcome.success(receipt=None, model_result="nothing to read")


@volatile
async def other_layer7(identity: Any, messages: Any) -> str:
    return "Layer 7 from a second function."
