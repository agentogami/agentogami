"""The native tools of the A2 runs (work item 02.76; `census_a2_harness.py`): `lookup_order`, a free READ, and
`unknown_effect`, a tool nobody classified (EffectClass.UNKNOWN), which `act` admits at assembly and
which asks on every call. Compose imports this module by its import path.

Each body tells the run's tool census it ran, with the `AuthorizedAction` dispatch handed it, whose call key is
the kernel run's (`ToolCensus.ran`). The census is the client deps' (`census_a2_harness.CensusDeps`).
"""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import ALWAYS, NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

LOOKUP = "lookup_order"
UNKNOWN = "unknown_effect"


class OrderQuery(BaseModel):
    order_id: str


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name=LOOKUP, version="1", input_model=OrderQuery,
    effect=EffectClass.READ, scopes=frozenset({"tools.read"}), approval=NEVER,
))
async def lookup_order(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Looks up an order by its ID."""
    ctx.deps.census.ran(LOOKUP, action)
    return ToolOutcome.success(receipt=None, model_result=f"order {action.prepared.args['order_id']}: shipped")


@tool(ToolSpec(
    name=UNKNOWN, version="1", input_model=NoArgs,
    effect=EffectClass.UNKNOWN, scopes=frozenset({"tools.write"}), approval=ALWAYS,
    # A tool that may change something names what it touches, else preparation refuses it before policy asks (the legacy
    # adapter supplied `legacy:unclassified` for its tools; 05.74 retired the adapter, so the native tool declares its own).
    resolve_resource=lambda args, context: "census:unclassified",
))
async def unknown_effect(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Does something nobody classified."""
    ctx.deps.census.ran(UNKNOWN, action)
    return ToolOutcome.success(receipt=None, model_result="done")
