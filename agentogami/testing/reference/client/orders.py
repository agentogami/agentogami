"""The reference composition's one READ tool, `lookup_order(order_id)` (work item 02.01; spec 02 README row 02.01;
design section 5 L379-401, section 12.2 L1227-1258).

Written as a client writes a tool (examples/assist_minimal/tools.py is the shape): every agentogami name from
`agentogami.api`, the `@tool(ToolSpec(...))` form, and a body that reads only the action dispatch authorized
(design L1258). A READ needs no resource key, lookup or approval (L394, L397).

`ORDER_DESK` is the one hook the reference kernel's harness uses: when a desk is set in the run's context
(`contextvars`: a task the worker starts inherits it), the body hands it the authorized action before it answers,
and the desk records the read's effect (and, in a worker the harness kills, parks first; see
`agentogami.testing.reference.harness`). With no desk the tool just answers.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Protocol

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

LOOKUP = "lookup_order"


class OrderDesk(Protocol):
    """What the body tells, when one is set: the read it is about to answer, as dispatch authorized it."""

    def lookup(self, action: AuthorizedAction) -> None: ...


ORDER_DESK: ContextVar[OrderDesk | None] = ContextVar("agentogami_reference_order_desk", default=None)


class OrderQuery(BaseModel):
    order_id: str


@tool(ToolSpec(
    name=LOOKUP, version="1", input_model=OrderQuery,
    effect=EffectClass.READ, scopes=frozenset({"orders.read"}), approval=NEVER,
))
async def look_up_order(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Looks up an order by its ID."""
    query = OrderQuery.model_validate(action.prepared.args)  # only what was authorized
    desk = ORDER_DESK.get()
    if desk is not None:
        desk.lookup(action)
    return ToolOutcome.success(receipt=None, model_result=f"order {query.order_id}: shipped")
