"""04.87 ordinary governed tools; identity and transport are never input fields."""
import json

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.capabilities import AbstractCapability

from agentogami.contracts import ApprovalAlways, ApprovalNever, CapabilityParts, EffectClass, ToolBinding, ToolSpec
from agentogami.capabilities.woocommerce.fixture import WooLostResponseFixture


class Input(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class ProductArgs(Input):
    query: str = Field(min_length=1, max_length=256)  # NET-NEW: bounded business search, no transport inputs.


class EmptyArgs(Input):
    pass


class OrderArgs(Input):
    order_id: int = Field(ge=1)


class StatusArgs(OrderArgs):
    status: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")  # NET-NEW: bounded Woo status slug.


class CustomerPageArgs(Input):
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=100, ge=1, le=100)  # reference-connector-app list_customers bounds.


CUSTOMER_TOOLS = frozenset({"my_orders", "get_order", "get_customer", "update_order_status"})
# The customer-scoped READS are also offered to a widget visitor with no verified shop customer (not signed in),
# whose call is answered `sign_in_needed` before any request, the way an unsigned visitor's kept query is. The write is not.
SIGN_IN_TOOLS = frozenset({"my_orders", "get_order", "get_customer"})


class WooCustomerFilter(AbstractCapability):
    def __init__(self, host):
        self._host = host

    async def prepare_tools(self, ctx, tool_defs):
        identity = getattr(ctx.deps, "identity", None)
        customer = self._host.customer_for(identity)
        unsigned = customer is None and self._host.sign_in_needed(identity)
        return [tool for tool in tool_defs
            if (tool.name not in CUSTOMER_TOOLS or customer is not None or (unsigned and tool.name in SIGN_IN_TOOLS))
            and (tool.name != "list_customers" or (not self._host.customer_facing and identity is not None
                and identity.principal == self._host._owner))]


def make_parts(host, *, idempotency_window_s):
    def key(args):
        return json.dumps([host._probe.shop, args.order_id, args.status], separators=(",", ":"))
    tools = []
    for name, model in (("search_products", ProductArgs), ("my_orders", EmptyArgs), ("get_order", OrderArgs),
            ("get_customer", EmptyArgs), ("list_customers", CustomerPageArgs), ("update_order_status", StatusArgs)):
        if name == "list_customers" and host.customer_facing:
            continue
        writing = name == "update_order_status"
        spec = ToolSpec(name=name, version="1", input_model=model,
            effect=EffectClass.WRITE_IDEMPOTENT if writing else EffectClass.READ,
            approval=ApprovalAlways() if writing else ApprovalNever(),
            scopes={"woocommerce.write"} if writing else {"woocommerce.customers.read"}
                if name == "list_customers" else set() if name == "search_products" else {"woocommerce.read"},
            timeout_s=float(host._probe.timeout_s), untrusted=True,
            resolve_resource=(lambda args, ctx: "woocommerce:" + host._probe.shop + ":order:" + str(args.order_id))
                if writing else None,
            domain_key=key if writing else None, idempotency_window_s=idempotency_window_s if writing else None)
        async def body(action, context):
            return await host.invoke(action)
        fixtures = (WooLostResponseFixture(spec, body, host),) if writing else ()
        tools.append(ToolBinding(spec=spec, fn=body, fixtures=fixtures))
    return CapabilityParts(tools=tuple(tools), sdk_capabilities=(WooCustomerFilter(host),))
