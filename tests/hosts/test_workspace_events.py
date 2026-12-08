"""05.10 retained workspace SSE on the shipped app; no kernel run association."""

import asyncio
import hashlib
import threading
from types import SimpleNamespace

import pytest
import httpx
from test_api_events import Viewer, events_of

from fastapi.routing import iter_route_contexts
from agentogami.contracts import Principal
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.product import ProductServices
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE
from agentogami.testing.db import run_async


OWNER = Principal(client_id="brain", tenant_id="t1", subject_id="u1", kind="user", scopes=())
OPERATOR = OWNER.model_copy(update={"subject_id": "ops", "scopes": (OPERATOR_SCOPE,)})
TOKENS = {"owner": OWNER, "operator": OPERATOR}


def headers(name="owner"):
    return {"Authorization": "Bearer workspace-events-test-" + name}


def event_app(tmp_path, *, stop=None, principals=None):
    def forbidden(*args, **kwargs):
        pytest.fail("workspace event GET invoked the kernel")

    kernel = SimpleNamespace(
        # The one app also constructs credential/attachment routes. Retained
        # event reads still must never use their kernel services.
        client=SimpleNamespace(deploy=SimpleNamespace(credentials=None)),
        host=SimpleNamespace(settings=SimpleNamespace(max_body_bytes=1024), units=forbidden,
                             artifacts=SimpleNamespace(put=forbidden, open=forbidden,
                                                       collect_unreferenced=forbidden)),
        root_scope=SimpleNamespace(tools=()), clock=forbidden,
        runtime=SimpleNamespace(approvals_decided=forbidden),
        _spec_routes=None, _brain_services=None,  # Kernel field defaults: built by create_app, never used here
    )
    table = Authenticator([(hashlib.sha256(("workspace-events-test-" + name).encode()).digest(), principal)
                           for name, principal in (principals or TOKENS).items()])
    products = ProductServices(tmp_path / "workspaces")
    return create_app(kernel, table, products=products, stop=stop), products


@pytest.mark.parametrize("prefix", ["/api/workspaces", "/api/admin/workspaces"])
def test_t0510_retained_workspace_event_routes_are_attached_once(tmp_path, prefix):
    app, _ = event_app(tmp_path)
    assert sum(getattr(route, "path", None) == prefix + "/{ws_id}/events" and "GET" in route.methods
               for route in iter_route_contexts(app.routes)) == 1, "retained workspace stream missing from create_app"


@pytest.mark.parametrize("admin", [False, True])
def test_t0510_workspace_event_auth_refuses_before_lookup_or_subscription(tmp_path, monkeypatch, admin):
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    reads = []
    real_store = products.store

    def observed_store(*args, **kwargs):
        reads.append(True)
        return real_store(*args, **kwargs)

    monkeypatch.setattr(products, "store", observed_store)

    async def scenario():
        prefix = "/api/admin/workspaces" if admin else "/api/workspaces"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
            for path in (prefix + f"/{wid}/events", prefix + "/ws_000000000000/events"):
                denied = await client.get(path)
                assert denied.status_code == 401
                if admin:
                    denied = await client.get(path, headers=headers())
                    assert denied.status_code == 404
            assert not reads, "unauthenticated/non-operator caller read workspace metadata"

    run_async(scenario())


@pytest.mark.parametrize("admin,foreign", [(admin, foreign) for admin in (False, True)
                                         for foreign in ("subject", "client", "tenant", "legacy")
                                         if not (admin and foreign == "subject")] + [(False, "operator")])
def test_t0510_workspace_event_canonical_identity_refuses_foreign_before_reading_hub(tmp_path, monkeypatch, admin, foreign):
    principal = OPERATOR if admin else OWNER
    if foreign == "operator":
        principal = OPERATOR
    elif foreign == "subject":
        principal = principal.model_copy(update={"subject_id": "another"})
    elif foreign in ("client", "tenant"):
        principal = principal.model_copy(update={foreign + "_id": "another"})
    app, products = event_app(tmp_path, principals={"caller": principal})
    wid = products.create(OWNER)
    store = products.store()
    if foreign == "legacy":
        wid = store.create(principal.subject_id)

    def forbidden_read(*args, **kwargs):
        pytest.fail("refused caller subscribed to workspace stream")

    monkeypatch.setattr(store.hub, "read", forbidden_read)

    async def scenario():
        prefix = "/api/admin/workspaces" if admin else "/api/workspaces"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
            refused = await client.get(prefix + f"/{wid}/events", headers=headers("caller"),
                                       params={"client_id": OWNER.client_id, "tenant_id": OWNER.tenant_id,
                                               "subject_id": OWNER.subject_id, "user_id": OWNER.subject_id})
            absent = await client.get(prefix + "/ws_000000000000/events", headers=headers("caller"))
            assert refused.status_code == absent.status_code == 404
            assert refused.content == absent.content
            assert wid not in refused.text

    run_async(scenario())


def files_at(root):
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("admin", [False, True])
def test_t0510_workspace_event_resume_replays_once_and_get_writes_nothing(tmp_path, admin):
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    for stage in ("learn", "design", "build"):
        store.hub.publish(f"ws:{wid}", "status_changed", wid, {"stage": stage})
    before = files_at(products.root)

    async def scenario():
        prefix = "/api/admin/workspaces" if admin else "/api/workspaces"
        viewer = Viewer(app, prefix + f"/{wid}/events", {**headers("operator" if admin else "owner"), "Last-Event-ID": "1"})
        try:
            await viewer.until(lambda v: len(events_of(v.frames)) >= 2, "retained replay")
            assert events_of(viewer.frames) == [(2, "status_changed"), (3, "status_changed")]
            assert [f[3]["data"] for f in viewer.frames] == [{"stage": "design"}, {"stage": "build"}]
            store.hub.publish(f"ws:{wid}", "status_changed", wid, {"stage": "review"})
            await viewer.until(lambda v: len(events_of(v.frames)) >= 3, "live event after replay")
            assert events_of(viewer.frames) == [(2, "status_changed"), (3, "status_changed"), (4, "status_changed")]
            assert viewer.headers["cache-control"] == "no-cache, no-transform"
            assert viewer.headers["x-accel-buffering"] == "no"
        finally:
            await viewer.leave()
        # Reconnect authenticates again and never replays the last delivered id.
        again = Viewer(app, prefix + f"/{wid}/events", {"Last-Event-ID": "3"},
                       {"access_token": "workspace-events-test-" + ("operator" if admin else "owner")})
        try:
            await again.until(lambda v: len(events_of(v.frames)) >= 1, "query-token reconnect")
            assert events_of(again.frames) == [(4, "status_changed")]
        finally:
            await again.leave()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
            refused = await client.get(prefix + f"/{wid}/events", headers={"Last-Event-ID": "4"},
                                       params={"access_token": "workspace-events-test-unknown"})
            assert refused.status_code == 401

    run_async(scenario())
    assert files_at(products.root) == before, "workspace GET wrote business state"


@pytest.mark.parametrize("cursor", ["1", "9000", "malformed"])
def test_t0510_workspace_event_stale_ahead_and_malformed_cursor_recover(tmp_path, cursor):
    from brain.ext.workspace_hub import RING_MIN_EVENTS
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    store = products.store()
    for _ in range(RING_MIN_EVENTS + 2):
        store.hub.publish(f"ws:{wid}", "status_changed", wid, {"stage": "design"})

    async def scenario():
        viewer = Viewer(app, f"/api/workspaces/{wid}/events", {**headers(), "Last-Event-ID": cursor})
        try:
            await viewer.until(lambda v: len(events_of(v.frames)) >= RING_MIN_EVENTS, "snapshot-refetch signal and ring replay")
            if cursor != "malformed":
                assert viewer.frames[0] == ("delta", "stale", {})
            else:
                assert all(frame[0] == "event" for frame in viewer.frames)
            assert events_of(viewer.frames) == [(seq, "status_changed") for seq in range(3, 1003)]
        finally:
            await viewer.leave()

    run_async(scenario())


def test_t0510_workspace_admin_event_projection_filters_private_markers_before_json(tmp_path):
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)
    hub = products.store().hub
    hub.publish(f"ws:{wid}", "private_event", wid, {"prompt": "PRIVATE-UNKNOWN-MARKER"})
    hub.publish(f"ws:{wid}", "file_changed", "ws_000000000000", {"path": "PRIVATE-FOREIGN-MARKER"})
    # This value cannot be serialized: projecting AFTER json.dumps would fail.
    hub.publish(f"ws:{wid}", "file_changed", wid,
                {"path": "needs/user-needs.md", "authority": "user", "consumed_by": [],
                 "private": object(), "prompt": "PRIVATE-PROMPT-MARKER", "api_key": "PRIVATE-KEY-MARKER"})

    async def scenario():
        viewer = Viewer(app, f"/api/admin/workspaces/{wid}/events", headers("operator"))
        try:
            await viewer.until(lambda v: len(events_of(v.frames)) >= 1, "safe admin projection")
            assert viewer.frames == [("event", 3, "file_changed", {
                "v": 1, "event": "file_changed", "workspace_id": wid, "seq": 3,
                "data": {"path": "needs/user-needs.md", "authority": "user", "consumed_by": []},
            })]
            assert b"PRIVATE-" not in viewer.body
            # Projection must advance its cursor over dropped events too.
            hub.publish(f"ws:{wid}", "private_event", wid, {"prompt": "PRIVATE-TAIL-MARKER"})
            hub.publish(f"ws:{wid}", "status_changed", wid, {"stage": "design"})
            await viewer.until(lambda v: len(events_of(v.frames)) >= 2, "safe live event")
            assert events_of(viewer.frames) == [(3, "file_changed"), (5, "status_changed")]
            assert b"PRIVATE-" not in viewer.body
        finally:
            await viewer.leave()

    run_async(scenario())


@pytest.mark.parametrize("end", ["disconnect", "host-stop"])
def test_t0510_workspace_event_blocking_read_is_off_loop_bounded_and_released(tmp_path, monkeypatch, end):
    async def scenario():
        stop = asyncio.Event()
        app, products = event_app(tmp_path, stop=stop)
        wid = products.create(OWNER)
        hub = products.store().hub
        entered, exited = threading.Event(), threading.Event()
        real_read = hub.read
        calls = []
        loop_thread = threading.get_ident()

        def observed_read(*args, **kwargs):
            calls.append((threading.get_ident(), kwargs["timeout"]))
            entered.set()
            try:
                return real_read(*args, **kwargs)
            finally:
                exited.set()

        monkeypatch.setattr(hub, "read", observed_read)
        viewer = Viewer(app, f"/api/workspaces/{wid}/events", headers())
        try:
            await viewer.until(lambda v: v.status is not None, "response headers")
            assert viewer.status == 200
            assert await asyncio.to_thread(entered.wait, 1), "stream never read the retained hub"
            assert all(thread != loop_thread and 0 < timeout <= 0.25 for thread, timeout in calls)
            if end == "host-stop":
                stop.set()
                await asyncio.wait_for(viewer.ended(), 1)
            else:
                await asyncio.wait_for(viewer.leave(), 1)
            assert await asyncio.to_thread(exited.wait, 1), "blocking read outlived stream shutdown"
            assert not viewer.body
        finally:
            await viewer.leave()

    run_async(scenario())


def test_t0510_workspace_event_idle_heartbeat_keeps_no_cursor(tmp_path, monkeypatch):
    import agentogami.hosts.workspace_events as workspace_events
    # Accelerate only the consumer's clock interval, while retaining real hub reads.
    monkeypatch.setattr(workspace_events, "HEARTBEAT_S", 0.02, raising=False)
    monkeypatch.setattr(workspace_events, "READ_TIMEOUT_S", 0.01, raising=False)
    app, products = event_app(tmp_path)
    wid = products.create(OWNER)

    async def scenario():
        viewer = Viewer(app, f"/api/workspaces/{wid}/events", headers())
        try:
            await viewer.until(lambda v: bool(v.frames), "heartbeat")
            assert viewer.frames[0] == ("delta", "ping", {})
        finally:
            await viewer.leave()

    run_async(scenario())
