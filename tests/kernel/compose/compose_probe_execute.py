"""A tool module for the validate tests (T02.91): `probe.execute` has effect EXECUTE, which `validate`
refuses in every profile and environment until a backend isolates it (specs 03 and 04). Compose imports it
by its import path, as it imports a client's `tools.modules` entries."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.execute", version="1", input_model=NoArgs,
    effect=EffectClass.EXECUTE, scopes=frozenset({"probe.run"}), approval=NEVER,
))
async def execute_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Would run code."""
    return ToolOutcome.success(receipt=None, model_result="ran")
