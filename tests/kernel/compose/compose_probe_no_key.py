"""A tool module for the validate tests (T02.91): `probe.no_key` is a WRITE_UNSAFE tool with no
`resolve_resource`, so two writes to one destination could not be told apart or serialized
(`write-resource-key`, in every profile). Compose imports it by its import path."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.no_key", version="1", input_model=NoArgs,
    effect=EffectClass.WRITE_UNSAFE, scopes=frozenset({"probe.write"}), approval=ALWAYS,
))
async def no_key_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Would write, to a destination it does not name."""
    return ToolOutcome.success(receipt={"ref": "probe-1"}, model_result="written")
