"""04.87: lazy exact-callback inputs for the async Woo HTTP recovery checker."""
from contextlib import contextmanager

from agentogami.capabilities.woocommerce.fixture import WooLostResponseFixture

__all__ = ["WooLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: WooLostResponseFixture):
    """The offline checker's harness for a `WooLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.hosts.woocommerce import WooCommerceHost
    assert type(fixture.host) is WooCommerceHost and fixture.spec.name == "update_order_status"
    assert any(cell.cell_contents is fixture.host for cell in fixture.callback.__closure__ or ())
    yield fixture.host
