"""A tool module for the argument-repair run: one READ tool whose argument is a list, which records the arguments its
action was prepared with (the ones digested and executed)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

PREPARED: list[tuple[dict, str]] = []
"""(the prepared arguments, their digest) of each call that ran. A test clears it first."""


class Shops(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shops: list[str]


@tool(ToolSpec(
    name="shop_figures", version="1", input_model=Shops,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def shop_figures(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads the figures of the shops named."""
    PREPARED.append((dict(action.prepared.args), action.prepared.digest))
    return ToolOutcome.success(receipt=None, model_result="figures of " + ", ".join(action.prepared.args["shops"]))
