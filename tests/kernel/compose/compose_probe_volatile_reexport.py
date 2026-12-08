"""A client module that imports `compose_probe_volatile`'s volatile function (02.02 part b): listed beside that
module, the composition still has one function, the same one, taken once. Compose imports it by its import path."""

from __future__ import annotations

from compose_probe_volatile import layer7  # noqa: F401 - the same marker, seen in this module too
from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.layer7_reexport", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def layer7_reexport_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads nothing."""
    return ToolOutcome.success(receipt=None, model_result="nothing to read")
