"""A stand-in kernel with no `client.root` (a test's own `event_app`) has no delivery file: delivery stays off.

The real host path is unchanged: a real kernel always has a root, and `test_delivery_widget.py` and `test_delivery_check.py`
cover its file loading and refusals.
"""
from types import SimpleNamespace

from fastapi import FastAPI

from fastapi.routing import iter_route_contexts
from agentogami.hosts.api import _LOAD_DELIVERY, _mount_delivery


def test_a_kernel_without_a_client_root_mounts_no_delivery() -> None:
    for kernel in (SimpleNamespace(client=SimpleNamespace()), SimpleNamespace()):
        app = FastAPI()
        assert _mount_delivery(app, kernel, None, None, _LOAD_DELIVERY) is None
        assert [route.path for route in iter_route_contexts(app.routes) if route.path.startswith(("/v1", "/widget", "/api/openapi"))] == []


def test_a_kernel_without_a_composer_mounts_no_designer_routes(tmp_path) -> None:
    """The designer's spec review reads the composer's snapshots; a stand-in kernel has none, so no designer routes (not an
    error). The real host mounts them: test_product_read_router_registration serves them from the built kernel."""
    from test_workspace_events import event_app
    app, _ = event_app(tmp_path)
    assert not [route.path for route in iter_route_contexts(app.routes) if "/designer" in getattr(route, "path", "")]
