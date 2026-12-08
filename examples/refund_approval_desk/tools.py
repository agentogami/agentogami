"""Read + hash-bound human-approved refund tools for examples/refund_approval_desk."""

from pydantic import BaseModel, Field
from agentogami.api import (
    ALWAYS,
    NEVER,
    AuthorizedAction,
    EffectClass,
    Lookup,
    LookupAbsent,
    LookupFound,
    ToolContext,
    ToolOutcome,
    ToolSpec,
    tool,
)


class LookupOrder(BaseModel):
    order_id: str = Field(min_length=3, max_length=64)


class IssueRefund(BaseModel):
    order_id: str = Field(min_length=3, max_length=64)
    amount_usd: float = Field(gt=0, le=500.0)
    reason: str = Field(min_length=3, max_length=300)


async def find_refund_by_idempotency_key(ref: str, ctx: ToolContext) -> Lookup:
    found = await ctx.deps.orders.find_refund(idempotency_key=ref)
    return LookupFound(receipt={"refund_id": found.id}) if found else LookupAbsent()


@tool(ToolSpec(
    name="orders.lookup",
    version="1",
    input_model=LookupOrder,
    effect=EffectClass.READ,
    scopes=frozenset({"orders.read"}),
    approval=NEVER,
))
async def lookup_order(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = LookupOrder.model_validate(action.prepared.args)
    order = await ctx.deps.orders.get_order(args.order_id)
    return ToolOutcome.success(
        receipt=None,
        model_result=f"Order {order.id}: status={order.status}, paid=${order.paid_usd:.2f}",
    )


@tool(ToolSpec(
    name="orders.issue_refund",
    version="1",
    input_model=IssueRefund,
    effect=EffectClass.WRITE_RECONCILABLE,
    scopes=frozenset({"orders.refund"}),
    approval=ALWAYS,
    resolve_resource=lambda a, ctx: f"orders:order:{a.order_id}",
    describe=lambda a: f"Issue ${a.amount_usd:.2f} refund for order {a.order_id} ({a.reason})",
    lookup_outcome=find_refund_by_idempotency_key,
))
async def issue_refund(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = IssueRefund.model_validate(action.prepared.args)
    refund = await ctx.deps.orders.create_refund(
        order_id=args.order_id,
        amount_usd=args.amount_usd,
        reason=args.reason,
        idempotency_key=action.idempotency_key,
    )
    return ToolOutcome.success(
        receipt={"refund_id": refund.id},
        model_result=f"Issued refund {refund.id} (${args.amount_usd:.2f}) for order {args.order_id}.",
    )
