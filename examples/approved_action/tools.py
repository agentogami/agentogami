"""The client write tool of examples/approved_action (work item 01.19).

Adapted from the design, section 12.2 "A client write tool", docs/refactor/design/FINAL_DESIGN_merged.md
L1229-1255, with its omitted Literal/BaseModel imports. /03.14 uses the existing public
LookupFound/LookupAbsent constructors, preserving Lookup as the discriminated union annotation.
T02.72 imports this file and checks its spec and every API attribute; the actual lookup runs
on a fake service. The write tool runs in 03.29. T01.19 checks each name taken from agentogami.api.

The tool receives an `AuthorizedAction`, never raw model arguments (design L1258). `ALWAYS` means every call is
asked about; the approval rule for `workorders.create` is in agent.yaml (policy.approvals).

OPEN (02.40 bootstrap wires the client's services): the code reads `ctx.deps.acme` (L1239, L1253), the client's own service object. The design shows that
deps carry "the client services" (section 7.1 L558) but not how a client registers one, so this folder ships no
`acme` service. 03.29 runs the example against a fake from `agentogami.testing`.
"""

from typing import Literal

from pydantic import BaseModel

from agentogami.api import (tool, ToolSpec, EffectClass, ALWAYS, AuthorizedAction,
                          ToolContext, ToolOutcome, Lookup, LookupFound, LookupAbsent)

class CreateWorkOrder(BaseModel):
    asset_id: str
    summary: str
    priority: Literal["low", "normal", "high"]

async def find_work_order_by_ref(ref: str, ctx: ToolContext) -> Lookup:
    wo = await ctx.deps.acme.find_work_orders(external_ref=ref)
    # "absent" is authoritative here because Acme enforces a unique external_ref
    return LookupFound(receipt={"id": wo.id}) if wo else LookupAbsent()

@tool(ToolSpec(
    name="workorders.create", version="1", input_model=CreateWorkOrder,
    effect=EffectClass.WRITE_RECONCILABLE, scopes=frozenset({"workorders.write"}),
    approval=ALWAYS,
    resolve_resource=lambda a, ctx: f"acme:asset:{a.asset_id}",
    describe=lambda a: f"Create a {a.priority} work order for asset {a.asset_id}: {a.summary}",
    lookup_outcome=find_work_order_by_ref,
))
async def create_work_order(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = CreateWorkOrder.model_validate(action.prepared.args)     # only what was authorized
    wo = await ctx.deps.acme.create_work_order(**args.model_dump(),
                                               external_ref=action.idempotency_key)
    return ToolOutcome.success(receipt={"id": wo.id}, model_result=f"Created work order {wo.id}")
