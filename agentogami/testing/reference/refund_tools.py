"""03.25: certify the public refund callback at its existing order-desk seam."""
from contextlib import contextmanager

from agentogami.contracts import Principal
from agentogami.testing.lost_response import ToolLostResponseFixture
from agentogami.testing.reference.client import refunds
from agentogami.testing.reference.client.orders import ORDER_DESK


class _DestinationDesk:
    def __init__(self, destination, original):
        self.destination, self.original = destination, original

    async def refund(self, action):
        await self.destination.send(dict(action.prepared.args), key=action.idempotency_key)

    def lookup(self, action):
        if self.original is not None:
            return self.original.lookup(action)


@contextmanager
def bind(destination):
    """Substitute only the service transport; restore any existing read desk."""
    token = ORDER_DESK.set(_DestinationDesk(destination, ORDER_DESK.get()))
    try:
        yield
    finally:
        ORDER_DESK.reset(token)


refund_order = refunds.refund_order.model_copy(update={"fixtures": (ToolLostResponseFixture(
    refunds.refund_order.spec, refunds.refund_order.fn, {"order_id": "o-1"}, "order:o-1", {"order_id": "o-1"}, bind,
    Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"orders.read", "orders.write"}),
    Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()),
),)})
