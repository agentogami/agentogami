"""A client module for the volatile marker tests (02.02 part b): `probe.layer7`, a READ tool, and `layer7`, the
client's volatile function marked with `@volatile`, as a client writes them, from `agentogami.api` only. `SEEN` records
each call of `layer7`: the run's ID and how many messages it was given. Compose imports it by its import path."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool, volatile

SEEN: list[tuple[str, int]] = []
"""Each call of `layer7`, in order: (the run's ID, how many messages it was given). A test clears it first."""


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.layer7", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def layer7_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads nothing."""
    return ToolOutcome.success(receipt=None, model_result="nothing to read")


@volatile
async def layer7(identity: Any, messages: Any) -> str:
    SEEN.append((identity.run_id, len(messages)))
    return f"Layer 7 from the client: stage interview, after {len(messages)} messages."
