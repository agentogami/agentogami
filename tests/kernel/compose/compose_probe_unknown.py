"""A tool module for the validate tests (T02.91): `probe.unknown` declares the effect class UNKNOWN, an
unclassified tool. It asks on every call, which `assist` cannot admit
(`unclassified-under-assist`); under `act` it passes. Compose imports it by its import path."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.unknown", version="1", input_model=NoArgs,
    effect=EffectClass.UNKNOWN, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def unknown_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Does something nobody classified."""
    return ToolOutcome.success(receipt=None, model_result="done")
