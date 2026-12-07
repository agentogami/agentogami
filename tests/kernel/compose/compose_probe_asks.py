"""A tool module for the validate tests (T02.91): `probe.asks` is a READ tool whose own rule is to ask on
every call (`ALWAYS`). `assist` admits no approval, so every call would be denied
(`approval-under-assist`); under `act` it passes. Compose imports it by its import path."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.asks", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=ALWAYS,
))
async def asks_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads, after asking."""
    return ToolOutcome.success(receipt=None, model_result="read")
