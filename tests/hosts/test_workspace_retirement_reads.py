"""item 10 S7: nothing is served from a workspace that is preparing or retiring.

Readers (every route's `ProductServices.owned`/`operator_owned`, the listing) answer `404 unknown workspace`
exactly as for a foreign workspace; the retained SSE stream refuses a new connection and ends an open one
without another envelope; the store retires its in-memory rings. The reversible preparation, when cleared,
makes the workspace servable again; the permanent marker never does."""

import asyncio

import pytest
from starlette.exceptions import HTTPException
from test_api_events import Viewer
from test_workspace_events import OPERATOR, OWNER, TOKENS, headers

from agentogami.hosts.product import principal_binding
from agentogami.testing.db import run_async

NONCE = "a" * 32


def event_app(tmp_path):
    """`test_workspace_events.event_app` with the delivery file switched off (the shared helper loads the
    client's delivery file, which its stand-in kernel has none of since 05.53)."""
    import hashlib
    from types import SimpleNamespace

    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.product import ProductServices

    def forbidden(*args, **kwargs):
        pytest.fail("workspace event GET invoked the kernel")

    kernel = SimpleNamespace(
        client=SimpleNamespace(deploy=SimpleNamespace(credentials=None)),
        host=SimpleNamespace(settings=SimpleNamespace(max_body_bytes=1024), units=forbidden,
                             artifacts=SimpleNamespace(put=forbidden, open=forbidden, collect_unreferenced=forbidden)),
        root_scope=SimpleNamespace(tools=()), clock=forbidden, runtime=SimpleNamespace(approvals_decided=forbidden),
        _spec_routes=None, _brain_services=None)
    table = Authenticator([(hashlib.sha256(("workspace-events-test-" + name).encode()).digest(), principal)
                           for name, principal in TOKENS.items()])
    products = ProductServices(tmp_path / "workspaces")
    return create_app(kernel, table, products=products, delivery=None), products


def _binding():
    return dict(principal_binding(OWNER))


def test_a_preparing_workspace_is_unknown_to_readers_until_the_preparation_is_cleared(tmp_path):
    _, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    assert products.owned(OWNER, wid) is store and products.operator_owned(OPERATOR, wid) is store
    store._prepare_retirement(wid, principal=_binding(), retirement_id=NONCE)
    assert store.retirement_state(wid) == "preparing"
    for read in (lambda: products.owned(OWNER, wid), lambda: products.operator_owned(OPERATOR, wid)):
        with pytest.raises(HTTPException) as refused:
            read()
        assert refused.value.status_code == 404
    assert products.list(OWNER) == [], "the listing does not show it either"
    assert products.owned(OWNER, wid, allow_retiring=True) is store, "only the coordinator's recovery passes"
    store._clear_retirement_preparation(wid, principal=_binding(), retirement_id=NONCE)
    assert store.retirement_state(wid) is None and products.owned(OWNER, wid) is store


def test_a_retiring_workspace_is_never_servable_again(tmp_path):
    _, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    store._prepare_retirement(wid, principal=_binding(), retirement_id=NONCE)
    store._promote_retirement_preparation(wid, principal=_binding(), retirement_id=NONCE)
    assert store.retirement_state(wid) == "retiring"
    with pytest.raises(HTTPException):
        products.owned(OWNER, wid)
    with pytest.raises(HTTPException):
        products.operator_owned(OPERATOR, wid)
    assert products.list(OWNER) == []


def test_an_unreadable_retirement_namespace_is_not_servable(tmp_path, monkeypatch):
    _, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    from brain.ext.workspace import WorkspaceError

    def unreadable(ws_id):
        raise WorkspaceError("workspace retirement namespace is unavailable")

    monkeypatch.setattr(store, "_retirement_marker", unreadable)
    with pytest.raises(HTTPException):
        products.owned(OWNER, wid)


def test_preparing_a_workspace_retires_its_stream_rings(tmp_path):
    _, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    store.hub.publish(f"ws:{wid}", "file_changed", wid, {"path": "secret.md"})
    store.hub.publish(f"brain:{wid}", "proposal", wid, {"facts": "secret"})
    store.hub.publish("agent:ag_" + wid, "citation", wid, {"quote": "secret"})  # named by the agent, not the workspace
    store.hub.publish("agent:ag_other", "citation", "ws_other_workspace", {"quote": "keep"})
    assert store.hub.read(f"ws:{wid}", 0, timeout=0)[0], "the ring holds the workspace's events"
    store._prepare_retirement(wid, principal=_binding(), retirement_id=NONCE)
    # The old rings (and what they held) are gone: a reader finds a fresh, empty stream.
    assert store.hub.read(f"ws:{wid}", 0, timeout=0)[0] == []
    assert store.hub.read(f"brain:{wid}", 0, timeout=0)[0] == []
    assert store.hub.read("agent:ag_" + wid, 0, timeout=0)[0] == [], "the agent citation ring of this workspace"
    assert store.hub.read("agent:ag_other", 0, timeout=0)[0], "another workspace's ring is untouched"


@pytest.mark.parametrize("admin", [False, True])
def test_a_new_event_stream_for_a_preparing_workspace_is_refused(tmp_path, admin):
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    products.store()._prepare_retirement(wid, principal=_binding(), retirement_id=NONCE)

    async def scenario():
        viewer = Viewer(app, ("/api/admin" if admin else "/api") + f"/workspaces/{wid}/events",
                        headers("operator" if admin else "owner"))
        try:
            await viewer.until(lambda v: v.status is not None, "answer")
            assert viewer.status == 404 and b"secret" not in viewer.body
        finally:
            await viewer.leave()

    run_async(scenario())


@pytest.mark.parametrize("admin", [False, True])
def test_an_open_event_stream_ends_without_another_envelope_when_the_workspace_is_prepared(tmp_path, monkeypatch, admin):
    import agentogami.hosts.workspace_events as workspace_events
    monkeypatch.setattr(workspace_events, "READ_TIMEOUT_S", 0.01, raising=False)
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()

    async def scenario():
        viewer = Viewer(app, ("/api/admin" if admin else "/api") + f"/workspaces/{wid}/events",
                        headers("operator" if admin else "owner"))
        try:
            await viewer.until(lambda v: v.status == 200, "stream open")
            store.hub.publish(f"ws:{wid}", "file_changed", wid, {"path": "needs/before.md", "authority": "user",
                                                                 "consumed_by": []})
            await viewer.until(lambda v: b"before.md" in v.body, "a live envelope")
            await asyncio.to_thread(store._prepare_retirement, wid, principal=_binding(), retirement_id=NONCE)
            store.hub.publish(f"ws:{wid}", "file_changed", wid, {"path": "needs/after.md", "authority": "user",
                                                                 "consumed_by": []})  # a late producer
            await asyncio.wait_for(viewer.ended(), 2)
            assert b"after.md" not in viewer.body, "nothing is delivered after the preparation"
        finally:
            await viewer.leave()

    run_async(scenario())


def test_the_stream_slice_in_flight_when_the_workspace_is_prepared_delivers_nothing(tmp_path, monkeypatch):
    """The late check: a read that already returned an envelope when the preparation landed does not yield it."""
    import agentogami.hosts.workspace_events as workspace_events
    monkeypatch.setattr(workspace_events, "READ_TIMEOUT_S", 0.01, raising=False)
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    real_read = store.hub.read

    def racing_read(name, after, **kwargs):
        store._prepare_retirement(wid, principal=_binding(), retirement_id=NONCE)  # lands mid-slice
        return [{"v": 1, "event": "file_changed", "workspace_id": wid, "seq": 1,
                 "data": {"path": "needs/racing.md", "authority": "user", "consumed_by": []}}], False

    monkeypatch.setattr(store.hub, "read", racing_read)

    async def scenario():
        viewer = Viewer(app, f"/api/workspaces/{wid}/events", headers())
        try:
            await asyncio.wait_for(viewer.ended(), 2)
            assert b"racing.md" not in viewer.body
        finally:
            await viewer.leave()

    run_async(scenario())
    assert real_read


def test_a_stream_for_a_prepared_workspace_never_touches_the_hub(tmp_path, monkeypatch):
    """The early check: no read of the ring happens at all once the marker exists."""
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    store._prepare_retirement(wid, principal=_binding(), retirement_id=NONCE)
    import agentogami.hosts.workspace_events as workspace_events

    def forbidden(*args, **kwargs):
        pytest.fail("the ring of a prepared workspace was read")

    monkeypatch.setattr(store.hub, "read", forbidden)

    async def scenario():
        frames = []
        async for chunk in workspace_events._frames(store.hub, wid, 0, stop=None, admin=False, store=store):
            frames.append(chunk)
        assert frames == []

    run_async(scenario())
