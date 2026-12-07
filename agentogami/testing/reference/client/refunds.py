"""03.07 B1's single write tool; the destination journals every actual invocation."""

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool
from .orders import ORDER_DESK, OrderQuery


@tool(ToolSpec(
    name="refund_order", version="1", input_model=OrderQuery,
    effect=EffectClass.WRITE_UNSAFE, scopes=frozenset({"orders.write"}), approval=ALWAYS,
    resolve_resource=lambda args, context: "order:" + args.order_id,
))
async def refund_order(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Refund the specified order."""
    desk = ORDER_DESK.get()
    assert desk is not None
    await desk.refund(action)
    return ToolOutcome.success(receipt={"order_id": action.prepared.args["order_id"]}, model_result="refunded")
