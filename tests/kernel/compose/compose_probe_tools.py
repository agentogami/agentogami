"""A tool module for the compose tests (T02.90): `probe.deps` records the `ToolContext.deps` its body
receives, so a test sees that a native tool gets the client's deps and never the kernel's `RunDeps`.
Compose imports it by its import path, as it imports a client's `tools.modules` entries."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

SEEN: list[Any] = []
"""Each `ctx.deps` the body received, in order. A test clears it first."""


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.deps", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def deps_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reports the deps it was given."""
    SEEN.append(ctx.deps)
    return ToolOutcome.success(receipt=None, model_result=f"deps: {type(ctx.deps).__name__}")
