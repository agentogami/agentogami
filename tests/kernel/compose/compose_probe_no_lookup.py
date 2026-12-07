"""A tool module for the validate tests (T02.91): `probe.no_lookup` is a WRITE_RECONCILABLE tool with its
resource key and no `lookup_outcome`, so a lost response could never be reconciled
(`reconcilable-lookup`, in every profile). Compose imports it by its import path."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.no_lookup", version="1", input_model=NoArgs,
    effect=EffectClass.WRITE_RECONCILABLE, scopes=frozenset({"probe.write"}), approval=ALWAYS,
    resolve_resource=lambda args, ctx: "probe:thing",
))
async def no_lookup_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Would write, with no way to find out whether it did."""
    return ToolOutcome.success(receipt={"ref": "probe-1"}, model_result="written")
